from __future__ import annotations

from pathlib import Path

from data_flow_generator.dialect import detect_dialect
from data_flow_generator.graph import (
    paths_between,
    trace_column_lineage,
)
from data_flow_generator.models import Dialect, EdgeKind, NodeType
from data_flow_generator.parsers import parse, parse_dbt_manifest, parse_denodo, parse_sql
from data_flow_generator.parsers.sql import _split_statements_fallback


def test_sql_column_lineage_session_context_and_dml() -> None:
    sql = """
    SET search_path = core;
    CREATE TABLE users (
        id INT PRIMARY KEY,
        email TEXT NOT NULL
    );
    CREATE TABLE orders (
        id INT,
        user_id INT REFERENCES users(id),
        amount NUMERIC(10, 2),
        PRIMARY KEY (id)
    );
    COMMENT ON COLUMN orders.user_id IS 'Buyer account id';

    -- ; tricky quote inside comment ' shouldn't split!
    CREATE VIEW v_user_spend AS
    WITH clean_orders AS (
        SELECT user_id, amount FROM orders WHERE amount > 0
    )
    SELECT
        u.id AS customer_id,
        UPPER(u.email) AS norm_email,
        SUM(o.amount) AS total_spend
    FROM users u
    JOIN clean_orders o ON u.id = o.user_id
    GROUP BY u.id, u.email;

    CREATE TABLE backup_users CLONE core.users;
    CREATE TABLE archive_orders LIKE core.orders;
    UPDATE core.users tgt SET email = s.email FROM raw_crm_leads s WHERE tgt.id = s.id;
    DELETE FROM archive_orders a USING deleted_log d WHERE a.id = d.id;
    """
    graph = parse_sql(sql, dialect=Dialect.POSTGRES)
    nodes = graph.node_map()

    assert "core.users" in nodes
    assert "core.orders" in nodes
    assert "core.v_user_spend" in nodes
    assert "core.backup_users" in nodes
    assert "core.archive_orders" in nodes

    orders_cols = {c.name: c for c in nodes["core.orders"].columns}
    assert orders_cols["id"].is_pk is True
    assert orders_cols["user_id"].is_fk is True
    assert orders_cols["user_id"].description == "Buyer account id"

    view_cols = {c.name for c in nodes["core.v_user_spend"].columns}
    assert {"customer_id", "norm_email", "total_spend"} <= view_cols

    # Trace column lineage for total_spend -> clean_orders.amount -> core.orders.amount
    trace = trace_column_lineage(graph, "core.v_user_spend", "total_spend")
    traced_pairs = {
        (e["source"], e["source_column"], e["target"], e["target_column"], e["transform"])
        for e in trace["edges"]
    }
    cte_id = "core.v_user_spend::cte::clean_orders"
    assert ("core.orders", "amount", cte_id, "amount", "direct") in traced_pairs
    assert (cte_id, "amount", "core.v_user_spend", "total_spend", "aggregation") in traced_pairs

    # Trace expression column norm_email
    trace_email = trace_column_lineage(graph, "core.v_user_spend", "norm_email")
    assert any(
        e["source"] == "core.users"
        and e["source_column"] == "email"
        and e["transform"] == "expression"
        for e in trace_email["edges"]
    )

    # DML & CLONE/LIKE edges
    pairs = {(e.source, e.target) for e in graph.edges}
    assert ("core.users", "core.backup_users") in pairs
    assert ("core.orders", "core.archive_orders") in pairs
    assert ("core.raw_crm_leads", "core.users") in pairs
    assert ("core.deleted_log", "core.archive_orders") in pairs


