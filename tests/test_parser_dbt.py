from __future__ import annotations

import json
from pathlib import Path

from data_flow_generator.models import Dialect, EdgeKind, NodeType
from data_flow_generator.parsers import parse


def test_parse_dbt_manifest_json(tmp_path: Path) -> None:
    manifest = {
        "metadata": {"dbt_schema_version": "https://schemas.getdbt.com/dbt/manifest/v12.json"},
        "sources": {
            "source.shop.raw.orders": {
                "source_name": "raw",
                "name": "orders",
                "database": "analytics",
                "schema": "raw",
                "description": "Raw orders feed",
                "tags": ["raw"],
            }
        },
        "nodes": {
            "seed.shop.country_codes": {
                "resource_type": "seed",
                "name": "country_codes",
                "database": "analytics",
                "schema": "seeds",
                "fqn": ["shop", "country_codes"],
                "depends_on": {"nodes": []},
            },
            "model.shop.stg_orders": {
                "resource_type": "model",
                "name": "stg_orders",
                "database": "analytics",
                "schema": "staging",
                "fqn": ["shop", "staging", "stg_orders"],
                "raw_code": "SELECT * FROM {{ source('raw', 'orders') }}",
                "config": {"materialized": "view"},
                "depends_on": {"nodes": ["source.shop.raw.orders"]},
            },
            "model.shop.mart_orders": {
                "resource_type": "model",
                "name": "mart_orders",
                "database": "analytics",
                "schema": "marts",
                "fqn": ["shop", "marts", "mart_orders"],
                "raw_code": "SELECT * FROM {{ ref('stg_orders') }} JOIN {{ ref('country_codes') }} ON true",
                "config": {"materialized": "table"},
                "depends_on": {"nodes": ["model.shop.stg_orders", "seed.shop.country_codes"]},
            },
            "test.shop.not_null_orders_id": {
                "resource_type": "test",
                "name": "not_null_orders_id",
                "depends_on": {"nodes": ["model.shop.mart_orders"]},
            },
        },
        "exposures": {
            "exposure.shop.exec_dashboard": {
                "name": "exec_dashboard",
                "type": "dashboard",
                "description": "Executive KPI dashboard",
                "depends_on": {"nodes": ["model.shop.mart_orders"]},
            }
        },
    }
    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_text(json.dumps(manifest), encoding="utf-8")

    graph = parse(manifest_file)
    assert graph.dialect == Dialect.DBT
    nodes = graph.node_map()
    assert "test.shop.not_null_orders_id" not in nodes
    assert nodes["source.shop.raw.orders"].type == NodeType.DBT_SOURCE
    assert nodes["model.shop.stg_orders"].type == NodeType.DBT_MODEL
    assert nodes["model.shop.stg_orders"].folder == "staging"
    assert nodes["seed.shop.country_codes"].type == NodeType.DBT_SEED
    assert nodes["exposure.shop.exec_dashboard"].type == NodeType.DBT_EXPOSURE

    edge_map = {(e.source, e.target): e.kind for e in graph.edges}
    assert edge_map[("source.shop.raw.orders", "model.shop.stg_orders")] == EdgeKind.DBT_SOURCE
    assert edge_map[("model.shop.stg_orders", "model.shop.mart_orders")] == EdgeKind.DBT_REF
    assert edge_map[("seed.shop.country_codes", "model.shop.mart_orders")] == EdgeKind.DBT_REF
    assert (
        edge_map[("model.shop.mart_orders", "exposure.shop.exec_dashboard")]
        == EdgeKind.DBT_EXPOSURE
    )


def test_parse_dbt_project_directory(tmp_path: Path) -> None:
    proj = tmp_path / "jaffle"
    (proj / "models" / "staging").mkdir(parents=True)
    (proj / "models" / "marts").mkdir(parents=True)
    (proj / "seeds").mkdir()

    (proj / "dbt_project.yml").write_text("name: jaffle\n", encoding="utf-8")
    (proj / "seeds" / "payments.csv").write_text("id,amount\n1,10\n", encoding="utf-8")
    (proj / "models" / "staging" / "sources.yml").write_text(
        """
version: 2
sources:
  - name: raw
    database: prod
    schema: raw_ecom
    tables:
      - name: orders
        description: Raw order table
models:
  - name: mart_revenue
    description: Revenue mart
    tags: [finance]
""",
        encoding="utf-8",
    )
    (proj / "models" / "staging" / "stg_orders.sql").write_text(
        "{{ config(materialized='view') }}\nSELECT * FROM {{ source('raw', 'orders') }}",
        encoding="utf-8",
    )
    (proj / "models" / "marts" / "mart_revenue.sql").write_text(
        """
{{ config(materialized='table', schema='marts') }}
WITH base_orders AS (
    SELECT * FROM {{ ref('stg_orders') }}
)
SELECT * FROM base_orders JOIN {{ ref('payments') }} ON true
""",
        encoding="utf-8",
    )

    graph = parse(proj)
    assert graph.dialect == Dialect.DBT
    nodes = graph.node_map()
    assert nodes["source.jaffle.raw.orders"].description == "Raw order table"
    assert nodes["model.jaffle.mart_revenue"].tags == ["finance"]
    assert nodes["model.jaffle.mart_revenue::cte::base_orders"].type == NodeType.CTE

    pairs = {(e.source, e.target) for e in graph.edges}
    assert ("source.jaffle.raw.orders", "model.jaffle.stg_orders") in pairs
    assert ("model.jaffle.stg_orders", "model.jaffle.mart_revenue::cte::base_orders") in pairs
    assert ("model.jaffle.mart_revenue::cte::base_orders", "model.jaffle.mart_revenue") in pairs
    assert ("seed.jaffle.payments", "model.jaffle.mart_revenue") in pairs


def test_parse_standalone_dbt_sql_file(tmp_path: Path) -> None:
    model = tmp_path / "fct_orders.sql"
    model.write_text(
        "SELECT * FROM {{ ref('stg_orders') }} JOIN {{ source('erp', 'customers') }} ON true",
        encoding="utf-8",
    )
    graph = parse(model)
    assert graph.dialect == Dialect.DBT
    pairs = {(e.source, e.target) for e in graph.edges}
    assert any(s.endswith("stg_orders") and t == "model.fct_orders" for s, t in pairs)
    assert any("erp.customers" in s and t == "model.fct_orders" for s, t in pairs)
