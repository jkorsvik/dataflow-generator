from __future__ import annotations

import json
from pathlib import Path

import pytest

from data_flow_generator.cli import main
from data_flow_generator.dialect import detect_dialect
from data_flow_generator.models import (
    DataFlowGraph,
    Dialect,
    Edge,
    EdgeKind,
    InvalidSQLError,
    Node,
    NodeType,
)
from data_flow_generator.parsers import parse, parse_directory, parse_file


def test_graph_serialization_and_merge() -> None:
    g1 = DataFlowGraph.from_dict(
        {
            "version": "2.0",
            "source": "a.sql",
            "dialect": "postgres",
            "nodes": [
                {"id": "t1", "label": "t1", "full_name": "t1", "type": "table"},
                {"id": "v1", "label": "v1", "full_name": "v1", "type": "unknown", "tags": ["raw"]},
            ],
            "edges": [{"source": "t1", "target": "v1", "kind": "dependency"}],
        }
    )
    g2 = DataFlowGraph(
        nodes=[
            Node(
                id="v1",
                label="v1",
                full_name="public.v1",
                type=NodeType.VIEW,
                schema="public",
                definition="CREATE VIEW public.v1 AS SELECT * FROM t1;",
                description="Merged view",
                tags=["curated"],
            ),
            Node(id="v2", label="v2", full_name="v2", type=NodeType.VIEW),
        ],
        edges=[Edge(source="v1", target="v2", kind=EdgeKind.DEPENDENCY)],
        dialect=Dialect.POSTGRES,
    )
    merged = g1.merge(g2)
    v1 = merged.node_map()["v1"]
    assert v1.type == NodeType.VIEW
    assert v1.schema == "public"
    assert v1.description == "Merged view"
    assert v1.tags == ["curated", "raw"]
    assert merged.stats.node_count == 3
    assert merged.stats.edge_count == 2

    roundtrip = DataFlowGraph.from_dict(json.loads(merged.to_json()))
    assert roundtrip.stats.node_count == 3


def test_parse_directory_of_sql_files_and_json_file(tmp_path: Path) -> None:
    sql_dir = tmp_path / "sqls"
    sql_dir.mkdir()
    (sql_dir / "01_tables.sql").write_text("CREATE TABLE raw_t (id INT);", encoding="utf-8")
    (sql_dir / "02_views.sql").write_text(
        "CREATE VIEW v_out AS SELECT * FROM raw_t;", encoding="utf-8"
    )
    (sql_dir / "03_notes.sql").write_text("-- just a comment", encoding="utf-8")

    graph = parse_directory(sql_dir, dialect=Dialect.POSTGRES)
    assert graph.stats.node_count == 2
    assert graph.stats.edge_count == 1
    assert any("03_notes.sql" in w for w in graph.warnings)

    # Save and reload DataFlowGraph JSON via parse_file
    saved = tmp_path / "saved.json"
    saved.write_text(graph.to_json(), encoding="utf-8")
    loaded = parse_file(saved)
    assert loaded.stats.node_count == 2

    # Unsupported JSON fails cleanly
    bad_json = tmp_path / "bad.json"
    bad_json.write_text('{"hello": "world"}', encoding="utf-8")
    with pytest.raises(InvalidSQLError):
        parse_file(bad_json)

    # Missing path
    with pytest.raises(FileNotFoundError):
        parse(tmp_path / "missing.sql")


def test_cli_human_readable_outputs(tmp_path: Path, capsys) -> None:
    sql = tmp_path / "demo.sql"
    sql.write_text(
        "CREATE TABLE a (id INT);\nCREATE VIEW b AS SELECT * FROM a;\n",
        encoding="utf-8",
    )
    assert main(["inspect", str(sql)]) == 0
    assert "Dialect:  postgres" in capsys.readouterr().out

    assert main(["lineage", str(sql), "a", "--downstream"]) == 0
    assert "Downstream (1): b" in capsys.readouterr().out

    assert main(["build", str(sql), "--main-db", "public", "-o", "-"]) == 0
    assert "<!doctype html>" in capsys.readouterr().out.lower()


def test_additional_dialect_headers(tmp_path: Path) -> None:
    assert detect_dialect(content="-- MySQL dump\nSELECT 1;") == Dialect.MYSQL
    assert detect_dialect(content="-- Microsoft SQL Server\nSELECT 1;") == Dialect.TSQL
    assert detect_dialect(content="/* Oracle SQL dump */\nSELECT 1;") == Dialect.ORACLE
    assert detect_dialect(content="<VQL>\nSELECT 1;") == Dialect.DENODO
    assert (
        detect_dialect(content="CREATE TABLE t (id INT64) PARTITION BY DATE(d);")
        == Dialect.BIGQUERY
    )
    assert (
        detect_dialect(
            content="PRAGMA foreign_keys = ON; CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT);"
        )
        == Dialect.SQLITE
    )
    assert detect_dialect(tmp_path / "a.vql", content="") == Dialect.DENODO
