from __future__ import annotations

import json
from pathlib import Path

import pytest

from data_flow_generator import __version__
from data_flow_generator.cli import main


def test_cli_version_matches_project(capsys: pytest.CaptureFixture[str]) -> None:
    import tomllib

    config = Path(__file__).resolve().parents[1] / "pyproject.toml"
    assert tomllib.loads(config.read_text(encoding="utf-8"))["project"]["version"] == __version__
    with pytest.raises(SystemExit) as result:
        main(["--version"])
    assert result.value.code == 0
    assert capsys.readouterr().out.strip() == f"dataflow {__version__}"


def test_cli_build_shorthand_json_mermaid_and_html(tmp_path: Path) -> None:
    vql = tmp_path / "demo.vql"
    vql.write_text(
        "CREATE OR REPLACE VIEW db1.v_out AS SELECT * FROM db2.t_src;\n"
        "CREATE OR REPLACE TABLE db2.t_orphan (id:int);\n",
        encoding="utf-8",
    )

    html_out = tmp_path / "out.html"
    assert main(["build", str(vql), "-o", str(html_out), "--no-orphans"]) == 0
    assert html_out.is_file()
    html_text = html_out.read_text(encoding="utf-8")
    assert "<script src=" not in html_text
    assert "https://cdn." not in html_text and "https://unpkg." not in html_text

    # Shorthand invocation without 'build'
    json_out = tmp_path / "out.json"
    assert main([str(vql), "--format", "json", "-o", str(json_out), "--focus", "v_out"]) == 0
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert payload["version"] == "2.1"
    assert payload["stats"]["node_count"] == 2

    # Legacy -m flag
    mmd_out = tmp_path / "out.mmd"
    assert main(["-m", str(vql), "--format", "mermaid", "-o", str(mmd_out)]) == 0
    assert "flowchart LR" in mmd_out.read_text(encoding="utf-8")


def test_cli_inspect_lineage_columns_and_drop_script(tmp_path: Path, capsys) -> None:
    sql = tmp_path / "shop.sql"
    sql.write_text(
        "CREATE TABLE raw_orders (id INT PRIMARY KEY, amount NUMERIC);\n"
        "CREATE VIEW stg_orders AS SELECT id, amount FROM raw_orders;\n"
        "CREATE VIEW mart_orders AS SELECT SUM(amount) AS total_rev FROM stg_orders;\n",
        encoding="utf-8",
    )

    assert main(["inspect", str(sql), "--json"]) == 0
    out_inspect = json.loads(capsys.readouterr().out)
    assert out_inspect["stats"]["node_count"] == 3

    assert main(["lineage", str(sql), "stg_orders", "--json"]) == 0
    out_lin = json.loads(capsys.readouterr().out)
    assert out_lin["upstream"] == ["raw_orders"]
    assert out_lin["downstream"] == ["mart_orders"]

    assert main(["columns", str(sql), "mart_orders", "--json"]) == 0
    out_cols = json.loads(capsys.readouterr().out)
    assert out_cols["columns"][0]["name"] == "total_rev"

    assert main(["columns", str(sql), "raw_orders"]) == 0
    assert "id: INT [PK]" in capsys.readouterr().out

    assert main(["columns", str(sql), "mart_orders", "total_rev", "--json"]) == 0
    out_trace = json.loads(capsys.readouterr().out)
    assert any(
        e["source"] == "raw_orders" and e["source_column"] == "amount" for e in out_trace["edges"]
    )

    assert main(["columns", str(sql), "mart_orders", "total_rev"]) == 0
    assert "--[aggregation]--> mart_orders.total_rev" in capsys.readouterr().out

    drop_file = tmp_path / "drop.sql"
    for flags in ([], ["--no-dependents"]):
        assert main(["drop-script", str(sql), "raw_orders", *flags]) == 0
        statements = [s for s in capsys.readouterr().out.splitlines() if s.startswith("DROP ")]
        assert statements == ["DROP TABLE IF EXISTS raw_orders;"]
    assert (
        main(
            [
                "drop-script",
                str(sql),
                "raw_orders",
                "--include-dependents",
                "--cascade",
                "-o",
                str(drop_file),
            ]
        )
        == 0
    )
    drop_lines = [
        ln for ln in drop_file.read_text(encoding="utf-8").splitlines() if ln.startswith("DROP ")
    ]
    assert drop_lines == [
        "DROP VIEW IF EXISTS mart_orders CASCADE;",
        "DROP VIEW IF EXISTS stg_orders CASCADE;",
        "DROP TABLE IF EXISTS raw_orders CASCADE;",
    ]


def test_cli_error_exit_codes(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.sql"
    assert main(["inspect", str(missing)]) == 1
    assert main(["lineage", str(missing), "foo"]) == 1
    assert main(["columns", str(missing), "foo"]) == 1


def test_build_structure_only_keeps_links_and_omits_source(tmp_path: Path) -> None:
    source = tmp_path / "private_path.sql"
    source.write_text(
        "CREATE TABLE orders(id INT); "
        "CREATE VIEW result AS SELECT id FROM orders WHERE id != 92847291;",
        encoding="utf-8",
    )
    for fmt in ("html", "json"):
        output = tmp_path / f"result.{fmt}"
        assert (
            main(["build", str(source), "--structure-only", "--format", fmt, "-o", str(output)])
            == 0
        )
        text = output.read_text(encoding="utf-8")
        assert source.name not in text and "92847291" not in text
        assert "DataFlow (structure only)" in text
        if fmt == "json":
            payload = json.loads(text)
            assert len(payload["edges"]) == 1
            assert payload["edges"][0]["column_lineage"][0]["target_column"] == "id"
            assert all(n["definition"] is None for n in payload["nodes"])


def test_preserves_source_and_refuses_ambiguous_drop_names(tmp_path: Path, capsys) -> None:
    source = tmp_path / "models.sql"
    sql = "CREATE TABLE a.total (id INT); CREATE TABLE b.total (id INT);"
    source.write_text(sql, encoding="utf-8")
    assert main(["build", str(source), "-o", str(source)]) == 1
    assert main(["drop-script", str(source), "a.total", "-o", str(source)]) == 1
    assert source.read_text(encoding="utf-8") == sql
    assert main(["drop-script", str(source), "total"]) == 1
    assert "Ambiguous target" in capsys.readouterr().err
    assert main(["drop-script", str(source), "a.total", "-o", "-"]) == 0
    preview = capsys.readouterr().out
    assert "DROP TABLE IF EXISTS a.total;" in preview and "b.total" not in preview