def test_snowflake_use_copy_and_comment_aware_splitter() -> None:
    sql = """
    USE DATABASE analytics;
    USE SCHEMA marts;
    CREATE TABLE raw_events (id NUMBER, payload VARIANT);
    CREATE TABLE curated_events LIKE raw_events;
    COPY INTO raw_events FROM @stage_raw_events;
    CREATE VIEW v_events AS
    SELECT id, payload FROM (SELECT id, payload FROM raw_events) sub;
    """
    graph = parse_sql(sql, dialect=Dialect.SNOWFLAKE)
    nodes = graph.node_map()
    assert "analytics.marts.raw_events" in nodes
    assert "analytics.marts.v_events" in nodes
    assert "@stage_raw_events" in nodes
    assert any(
        e.source == "@stage_raw_events" and e.target == "analytics.marts.raw_events"
        for e in graph.edges
    )

    # Test comment-aware splitter directly with tricky semicolons, quotes, and $tag$
    split_in = (
        "-- semicolon ; and single quote ' inside line comment\n"
        "SELECT 1; /* block ; comment ' quote */ SELECT $$a;b$$; CREATE TABLE t (id INT);"
    )
    stmts = _split_statements_fallback(split_in)
    assert len(stmts) == 3

    # Test new dialect detections
    assert (
        detect_dialect(content="CREATE TABLE t (id INT) DISTSTYLE KEY DISTKEY(id);")
        == Dialect.REDSHIFT
    )
    assert detect_dialect(content="CREATE TABLE t (id INT) USING DELTA;") == Dialect.SPARK
    assert (
        detect_dialect(content="CREATE TABLE t (id UInt64) ENGINE = MergeTree() ORDER BY tuple();")
        == Dialect.CLICKHOUSE
    )
    assert (
        detect_dialect(content="CREATE TABLE t (id INT) WITH (format = 'PARQUET');")
        == Dialect.TRINO
    )


