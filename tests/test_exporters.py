from __future__ import annotations

import json
import re

from data_flow_generator.exporters import (
    generate_drop_script,
    render_html,
    render_mermaid,
    structure_only_graph,
)
from data_flow_generator.models import ColumnMapping, DataFlowGraph, Dialect
from data_flow_generator.parsers import parse_sql


def test_render_html_offline_zero_cdn_and_safe_script_escape() -> None:
    sql = """
    CREATE VIEW v_test AS SELECT '</script><!--xss' AS marker FROM base_tbl;
    """
    graph = parse_sql(sql, dialect=Dialect.POSTGRES)
    html_out = render_html(graph, title="Offline Test", theme="dark", focus=["v_test"])

    assert "<!doctype html>" in html_out.lower()
    assert '<script id="dataflow-payload" type="application/json">' in html_out
    assert "__DATAFLOW_PAYLOAD__" not in html_out
    assert "Offline Test" in html_out
    assert '"theme": "dark"' in html_out
    assert "https://cdn." not in html_out and "https://unpkg." not in html_out
    assert "<script src=" not in html_out
    assert '<link rel="stylesheet"' not in html_out

    # Extract embedded payload JSON and verify it parses cleanly without breaking <script>
    match = re.search(
        r'<script id="dataflow-payload" type="application/json">(.*?)</script>',
        html_out,
        re.DOTALL,
    )
    assert match is not None
    payload = json.loads(match.group(1))
    assert payload["title"] == "Offline Test"
    assert payload["theme"] == "dark"
    assert payload["focus"] == ["v_test"]
    parsed = payload["graph"]
    assert parsed["version"] == "2.1"
    assert any(n["id"] == "v_test" for n in parsed["nodes"])
    # Ensure raw </script> never leaked into the script tag body
    assert "</script>" not in match.group(1)


def test_render_mermaid_and_drop_script() -> None:
    sql = """
    CREATE TABLE base_a (id INT PRIMARY KEY);
    CREATE VIEW mid_v AS SELECT * FROM base_a;
    CREATE MATERIALIZED VIEW top_mv AS SELECT * FROM mid_v;
    """
    graph: DataFlowGraph = parse_sql(sql, dialect=Dialect.POSTGRES)
    mermaid = render_mermaid(graph, direction="TB")
    assert mermaid.startswith("flowchart TB")
    assert "n_base_a --> n_mid_v" in mermaid
    assert "n_mid_v --> n_top_mv" in mermaid

    drop_sql = generate_drop_script(graph, ["base_a"], cascade=True)
    lines = [ln for ln in drop_sql.splitlines() if ln.startswith("DROP ")]
    assert lines == [
        "DROP MATERIALIZED VIEW IF EXISTS top_mv CASCADE;",
        "DROP VIEW IF EXISTS mid_v CASCADE;",
        "DROP TABLE IF EXISTS base_a CASCADE;",
    ]

    # Test Denodo datasource, wrapper, base_view, association export & DROP
    from data_flow_generator.parsers import parse_denodo

    vql_g = parse_denodo(
        "CREATE DATASOURCE JDBC ds1;\n"
        "CREATE WRAPPER JDBC w1 DATASOURCENAME = ds1;\n"
        "CREATE TABLE bv1 (id:int) ADD SEARCHMETHOD bv1 (WRAPPER (jdbc w1));\n"
        "CREATE TABLE bv2 (id:int);\n"
        "CREATE ASSOCIATION a1 ENDPOINT r1 bv1 ENDPOINT r2 bv2;\n"
    )
    mmd = render_mermaid(vql_g, direction="LR")
    assert "n_ds1 -. wrapper .-> n_w1" in mmd
    assert "n_bv1 <-- assoc --> n_bv2" in mmd
    vql_drop = generate_drop_script(vql_g, ["w1"])
    assert "DROP WRAPPER IF EXISTS w1;" in vql_drop
    assert "DROP VIEW IF EXISTS bv1;" in vql_drop


def test_snowflake_medallion_contract() -> None:
    from pathlib import Path

    sample = Path(__file__).parents[1] / "examples/snowflake_medallion.sql"
    graph = parse_sql(sample.read_text(), source_name=sample.name)
    assert graph.dialect == Dialect.SNOWFLAKE
    assert (len(graph.nodes), len(graph.edges)) == (19, 20)
    target = "gold.mv_daily_gmv"
    assert any(e.source == "gold.fct_orders" and e.target == target for e in graph.edges)
    for include in (False, True):
        sql = generate_drop_script(graph, [target], cascade=True, include_dependents=include)
        expected = ["DROP MATERIALIZED VIEW IF EXISTS gold.mv_daily_gmv;"]
        if include:
            expected.insert(0, "DROP VIEW IF EXISTS gold.rpt_executive_kpis;")
        assert [line for line in sql.splitlines() if line.startswith("DROP ")] == expected


