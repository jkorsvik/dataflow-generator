"""Use an intentionally out-of-order dbt project as an interoperability fixture."""

from pathlib import Path

from data_flow_generator import parse, trace_column_lineage
from data_flow_generator.parsers.dbt import parse_dbt_sql

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/dbt_orders"


def test_metric_trace_reaches_both_raw_columns() -> None:
    graph = parse(EXAMPLE)
    nodes = graph.node_map()
    assert graph.warnings == []
    assert (len(nodes), len(graph.edges)) == (12, 13)
    model = nodes["model.shop.customer_orders"]
    assert model.metadata["materialized"] == "table"
    assert model.full_name == "orders_for_reporting"
    assert model.columns[0].is_pk and model.columns[1].is_fk
    assert nodes["source.shop.sales.orders"].full_name == "landing.raw_orders"
    assert nodes["metric.shop.weekly_sales"].metadata["window"] == "1 week"
    trace = trace_column_lineage(graph, "metric.shop.weekly_sales", "weekly_sales")
    assert {column for node, column in trace["nodes"] if node == "source.shop.sales.orders"} == {
        "amount",
        "discount",
    }
    assert ["metric.shop.net_sales", "net_sales"] in trace["nodes"]
    assert ["metric.shop.order_count", "order_count"] not in trace["nodes"]
    assert not any(e.column_lineage for e in graph.edges if e.target == "metric.shop.order_count")
    assert {e.source for e in graph.edges if e.target == "metric.shop.discount_rate"} == {
        "metric.shop.discount",
        "metric.shop.gross_sales",
    }


def test_ctes_preserve_original_sql_and_do_not_bypass_intermediate_steps() -> None:
    graph = parse(EXAMPLE)
    incoming = "model.shop.stg_sales::cte::incoming"
    assert graph.node_map()[incoming].definition == "select * from {{ sales }}"
    assert [e.target for e in graph.edges if e.source == "source.shop.sales.orders"] == [incoming]
    mappings = [m for e in graph.edges if e.source == incoming for m in e.column_lineage]
    assert {m.source_column for m in mappings if m.target_column == "order_number"} == {
        "ordered_at",
        "customer_id",
    }
    assert [m.source_column for m in mappings if m.target_column == "order_date"] == ["ordered_at"]


def test_macro_cte_and_qualified_ref_keep_their_identity() -> None:
    graph = parse_dbt_sql(
        """{# {{ ref('ignored') }} #}
        WITH dates AS ({{ calendar('Å') }}),
        totals AS (SELECT a."partition" + b.cost AS value
                   FROM {{- ref('vendors', 'stock') -}} a
                   JOIN {{ ref(model_name='stock') }} b ON a.id=b.id)
        SELECT * FROM totals""",
        r"C:\work\Å\stats.SQL",
    )
    assert list(graph.node_map()) == [
        "model.dbt.stock",
        "model.stats",
        "model.stats::cte::dates",
        "model.stats::cte::totals",
        "model.vendors.stock",
    ]
    dates = graph.node_map()["model.stats::cte::dates"]
    assert dates.definition == "{{ calendar('Å') }}" and dates.columns == []
    assert len(graph.warnings) == 1 and "Unexpanded" in graph.warnings[0]
    assert {e.source for e in graph.edges if e.target.endswith("::totals")} == {
        "model.vendors.stock",
        "model.dbt.stock",
    }


def test_legacy_semantic_model_and_missing_dependencies(tmp_path: Path) -> None:
    (tmp_path / "dbt_project.yml").write_text("name: shop\n", encoding="utf-8")
    models = tmp_path / "models"
    models.mkdir()
    (models / "sales.sql").write_text("select 12 as price", encoding="utf-8")
    (models / "schema.yml").write_text(
        """
semantic_models:
  - name: sales_sm
    model: ref('sales')
    measures:
      - {name: sales_total, agg: sum, expr: price}
metrics:
  - name: revenue
    type: simple
    type_params: {measure: {name: sales_total}}
  - name: missing
    type: derived
    input_metrics: [unknown, revenue, revenue]
  - name: missing
  - name: dangling
    type_params: {measure: absent}
exposures:
  - name: board
    depends_on: ["ref('unavailable')"]
""",
        encoding="utf-8",
    )
    graph = parse(tmp_path)
    trace = trace_column_lineage(graph, "metric.shop.revenue", "revenue")
    assert ["model.shop.sales", "price"] in trace["nodes"]
    assert ["semantic_model.shop.sales_sm", "sales_total"] in trace["nodes"]
    assert len(graph.edges) == 3
    for issue in (
        "unresolved input",
        "Duplicate metric",
        "unresolved measure",
        "unresolved dependency",
    ):
        assert any(issue in warning for warning in graph.warnings)


def test_seed_snapshot_and_cyclic_references(tmp_path: Path) -> None:
    (tmp_path / "dbt_project.yml").write_text("name: dbt\n", encoding="utf-8")
    for folder in ("models", "seeds", "snapshots"):
        (tmp_path / folder).mkdir()
    (tmp_path / "seeds/items.csv").write_text('id,"price, USD"\n1,10\n', encoding="utf-8")
    (tmp_path / "snapshots/history.sql").write_text(
        "{% snapshot prices %} select * from {{ ref('items') }} {% endsnapshot %}", encoding="utf-8"
    )
    (tmp_path / "models/a.sql").write_text("select * from {{ ref('b') }}", encoding="utf-8")
    (tmp_path / "models/b.sql").write_text("select * from {{ ref('a') }}", encoding="utf-8")
    (tmp_path / "models/c.sql").write_text("select * from {{ ref('prices') }}", encoding="utf-8")
    graph = parse(tmp_path)
    assert any("Cyclic" in warning for warning in graph.warnings)
    assert [c.name for c in graph.node_map()["model.dbt.c"].columns] == ["id", "price, USD"]
    assert {e.source for e in graph.edges} == {
        "model.dbt.a",
        "model.dbt.b",
        "seed.dbt.items",
        "snapshot.dbt.prices",
    }


def test_preview_order_preserves_unselected_cte_paths() -> None:
    from data_flow_generator.exporters import generate_drop_script

    graph = parse(EXAMPLE)
    for include in (True, False):
        targets = ["model.shop.stg_sales"]
        if not include:
            targets.append("model.shop.customer_orders")
        sql = generate_drop_script(graph, targets, include_dependents=include)
        assert [line for line in sql.splitlines() if line.startswith("DROP ")] == [
            "DROP TABLE IF EXISTS orders_for_reporting;",
            "DROP VIEW IF EXISTS stg_sales;",
        ]
