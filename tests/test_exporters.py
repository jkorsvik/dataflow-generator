from __future__ import annotations

import json
import re

from data_flow_generator.exporters import generate_drop_script, render_html, render_mermaid
from data_flow_generator.models import DataFlowGraph, Dialect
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
