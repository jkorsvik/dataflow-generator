from __future__ import annotations

from pathlib import Path

from data_flow_generator.exporters import generate_drop_script, render_mermaid
from data_flow_generator.models import Dialect, NodeType
from data_flow_generator.parsers import (
    parse_dbt_manifest,
    parse_dbt_project,
    parse_denodo,
    parse_sql,
)
from data_flow_generator.parsers.sql import _split_statements_fallback


def test_sql_snowflake_pipeline_objects_and_drop() -> None:
    sql = """
    CREATE OR REPLACE STAGE raw.s3_events_stage URL = 's3://corp/events/';
    CREATE TABLE raw.click_events (event_id INT, user_id INT, amount DOUBLE);
    COPY INTO raw.click_events FROM @raw.s3_events_stage;
    CREATE OR REPLACE STREAM raw.orders_cdc_stream ON TABLE raw.click_events;
    CREATE OR REPLACE TRANSIENT TABLE silver.stg_orders (event_id INT, user_id INT, amount DOUBLE)
      AS SELECT event_id, user_id, amount FROM raw.orders_cdc_stream;
    CREATE OR REPLACE TEMPORARY TABLE silver.tmp_scores (user_id INT, score DOUBLE)
      AS SELECT user_id, amount * 2 AS score FROM silver.stg_orders;
    CREATE OR REPLACE FUNCTION silver.fn_double(x DOUBLE)
      RETURNS DOUBLE LANGUAGE SQL AS $$ SELECT x * 2 $$;
    CREATE OR REPLACE FUNCTION silver.fn_lookup(uid INT)
      RETURNS TABLE (user_id INT, amount DOUBLE)
      LANGUAGE SQL AS $$ SELECT user_id, amount FROM silver.stg_orders WHERE user_id = uid $$;
    CREATE OR REPLACE PROCEDURE gold.sp_refresh()
      RETURNS VARCHAR LANGUAGE SQL AS $$
      BEGIN
        MERGE INTO gold.fct_orders AS t
        USING silver.stg_orders AS s
          ON t.event_id = s.event_id
        WHEN MATCHED THEN UPDATE SET t.amount = s.amount
        WHEN NOT MATCHED THEN INSERT (event_id, user_id, amount) VALUES (s.event_id, s.user_id, s.amount);
      END;
      $$;
    CREATE OR REPLACE TASK silver.tsk_root
      SCHEDULE = '5 MINUTE'
      WHEN SYSTEM$STREAM_HAS_DATA('raw.orders_cdc_stream')
      AS MERGE INTO gold.fct_orders AS t
         USING silver.stg_orders AS s ON t.event_id = s.event_id
         WHEN MATCHED THEN UPDATE SET t.amount = s.amount;
    CREATE OR REPLACE TASK silver.tsk_child
      AFTER silver.tsk_root
      AS CALL gold.sp_refresh();
    CREATE OR REPLACE DYNAMIC TABLE gold.dt_rev TARGET_LAG = '1 minute'
      AS SELECT user_id, SUM(amount) AS total_amt FROM gold.fct_orders GROUP BY user_id;
    CREATE OR REPLACE SECURE VIEW gold.v_exec
      AS SELECT user_id, total_amt FROM gold.dt_rev;
    CREATE OR REPLACE SECURE MATERIALIZED VIEW gold.mv_exec
      AS SELECT user_id, total_amt FROM gold.dt_rev;
    COMMENT ON VIEW gold.v_exec IS 'Executive KPIs';
    COMMENT ON MATERIALIZED VIEW gold.mv_exec IS 'Fast executive KPIs';
    """
    g = parse_sql(sql, dialect=Dialect.SNOWFLAKE)
    by_id = {n.id: n for n in g.nodes}

    assert by_id["raw.s3_events_stage"].type == NodeType.STAGE
    assert by_id["raw.s3_events_stage"].metadata["materialized"] == "stage"
    assert any(n.type == NodeType.EXTERNAL and "s3://corp/events/" in n.label for n in g.nodes)
    assert any(
        e.source == "raw.s3_events_stage" and e.target == "raw.click_events" for e in g.edges
    )

    assert by_id["raw.orders_cdc_stream"].type == NodeType.STREAM
    assert by_id["silver.stg_orders"].metadata["materialized"] == "transient_table"
    assert by_id["silver.tmp_scores"].metadata["materialized"] == "temp_table"

    assert by_id["silver.fn_double"].type == NodeType.FUNCTION
    assert by_id["silver.fn_double"].metadata["language"] == "sql"
    assert by_id["silver.fn_lookup"].metadata["materialized"] == "table_function"
    assert any(e.source == "silver.stg_orders" and e.target == "silver.fn_lookup" for e in g.edges)

    assert by_id["gold.sp_refresh"].type == NodeType.PROCEDURE
    assert by_id["gold.sp_refresh"].metadata["language"] == "sql"
    assert any(e.source == "gold.sp_refresh" and e.target == "gold.fct_orders" for e in g.edges)

    assert by_id["silver.tsk_root"].type == NodeType.TASK
    assert by_id["silver.tsk_root"].metadata["schedule"] == "5 MINUTE"
    assert by_id["silver.tsk_child"].type == NodeType.TASK
    assert any(e.source == "silver.tsk_root" and e.target == "silver.tsk_child" for e in g.edges)
    assert any(
        e.source == "raw.orders_cdc_stream" and e.target == "silver.tsk_root" for e in g.edges
    )
    assert any(e.source == "silver.tsk_child" and e.target == "gold.sp_refresh" for e in g.edges)

    assert by_id["gold.dt_rev"].type == NodeType.DYNAMIC_TABLE
    assert by_id["gold.dt_rev"].metadata["target_lag"] == "1 minute"
    assert by_id["gold.v_exec"].metadata["materialized"] == "secure_view"
    assert by_id["gold.v_exec"].metadata["secure"] == "true"
    assert by_id["gold.v_exec"].description == "Executive KPIs"
    assert by_id["gold.mv_exec"].type == NodeType.MATERIALIZED_VIEW
    assert by_id["gold.mv_exec"].description == "Fast executive KPIs"

    # MERGE column lineage + incremental strategy metadata
    assert by_id["gold.fct_orders"].metadata["incremental_strategy"] == "merge"
    merge_edge = next(
        e for e in g.edges if e.source == "silver.stg_orders" and e.target == "gold.fct_orders"
    )
    mapped = {(m.source_column, m.target_column) for m in merge_edge.column_lineage}
    assert ("amount", "amount") in mapped
    assert ("event_id", "event_id") in mapped

    # Mermaid shapes + Snowflake DROP keywords (fixes old MV skip bug)
    mmd = render_mermaid(g, direction="LR")
    assert 'n_raw_s3_events_stage{{"s3_events_stage"}}' in mmd
    assert 'n_raw_orders_cdc_stream{{"orders_cdc_stream"}}' in mmd
    assert 'n_silver_tsk_root[["tsk_root"]]' in mmd
    assert 'n_gold_dt_rev(["dt_rev"])' in mmd

    drop = generate_drop_script(g, ["raw.s3_events_stage"], dialect=Dialect.SNOWFLAKE)
    assert "DROP MATERIALIZED VIEW IF EXISTS gold.mv_exec;" in drop
    assert "DROP DYNAMIC TABLE IF EXISTS gold.dt_rev;" in drop
    assert "DROP TASK IF EXISTS silver.tsk_child;" in drop
    assert "DROP PROCEDURE IF EXISTS gold.sp_refresh;" in drop
    assert "DROP STREAM IF EXISTS raw.orders_cdc_stream;" in drop
    assert "DROP STAGE IF EXISTS raw.s3_events_stage;" in drop


