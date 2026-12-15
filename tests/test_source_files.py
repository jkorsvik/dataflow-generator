"""Windows exports, project diagnostics and saved graph integrity."""

from __future__ import annotations

import codecs
import json
from pathlib import Path

import pytest

from data_flow_generator import Dialect, InvalidSQLError, detect_dialect, parse, parse_sql
from data_flow_generator.cli import main

SQL = (
    "-- Microsoft SQL Server\r\n"
    "CREATE TABLE orders([beløp] INT);\r\n"
    "CREATE VIEW totals AS SELECT [beløp] FROM orders;"
)


@pytest.mark.parametrize(
    ("bom", "codec"),
    [
        (b"", "utf-8"),
        (codecs.BOM_UTF8, "utf-8"),
        (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"),
    ],
)
def test_exported_sql_and_snapshot(tmp_path: Path, bom: bytes, codec: str) -> None:
    sql = tmp_path / "Årsrapport.sql"
    sql.write_bytes(bom + SQL.encode(codec))
    assert detect_dialect(sql) == Dialect.TSQL
    graph = parse(sql)
    assert graph.dialect == Dialect.TSQL
    assert graph.edges[0].column_lineage[0].source_column == "beløp"
    assert graph.node_map()["orders"].columns[0].name == "beløp"
    snapshot = tmp_path / "Saved.json"
    snapshot.write_bytes(bom + graph.to_json().encode(codec))
    assert parse(snapshot).to_dict() == graph.to_dict()


@pytest.mark.parametrize(
    "bad", [b"invalid \xff", b"\xff\xfeZ", b"\xfe\xff\xd8\x00", b"ab\0cd", SQL.encode("utf-32")]
)
def test_bad_encoding_is_actionable(tmp_path: Path, capsys, bad: bytes) -> None:
    file = tmp_path / "orders.sql"
    file.write_bytes(bad)
    assert main(["inspect", str(file)]) == 1
    message = capsys.readouterr().err
    assert "orders.sql" in message and "UTF-8" in message and "UTF-16" in message
    with pytest.raises(InvalidSQLError, match="orders.sql"):
        parse(tmp_path)


def test_directory_retains_first_and_last_warning(tmp_path: Path) -> None:
    (tmp_path / "00_invalid.sql").write_bytes(b"\xff")
    (tmp_path / "01_orders.sql").write_text(SQL, encoding="utf-16")
    (tmp_path / "02_empty.sql").touch()
    graph = parse(tmp_path)
    assert [node.id for node in graph.nodes] == ["orders", "totals"]
    assert any("00_invalid.sql" in w for w in graph.warnings)
    assert any("02_empty.sql" in w for w in graph.warnings)


def test_project_scope_and_encoding(tmp_path: Path) -> None:
    root = tmp_path / "Å"
    models = root / "warehouse"
    models.mkdir(parents=True)
    (root / "dbt_project.yml").write_text(
        "name: finance\nmodel-paths: [warehouse, ../unrelated]\n", encoding="utf-16"
    )
    (root / "target").mkdir()
    (root / "target" / "manifest.json").write_bytes(b"{")
    (models / "total.SQL").write_text("select 1 as amount", encoding="utf-16")
    (models / "schema.yml").write_text(
        "models:\n  - name: total\n    description: Beløp\n", encoding="utf-8-sig"
    )
    (models / "incomplete.sql").write_bytes(b"\xff\xfe\x01")
    (tmp_path / "unrelated").mkdir()
    (tmp_path / "unrelated" / "hidden.sql").write_text("select 1 as x", encoding="utf-8")
    graph = parse(root)
    assert list(graph.node_map()) == ["model.finance.total"]
    assert graph.nodes[0].description == "Beløp"
    assert graph.nodes[0].definition == "select 1 as amount"
    for expected in ("manifest.json", "incomplete.sql", "outside the selected project"):
        assert any(expected in w for w in graph.warnings)


def test_import_recalculates_snapshot_counts() -> None:
    doc = parse_sql("\ufeff" + SQL).to_dict()
    doc["stats"] = {"node_count": 9999, "cycles": [["orders"]]}
    graph = parse_sql(json.dumps(doc))
    assert graph.stats.node_count == 2 and graph.stats.cycles == []


@pytest.mark.parametrize(
    "problem", ["version", "node", "column", "edge", "duplicate", "metadata", "mapping", "manifest"]
)
def test_broken_graph_is_rejected(tmp_path: Path, capsys, problem: str) -> None:
    doc = parse_sql(SQL).to_dict()
    if problem == "version":
        doc["version"] = "2.9"
    if problem == "node":
        doc["nodes"][0]["id"] = None
    if problem == "column":
        doc["nodes"][0]["columns"] = ["bad"]
    if problem == "edge":
        doc["edges"][0]["target"] = "absent"
    if problem == "duplicate":
        doc["nodes"].append(doc["nodes"][0])
    if problem == "metadata":
        doc["nodes"][0]["metadata"] = ["bad"]
    if problem == "mapping":
        doc["edges"][0]["column_lineage"][0]["target_column"] = ""
    if problem == "manifest":
        doc = {"metadata": {"dbt_schema_version": "v12"}, "nodes": ["bad"]}
    path = tmp_path / "report.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert main(["inspect", str(path)]) == 1
    assert "Error:" in capsys.readouterr().err