def test_html_preserves_markers_in_sql_and_title() -> None:
    text = "__TITLE__ __GRAPH_JSON__ __THEME__ __FOCUS_JSON__ __DATAFLOW_PAYLOAD__"
    sql = f"CREATE VIEW test AS SELECT '{text}' AS marker FROM orders"
    graph = parse_sql(sql, dialect=Dialect.POSTGRES)
    document = render_html(graph, title=text)
    assert f"<title>{text}</title>" in document
    raw = document.split('id="dataflow-payload" type="application/json">', 1)[1].split(
        "</script>", 1
    )[0]
    assert json.loads(raw)["graph"] == graph.to_dict()


def test_structure_only_excludes_all_descriptive_fields() -> None:
    graph = parse_sql("CREATE TABLE costs(amount INT);", dialect=Dialect.POSTGRES)
    node = graph.nodes[0]
    node.metadata["owner"] = node.description = node.folder = graph.source = "private"
    node.tags = ["private"]
    graph.warnings = ["private"]
    stripped = structure_only_graph(graph)
    assert "private" not in stripped.to_json()
    assert stripped.warnings
    assert stripped.nodes[0].columns[0].data_type == node.columns[0].data_type
    assert node.metadata["owner"] == "private"


def test_unknown_transform_is_not_presented_as_a_value_copy() -> None:
    graph = parse_sql("CREATE VIEW sales AS SELECT amount FROM orders", dialect=Dialect.POSTGRES)
    graph.edges[0].column_lineage = [ColumnMapping("amount", "amount", "private formula")]
    result = structure_only_graph(graph)
    assert "private" not in result.to_json()
    mapping = DataFlowGraph.from_dict(result.to_dict()).edges[0].column_lineage[0]
    assert mapping.transform == "unknown"
    assert (
        ColumnMapping.from_dict({"source_column": "a", "target_column": "b"}).transform == "direct"
    )


def test_script_preview_handles_unusual_names_and_single_line_comments() -> None:
    graph = parse_sql("CREATE TABLE orders(id INT);", dialect=Dialect.POSTGRES)
    node = graph.nodes[0]
    node.id = "order\nhistory"
    node.full_name = "reports.Sales reports"
    for dialect, name in [
        (Dialect.POSTGRES, 'reports."Sales reports"'),
        (Dialect.TSQL, "reports.[Sales reports]"),
        (Dialect.MYSQL, "reports.`Sales reports`"),
    ]:
        sql = generate_drop_script(graph, [node.id], dialect=dialect)
        assert f"DROP TABLE IF EXISTS {name};" in sql
        assert len(sql.splitlines()) == 3
    node.full_name = "invalid;"
    skipped = generate_drop_script(graph, [node.id])
    assert "manual review" in skipped
    assert all(line.startswith("-- ") for line in skipped.splitlines())


def test_structure_only_replaces_calculated_headings_and_mapping_endpoints() -> None:
    sql = (
        "CREATE TABLE sales(amount INT, expression_1 INT);"
        "CREATE VIEW totals AS SELECT expression_1, SUM(amount * 29), 'private value' "
        "FROM sales GROUP BY expression_1;"
        "CREATE VIEW public_totals AS SELECT * FROM totals;"
        'CREATE VIEW indirect AS SELECT "sum((amount * 29))" FROM public_totals;'
        'SELECT "sum((amount * 29))" AS combined FROM indirect;'
    )
    original = parse_sql(sql, dialect="duckdb")
    restored = parse_sql(original.to_json(), source_name="review.json")
    assert restored.node_map()["totals"].columns[1].is_expression_name
    stripped = structure_only_graph(restored)
    export = stripped.to_json()
    assert "private value" not in export
    assert "amount * 29" not in export
    assert "is_expression_name" not in export
    assert "amount * 29" in restored.to_json()
    for name in ("totals", "public_totals"):
        assert [c.name for c in stripped.node_map()[name].columns] == [
            "expression_1",
            "expression_2",
            "expression_3",
        ]
    assert ColumnMapping("amount", "expression_2", "aggregation") in next(
        e.column_lineage for e in stripped.edges if e.source == "sales"
    )
    assert ColumnMapping("expression_2", "expression_2", "direct") in next(
        e.column_lineage for e in stripped.edges if e.source == "totals"
    )
    assert ColumnMapping("expression_2", "expression_1", "direct") in next(
        e.column_lineage for e in stripped.edges if e.source == "public_totals"
    )
    assert ColumnMapping("expression_1", "combined", "direct") in next(
        e.column_lineage for e in stripped.edges if e.source == "indirect"
    )


def test_structure_only_keeps_unrelated_same_named_column() -> None:
    graph = parse_sql(
        'CREATE TABLE goods ("sum" INT);SELECT sum(price) FROM orders;',
        dialect="postgres",
    )
    result = structure_only_graph(graph)
    assert result.node_map()["goods"].columns[0].name == "sum"
    assert result.node_map()["query::1"].columns[0].name == "expression_1"