def test_sql_multi_dialect_special_tables_macros_and_clickhouse_mv_to() -> None:
    pg_sql = """
    CREATE FOREIGN TABLE ext.users_fdw (id INT, email TEXT) SERVER crm_srv;
    CREATE UNLOGGED TABLE cache.sessions (id INT, user_id INT);
    CREATE TEMPORARY VIEW cache.v_tmp AS SELECT id, user_id FROM cache.sessions;
    CREATE TABLE dwh.users (id INT, email TEXT);
    INSERT INTO dwh.users (id, email)
      SELECT id, email FROM ext.users_fdw
      ON CONFLICT (id) DO UPDATE SET email = EXCLUDED.email;
    CREATE OR REPLACE FUNCTION dwh.fn_pl() RETURNS void LANGUAGE plpgsql AS $$
    BEGIN
      IF TRUE THEN
        CASE WHEN 1 = 1 THEN NULL END;
      END IF;
      INSERT INTO cache.sessions SELECT id, id FROM dwh.users;
    END;
    $$;
    """
    pg = parse_sql(pg_sql, dialect=Dialect.POSTGRES)
    pby = {n.id: n for n in pg.nodes}
    assert pby["ext.users_fdw"].metadata["materialized"] == "foreign_table"
    assert pby["ext.users_fdw"].metadata["foreign_server"] == "crm_srv"
    assert pby["cache.sessions"].metadata["materialized"] == "unlogged_table"
    assert pby["cache.v_tmp"].metadata["materialized"] == "temp_view"
    assert pby["dwh.users"].metadata["incremental_strategy"] == "merge"

    # DuckDB macro + SQL split fallback with nested BEGIN/IF/CASE/END
    duck_sql = """
    CREATE OR REPLACE MACRO my_add(a, b) AS (a + b);
    CREATE OR REPLACE MACRO tbl_m() AS TABLE SELECT id, email FROM ext.users_fdw;
    """
    duck = parse_sql(duck_sql, dialect=Dialect.DUCKDB)
    dby = {n.id: n for n in duck.nodes}
    assert dby["my_add"].type == NodeType.FUNCTION
    assert dby["my_add"].metadata["materialized"] == "macro"
    assert dby["tbl_m"].metadata["materialized"] == "macro"
    drop_duck = generate_drop_script(duck, ["my_add"], dialect=Dialect.DUCKDB)
    assert "DROP MACRO IF EXISTS my_add;" in drop_duck

    # Databricks/Spark streaming table + iceberg + external location + INSERT OVERWRITE
    spark_sql = """
    CREATE OR REFRESH STREAMING TABLE silver.st_clicks
      AS SELECT id, ts FROM bronze.raw_clicks;
    CREATE ICEBERG TABLE gold.ice_users (id INT, name STRING) LOCATION 's3://bucket/ice/';
    CREATE EXTERNAL TABLE bronze.ext_logs (id INT, msg STRING) LOCATION @raw_stage;
    INSERT OVERWRITE TABLE gold.ice_users SELECT id, msg FROM bronze.ext_logs;
    """
    sp = parse_sql(spark_sql, dialect=Dialect.SPARK)
    sby = {n.id: n for n in sp.nodes}
    assert sby["silver.st_clicks"].type == NodeType.DYNAMIC_TABLE
    assert sby["silver.st_clicks"].metadata["materialized"] == "streaming_table"
    assert sby["gold.ice_users"].metadata["materialized"] == "iceberg_table"
    assert sby["gold.ice_users"].metadata["incremental_strategy"] == "insert_overwrite"
    assert sby["bronze.ext_logs"].metadata["materialized"] == "external_table"
    assert any(n.type == NodeType.STAGE and n.label == "@raw_stage" for n in sp.nodes)
    assert "DROP STREAMING TABLE IF EXISTS silver.st_clicks;" in generate_drop_script(
        sp, ["silver.st_clicks"], dialect=Dialect.SPARK
    )
    assert "DROP EXTERNAL TABLE IF EXISTS bronze.ext_logs;" in generate_drop_script(
        sp, ["bronze.ext_logs"], dialect=Dialect.SPARK
    )

    # ClickHouse MATERIALIZED VIEW ... TO <target>
    ch_sql = """
    CREATE TABLE analytics.raw_events (user_id UInt64, revenue Float64) ENGINE = MergeTree();
    CREATE TABLE analytics.daily_rev (user_id UInt64, total Float64) ENGINE = SummingMergeTree();
    CREATE MATERIALIZED VIEW analytics.mv_daily_rev TO analytics.daily_rev
      AS SELECT user_id, sum(revenue) AS total FROM analytics.raw_events GROUP BY user_id;
    """
    ch = parse_sql(ch_sql, dialect=Dialect.CLICKHOUSE)
    assert any(
        e.source == "analytics.mv_daily_rev" and e.target == "analytics.daily_rev" for e in ch.edges
    )

    # Procedural splitter keeps BEGIN ... END as one statement
    stmts = _split_statements_fallback(
        """
        CREATE PROCEDURE p1() BEGIN
          IF 1=1 THEN
            INSERT INTO a SELECT * FROM b;
          END IF;
          CASE WHEN 1=1 THEN SELECT 1; END;
        END;
        SELECT 1;
        """
    )
    assert len(stmts) == 2
    assert "INSERT INTO a" in stmts[0]


