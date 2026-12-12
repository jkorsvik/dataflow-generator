from __future__ import annotations

import json
from pathlib import Path

from data_flow_generator.dialect import detect_dialect
from data_flow_generator.models import Dialect


def test_detect_by_extension(tmp_path: Path) -> None:
    vql = tmp_path / "dump.vql"
    vql.write_text("-- plain header", encoding="utf-8")
    assert detect_dialect(vql) == Dialect.DENODO

    psql = tmp_path / "schema.psql"
    psql.write_text("CREATE TABLE t (id INT);", encoding="utf-8")
    assert detect_dialect(psql) == Dialect.POSTGRES

    tsql = tmp_path / "proc.tsql"
    tsql.write_text("CREATE TABLE t (id INT);", encoding="utf-8")
    assert detect_dialect(tsql) == Dialect.TSQL


def test_detect_denodo_markers_in_sql_extension(tmp_path: Path) -> None:
    file_path = tmp_path / "export.sql"
    file_path.write_text(
        "CREATE OR REPLACE INTERFACE VIEW db1.iv_orders AS SELECT * FROM db2.t1;",
        encoding="utf-8",
    )
    assert detect_dialect(file_path) == Dialect.DENODO


def test_detect_dbt_manifest_and_project(tmp_path: Path) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"metadata": {"dbt_schema_version": "1.0"}, "nodes": {}, "sources": {}}),
        encoding="utf-8",
    )
    assert detect_dialect(manifest) == Dialect.DBT

    proj_dir = tmp_path / "my_dbt"
    proj_dir.mkdir()
    (proj_dir / "dbt_project.yml").write_text("name: demo\n", encoding="utf-8")
    assert detect_dialect(proj_dir) == Dialect.DBT


def test_detect_dbt_jinja_sql() -> None:
    sql = "SELECT * FROM {{ ref('stg_orders') }} JOIN {{ source('raw', 'users') }} ON true"
    assert detect_dialect(content=sql) == Dialect.DBT


def test_detect_sql_dialects_from_keywords() -> None:
    assert (
        detect_dialect(
            content="-- PostgreSQL database dump\nSET search_path = public;\nCREATE TABLE t (id SERIAL);"
        )
        == Dialect.POSTGRES
    )
    assert (
        detect_dialect(content="CREATE TABLE users (id INT AUTO_INCREMENT) ENGINE=InnoDB;")
        == Dialect.MYSQL
    )
    assert (
        detect_dialect(
            content="CREATE TABLE [dbo].[Users] (id INT IDENTITY(1,1));\nGO\nCREATE VIEW [dbo].[v_u] AS SELECT * FROM [dbo].[Users];"
        )
        == Dialect.TSQL
    )
    assert (
        detect_dialect(
            content="CREATE OR REPLACE FORCE VIEW v_emp AS SELECT CAST(name AS VARCHAR2(100)) FROM emp;"
        )
        == Dialect.ORACLE
    )
    assert (
        detect_dialect(
            content="CREATE OR REPLACE DYNAMIC TABLE db.sch.dt_x AS SELECT * FROM db.raw.t;"
        )
        == Dialect.SNOWFLAKE
    )
    assert (
        detect_dialect(
            content="CREATE MACRO add_one(x) AS x + 1; SELECT * FROM READ_PARQUET('f.parquet');"
        )
        == Dialect.DUCKDB
    )
    assert detect_dialect(content="") == Dialect.ANSI