def test_denodo_full_vql_stack_and_associations() -> None:
    vql = """
    CONNECT DATABASE edw;

    CREATE OR REPLACE DATASOURCE JDBC ds_erp FOLDER = '/00_sources' DRIVERCLASSNAME = 'org.postgresql.Driver';
    CREATE OR REPLACE DATASOURCE DF ds_csv FOLDER = '/00_sources';

    CREATE OR REPLACE WRAPPER JDBC w_erp_orders
    FOLDER = '/00_wrappers'
    DATASOURCENAME = ds_erp;

    CREATE OR REPLACE WRAPPER DF w_audit
    FOLDER = '/00_wrappers'
    DATASOURCENAME = ds_csv;

    CREATE OR REPLACE TABLE bv_orders (
        order_id:long (sourcetypesize = '19'),
        customer_id:long,
        gross_amount:decimal
    )
    FOLDER = '/01_base'
    ADD SEARCHMETHOD bv_orders (
        OUTPUTLIST (order_id, customer_id, gross_amount)
        WRAPPER (jdbc w_erp_orders)
    );

    CREATE OR REPLACE TABLE bv_customers (
        id:long,
        segment:text
    )
    FOLDER = '/01_base';

    CREATE OR REPLACE TABLE bv_audit (id:long)
    FOLDER = '/01_base'
    ADD SEARCHMETHOD bv_audit (WRAPPER (df w_audit));

    CREATE OR REPLACE VIEW v_sales_enriched (
        order_id:long,
        segment:text,
        net_amount:decimal
    )
    FOLDER = '/02_derived'
    AS
    SELECT o.order_id, c.segment, o.gross_amount AS net_amount
    FROM bv_orders o, bv_customers c
    WHERE o.customer_id = c.id;

    CREATE OR REPLACE INTERFACE VIEW iv_sales (order_id:long, segment:text, net_amount:decimal)
    FOLDER = '/03_interface';

    ALTER INTERFACE VIEW iv_sales SET IMPLEMENTATION v_sales_enriched;

    CREATE OR REPLACE ASSOCIATION a_orders_customers REFERENTIAL CONSTRAINT
    ENDPOINT orders bv_orders
    ENDPOINT customers bv_customers;
    """
    graph = parse_denodo(vql)
    nodes = graph.node_map()
    assert nodes["edw.ds_erp"].type == NodeType.DATASOURCE
    assert nodes["edw.w_erp_orders"].type == NodeType.WRAPPER
    assert nodes["edw.bv_orders"].type == NodeType.BASE_VIEW
    assert [c.name for c in nodes["edw.bv_orders"].columns] == [
        "order_id",
        "customer_id",
        "gross_amount",
    ]

    edge_kinds = {(e.source, e.target): e.kind for e in graph.edges}
    assert edge_kinds[("edw.ds_erp", "edw.w_erp_orders")] == EdgeKind.WRAPPER_SOURCE
    assert edge_kinds[("edw.w_erp_orders", "edw.bv_orders")] == EdgeKind.WRAPPER_SOURCE
    assert edge_kinds[("edw.bv_orders", "edw.v_sales_enriched")] == EdgeKind.DEPENDENCY
    assert edge_kinds[("edw.bv_customers", "edw.v_sales_enriched")] == EdgeKind.DEPENDENCY
    assert edge_kinds[("edw.v_sales_enriched", "edw.iv_sales")] == EdgeKind.IMPLEMENTATION
    assert edge_kinds[("edw.bv_orders", "edw.bv_customers")] == EdgeKind.ASSOCIATION

    # Check column lineage across comma-join
    trace = trace_column_lineage(graph, "edw.v_sales_enriched", "net_amount")
    assert any(
        e["source"] == "edw.bv_orders"
        and e["source_column"] == "gross_amount"
        and e["target_column"] == "net_amount"
        for e in trace["edges"]
    )

    # Column lineage propagates across interface implementation edges
    impl_trace = trace_column_lineage(graph, "edw.iv_sales", "net_amount")
    assert any(
        e["source"] == "edw.v_sales_enriched"
        and e["target"] == "edw.iv_sales"
        and e["source_column"] == "net_amount"
        and e["target_column"] == "net_amount"
        and e["transform"] == "direct"
        for e in impl_trace["edges"]
    )
    assert ["edw.bv_orders", "gross_amount"] in impl_trace["nodes"]

    # Check paths_between across full 4-layer stack excludes unrelated branches
    on_path, path_edges = paths_between(graph, "edw.ds_erp", "edw.iv_sales")
    assert {
        "edw.ds_erp",
        "edw.w_erp_orders",
        "edw.bv_orders",
        "edw.v_sales_enriched",
        "edw.iv_sales",
    } <= on_path
    assert "edw.bv_audit" not in on_path
    assert len(path_edges) >= 4