def test_dbt_project_inheritance_python_models_analyses_and_saved_queries(tmp_path: Path) -> None:
    (tmp_path / "dbt_project.yml").write_text(
        """
name: acme_dw
model-paths: ["models"]
analysis-paths: ["analyses"]
models:
  acme_dw:
    +materialized: view
    staging:
      +schema: stg
    marts:
      +materialized: table
      +schema: gold
      +tags: ["core"]
snapshots:
  acme_dw:
    +strategy: timestamp
""",
        encoding="utf-8",
    )
    (tmp_path / "models/staging").mkdir(parents=True)
    (tmp_path / "models/marts").mkdir(parents=True)
    (tmp_path / "snapshots").mkdir(parents=True)
    (tmp_path / "analyses").mkdir(parents=True)

    (tmp_path / "models/staging/sources.yml").write_text(
        """
version: 2
sources:
  - name: raw
    tables:
      - name: orders
""",
        encoding="utf-8",
    )
    (tmp_path / "models/staging/stg_orders.sql").write_text(
        "SELECT id, amount FROM {{ source('raw', 'orders') }}\n", encoding="utf-8"
    )
    (tmp_path / "models/marts/schema.yml").write_text(
        """
version: 2
models:
  - name: fct_orders
    description: Fact orders
    config:
      materialized: incremental
      incremental_strategy: merge
      unique_key: id
      contract:
        enforced: true
exposures:
  - name: exec_dashboard
    depends_on:
      - ref('fct_orders')
metrics:
  - name: total_revenue
    type_params:
      measure: fct_orders
saved_queries:
  - name: sq_monthly_rev
    description: Monthly revenue export
    query_params:
      metrics:
        - total_revenue
""",
        encoding="utf-8",
    )
    (tmp_path / "models/marts/fct_orders.sql").write_text(
        "SELECT id, amount FROM {{ ref('stg_orders') }}\n", encoding="utf-8"
    )
    (tmp_path / "models/marts/int_py_score.py").write_text(
        """
def model(dbt, session):
    dbt.config(materialized="incremental", incremental_strategy="delete+insert", unique_key="id")
    orders = dbt.ref("fct_orders")
    raw_df = dbt.source("raw", "orders")
    return orders
""",
        encoding="utf-8",
    )
    (tmp_path / "models/marts/dyn_override.sql").write_text(
        "{{ config(materialized='dynamic_table', target_lag='2 minutes') }}\nSELECT * FROM {{ ref('fct_orders') }}\n",
        encoding="utf-8",
    )
    (tmp_path / "snapshots/snp_orders.sql").write_text(
        "{% snapshot snp_orders %}\nSELECT * FROM {{ ref('stg_orders') }}\n{% endsnapshot %}\n",
        encoding="utf-8",
    )
    (tmp_path / "analyses/adhoc_audit.sql").write_text(
        "SELECT * FROM {{ ref('fct_orders') }}\n", encoding="utf-8"
    )

    g = parse_dbt_project(tmp_path)
    by_id = {n.id: n for n in g.nodes}

    assert by_id["model.acme_dw.stg_orders"].metadata["materialized"] == "view"
    assert by_id["model.acme_dw.stg_orders"].schema == "stg"
    # schema.yml overrides dbt_project.yml (+materialized: table)
    fct = by_id["model.acme_dw.fct_orders"]
    assert fct.metadata["materialized"] == "incremental"
    assert fct.metadata["incremental_strategy"] == "merge"
    assert fct.metadata["unique_key"] == "id"
    assert fct.metadata["contract_enforced"] == "true"
    # inline SQL overrides dbt_project.yml
    dyn = by_id["model.acme_dw.dyn_override"]
    assert dyn.metadata["materialized"] == "dynamic_table"
    assert dyn.metadata["target_lag"] == "2 minutes"
    # Python model parsed with dbt.config / dbt.ref / dbt.source
    pym = by_id["model.acme_dw.int_py_score"]
    assert pym.metadata["language"] == "python"
    assert pym.metadata["incremental_strategy"] == "delete+insert"
    assert any(e.source == "model.acme_dw.fct_orders" and e.target == pym.id for e in g.edges)
    # Analysis & saved_query
    assert by_id["analysis.acme_dw.adhoc_audit"].type == NodeType.DBT_ANALYSIS
    assert by_id["saved_query.acme_dw.sq_monthly_rev"].type == NodeType.DBT_SAVED_QUERY
    assert any(
        e.source == "metric.acme_dw.total_revenue"
        and e.target == "saved_query.acme_dw.sq_monthly_rev"
        for e in g.edges
    )

    # Mermaid + DROP skips non-droppable dbt objects
    mmd = render_mermaid(g)
    assert 'n_analysis_acme_dw_adhoc_audit("adhoc_audit")' in mmd
    assert 'n_saved_query_acme_dw_sq_monthly_rev("sq_monthly_rev")' in mmd
    drop = generate_drop_script(
        g, ["model.acme_dw.stg_orders", "analysis.acme_dw.adhoc_audit"], dialect=Dialect.DBT
    )
    assert "DROP VIEW IF EXISTS stg.stg_orders;" in drop
    assert "DROP TABLE IF EXISTS gold.fct_orders;" in drop
    assert "DROP DYNAMIC TABLE IF EXISTS gold.dyn_override;" in drop
    assert "adhoc_audit;" not in drop
    assert "sq_monthly_rev;" not in drop


def test_dbt_manifest_metadata_python_skip_and_non_empty_merge() -> None:
    manifest = {
        "metadata": {"dbt_schema_version": "https://schemas.getdbt.com/dbt/manifest/v12.json"},
        "nodes": {
            "model.p.py_m": {
                "resource_type": "model",
                "name": "py_m",
                "schema": "ml",
                "language": "python",
                "raw_code": "def model(dbt, session): return dbt.ref('base')",
                "config": {
                    "materialized": "table",
                    "contract": {"enforced": True},
                },
                "depends_on": {"nodes": ["model.p.base"]},
            },
            "model.p.base": {
                "resource_type": "model",
                "name": "base",
                "schema": "stg",
                "config": {
                    "materialized": "incremental",
                    "incremental_strategy": "microbatch",
                    "unique_key": ["id", "ds"],
                    "on_schema_change": "append_new_columns",
                },
                "depends_on": {"nodes": []},
            },
            "model.p.st_m": {
                "resource_type": "model",
                "name": "st_m",
                "schema": "gold",
                "config": {"materialized": "streaming_table"},
                "depends_on": {"nodes": ["model.p.base"]},
            },
            "analysis.p.a1": {
                "resource_type": "analysis",
                "name": "a1",
                "depends_on": {"nodes": ["model.p.base"]},
            },
        },
        "saved_queries": {
            "saved_query.p.sq1": {
                "resource_type": "saved_query",
                "name": "sq1",
                "depends_on": {"nodes": ["model.p.base"]},
            }
        },
    }
    g = parse_dbt_manifest(manifest)
    by_id = {n.id: n for n in g.nodes}
    assert by_id["model.p.py_m"].metadata["language"] == "python"
    assert by_id["model.p.py_m"].metadata["contract_enforced"] == "true"
    assert by_id["model.p.base"].metadata["incremental_strategy"] == "microbatch"
    assert by_id["model.p.base"].metadata["on_schema_change"] == "append_new_columns"
    assert by_id["analysis.p.a1"].type == NodeType.DBT_ANALYSIS
    assert by_id["saved_query.p.sq1"].type == NodeType.DBT_SAVED_QUERY
    drop = generate_drop_script(g, ["model.p.base"], dialect=Dialect.DBT)
    assert "DROP STREAMING TABLE IF EXISTS gold.st_m;" in drop
    assert "DROP TABLE IF EXISTS stg.base;" in drop