def test_dbt_v21_columns_semantic_models_metrics_and_jinja_vars(tmp_path: Path) -> None:
    manifest = {
        "metadata": {"dbt_schema_version": "https://schemas.getdbt.com/dbt/manifest/v12.json"},
        "sources": {
            "source.analytics.raw.orders": {
                "source_name": "raw",
                "name": "orders",
                "database": "dw",
                "schema": "raw",
                "columns": {
                    "id": {"name": "id", "data_type": "INT"},
                    "amount_cents": {"name": "amount_cents", "data_type": "INT"},
                },
            }
        },
        "nodes": {
            "model.analytics.fct_orders": {
                "resource_type": "model",
                "name": "fct_orders",
                "database": "dw",
                "schema": "marts",
                "raw_code": "SELECT id AS order_id, amount_cents / 100.0 AS amount_usd FROM {{ source('raw', 'orders') }}",
                "columns": {"order_id": {"name": "order_id", "data_type": "INT"}},
                "depends_on": {"nodes": ["source.analytics.raw.orders"]},
            }
        },
        "semantic_models": {
            "semantic_model.analytics.orders_sm": {
                "name": "orders_sm",
                "entities": [{"name": "order_id", "type": "primary"}],
                "dimensions": [{"name": "order_date", "type": "time"}],
                "measures": [{"name": "revenue", "agg": "sum"}],
                "depends_on": {"nodes": ["model.analytics.fct_orders"]},
            }
        },
        "metrics": {
            "metric.analytics.total_revenue": {
                "name": "total_revenue",
                "type": "simple",
                "depends_on": {"nodes": ["semantic_model.analytics.orders_sm"]},
            }
        },
    }
    g = parse_dbt_manifest(manifest)
    nodes = g.node_map()
    assert nodes["semantic_model.analytics.orders_sm"].type == NodeType.DBT_SEMANTIC_MODEL
    assert nodes["metric.analytics.total_revenue"].type == NodeType.DBT_METRIC
    assert nodes["model.analytics.fct_orders"].metadata.get("layer") == "fact"
    assert nodes["source.analytics.raw.orders"].metadata.get("layer") == "source"
    assert nodes["semantic_model.analytics.orders_sm"].metadata.get("layer") == "semantic"
    assert nodes["metric.analytics.total_revenue"].metadata.get("layer") == "metric"
    fct_cols = {c.name for c in nodes["model.analytics.fct_orders"].columns}
    assert {"order_id", "amount_usd"} <= fct_cols

    trace = trace_column_lineage(g, "model.analytics.fct_orders", "amount_usd")
    assert any(
        e["source"] == "source.analytics.raw.orders"
        and e["source_column"] == "amount_cents"
        and e["transform"] == "expression"
        for e in trace["edges"]
    )

    # Project test with Jinja {% set %}, keyword ref(), YAML columns, exposures, metrics
    proj = tmp_path / "shop_dbt"
    (proj / "models").mkdir(parents=True)
    (proj / "snapshots").mkdir(parents=True)
    (proj / "dbt_project.yml").write_text("name: shop_dbt\n", encoding="utf-8")
    (proj / "models" / "schema.yml").write_text(
        """
version: 2
sources:
  - name: erp
    tables:
      - name: items
        columns:
          - name: item_id
            data_type: INT
models:
  - name: stg_items
    columns:
      - name: item_id
        data_type: INT
        tests: [unique]
exposures:
  - name: board_deck
    depends_on:
      - ref('fct_shop')
metrics:
  - name: item_count
    type_params:
      measure: fct_shop
""",
        encoding="utf-8",
    )
    (proj / "models" / "stg_items.sql").write_text(
        "{% set src = source('erp', 'items') %}\nSELECT item_id FROM {{ src }}",
        encoding="utf-8",
    )
    (proj / "models" / "fct_shop.sql").write_text(
        "SELECT item_id FROM {{ ref(name='stg_items') }}",
        encoding="utf-8",
    )
    (proj / "snapshots" / "items_snap.sql").write_text(
        "SELECT * FROM {{ ref('stg_items') }}",
        encoding="utf-8",
    )

    pg = parse(proj)
    pnodes = pg.node_map()
    assert "exposure.shop_dbt.board_deck" in pnodes
    assert "metric.shop_dbt.item_count" in pnodes
    assert "snapshot.shop_dbt.items_snap" in pnodes
    assert pnodes["model.shop_dbt.stg_items"].metadata.get("layer") == "staging"
    assert pnodes["model.shop_dbt.fct_shop"].metadata.get("layer") == "fact"
    assert pnodes["snapshot.shop_dbt.items_snap"].metadata.get("layer") == "snapshot"
    assert pnodes["exposure.shop_dbt.board_deck"].metadata.get("layer") == "exposure"
    assert pnodes["metric.shop_dbt.item_count"].metadata.get("layer") == "metric"
    assert pnodes["model.shop_dbt.stg_items"].columns[0].is_pk is True
    assert any(
        e.source == "source.shop_dbt.erp.items" and e.target == "model.shop_dbt.stg_items"
        for e in pg.edges
    )