def test_denodo_extended_object_types_cache_and_drop() -> None:
    vql = """
    CREATE DATASOURCE JDBC ds_erp;
    CREATE WRAPPER JDBC w_orders DATASOURCENAME = ds_erp;
    CREATE TABLE raw.bv_orders (id:int, amount:double)
      CACHE FULL
      ADD SEARCHMETHOD bv_orders (WRAPPER (jdbc w_orders));
    CREATE INTERFACE VIEW dm.iv_orders (id:int, amount:double) AS SELECT id, amount FROM raw.bv_orders;
    CREATE MATERIALIZED TABLE dm.mt_orders (id:int, amount:double)
      CACHE PARTIAL
      AS SELECT id, amount FROM raw.bv_orders;
    CREATE EXTERNAL TABLE dm.ext_orders (id:int, amount:double) AS SELECT id, amount FROM raw.bv_orders;
    CREATE TEMPORARY TABLE dm.tmp_orders (id:int) AS SELECT id FROM raw.bv_orders;
    CREATE REMOTE TABLE dm.rem_orders (id:int) AS SELECT id FROM raw.bv_orders;
    CREATE SUMMARY dm.sm_orders (id:int, total:double)
      AS SELECT id, SUM(amount) AS total FROM raw.bv_orders GROUP BY id;
    CREATE VQL PROCEDURE dm.sp_orders (IN p_id INT)
      AS (SELECT id FROM dm.sm_orders);
    """
    g = parse_denodo(vql)
    by_id = {n.id: n for n in g.nodes}
    assert by_id["raw.bv_orders"].metadata["cache_mode"] == "full"
    assert by_id["dm.iv_orders"].metadata["materialized"] == "interface_view"
    assert by_id["dm.mt_orders"].metadata["materialized"] == "materialized_table"
    assert by_id["dm.mt_orders"].metadata["cache_mode"] == "partial"
    assert by_id["dm.ext_orders"].metadata["materialized"] == "external_table"
    assert by_id["dm.tmp_orders"].metadata["materialized"] == "temp_table"
    assert by_id["dm.rem_orders"].metadata["materialized"] == "remote_table"
    assert by_id["dm.sm_orders"].type == NodeType.DYNAMIC_TABLE
    assert by_id["dm.sm_orders"].metadata["materialized"] == "summary"
    assert by_id["dm.sp_orders"].type == NodeType.PROCEDURE
    assert any(e.source == "dm.sm_orders" and e.target == "dm.sp_orders" for e in g.edges)

    drop = generate_drop_script(g, ["raw.bv_orders"], dialect=Dialect.DENODO)
    assert "DROP INTERFACE VIEW IF EXISTS dm.iv_orders;" in drop
    assert "DROP MATERIALIZED TABLE IF EXISTS dm.mt_orders;" in drop
    assert "DROP EXTERNAL TABLE IF EXISTS dm.ext_orders;" in drop
    assert "DROP REMOTE TABLE IF EXISTS dm.rem_orders;" in drop
    assert "DROP SUMMARY IF EXISTS dm.sm_orders;" in drop
    assert "DROP PROCEDURE IF EXISTS dm.sp_orders;" in drop
    assert "ds_erp;" not in drop