def test_dbt_layer_classification_and_materialized_drop(tmp_path) -> None:
    from data_flow_generator.exporters import generate_drop_script
    from data_flow_generator.parsers.dbt import parse_dbt_manifest

    manifest = {
        "metadata": {"adapter_type": "postgres", "project_name": "bank"},
        "sources": {},
        "nodes": {
            "model.bank.rv_likviditet_seg_aggr": {
                "resource_type": "model",
                "package_name": "bank",
                "name": "rv_likviditet_seg_aggr",
                "schema": "vault",
                "group": "treasury",
                "access": "PROTECTED",
                "meta": {"owner": "treasury-platform"},
                "config": {"materialized": "TABLE"},
                "depends_on": {"nodes": []},
            },
            "model.bank.bv_customer_risk": {
                "resource_type": "model",
                "name": "bv_customer_risk",
                "schema": "bv",
                "owner": {"name": "risk-core"},
                "config": {"materialized": "incremental"},
                "depends_on": {"nodes": ["model.bank.rv_likviditet_seg_aggr"]},
            },
            "model.bank.int_positions": {
                "resource_type": "model",
                "name": "int_positions",
                "schema": "prep",
                "config": {"materialized": "ephemeral"},
                "depends_on": {"nodes": ["model.bank.bv_customer_risk"]},
            },
            "model.bank.dim_account": {
                "resource_type": "model",
                "name": "dim_account",
                "schema": "mart",
                "config": {"materialized": "table"},
                "depends_on": {"nodes": ["model.bank.int_positions"]},
            },
            "model.bank.mart_liquidity": {
                "resource_type": "model",
                "name": "mart_liquidity",
                "schema": "mart",
                "config": {"materialized": "materialized_view"},
                "depends_on": {"nodes": ["model.bank.dim_account"]},
            },
            "model.bank.v_custom": {
                "resource_type": "model",
                "name": "v_custom",
                "schema": "reporting",
                "config": {"materialized": "view"},
                "depends_on": {"nodes": ["model.bank.dim_account"]},
            },
        },
        "semantic_models": {},
        "metrics": {},
        "exposures": {},
    }
    g = parse_dbt_manifest(manifest)
    nm = g.node_map()
    assert nm["model.bank.rv_likviditet_seg_aggr"].metadata == {
        "materialized": "table",
        "layer": "raw_vault",
        "package": "bank",
        "group": "treasury",
        "access": "protected",
        "owner": "treasury-platform",
    }
    assert nm["model.bank.bv_customer_risk"].metadata.get("layer") == "business_vault"
    assert nm["model.bank.bv_customer_risk"].metadata.get("owner") == "risk-core"
    assert nm["model.bank.int_positions"].metadata.get("layer") == "intermediate"
    assert nm["model.bank.dim_account"].metadata.get("layer") == "dimension"
    assert nm["model.bank.mart_liquidity"].metadata.get("layer") == "mart"
    assert nm["model.bank.v_custom"].metadata.get("layer") == "mart"

    drop_sql = generate_drop_script(g, ["model.bank.rv_likviditet_seg_aggr"])
    assert "DROP TABLE IF EXISTS vault.rv_likviditet_seg_aggr;" in drop_sql
    assert "DROP TABLE IF EXISTS bv.bv_customer_risk;" in drop_sql
    assert "DROP TABLE IF EXISTS mart.dim_account;" in drop_sql
    assert "DROP MATERIALIZED VIEW IF EXISTS mart.mart_liquidity;" in drop_sql
    assert "DROP VIEW IF EXISTS reporting.v_custom;" in drop_sql
    assert "int_positions" not in drop_sql

    proj = tmp_path / "vault_proj"
    (proj / "models" / "vault").mkdir(parents=True)
    (proj / "dbt_project.yml").write_text("name: vault_proj\n", encoding="utf-8")
    (proj / "models" / "vault" / "custom_seg.sql").write_text(
        "{{ config(materialized='TABLE') }}\nSELECT 1 AS id", encoding="utf-8"
    )
    pg = parse(proj)
    cm = pg.node_map()["model.vault_proj.custom_seg"]
    assert cm.metadata == {"layer": "raw_vault", "materialized": "table"}
