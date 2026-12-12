from __future__ import annotations

import json
from pathlib import Path

from ..dialect import detect_dialect, is_dbt_manifest
from ..models import DataFlowGraph, Dialect, InvalidSQLError
from .dbt import parse_dbt_manifest, parse_dbt_project, parse_dbt_sql
from .denodo import parse_denodo
from .sql import parse_sql_ast

SUPPORTED_DIR_EXTENSIONS = frozenset(
    {".sql", ".vql", ".ddl", ".psql", ".pgdump", ".tsql", ".ora", ".bq", ".hql", ".ch"}
)
GRAPH_VERSIONS = frozenset({"2.0", "2.1"})


def _coerce_dialect(dialect: Dialect | str | None) -> Dialect:
    if dialect is None:
        return Dialect.AUTO
    if isinstance(dialect, Dialect):
        return dialect
    try:
        return Dialect(dialect.lower())
    except ValueError as exc:
        raise ValueError(f"Unsupported dialect: {dialect}") from exc


def parse_sql(
    sql: str,
    dialect: Dialect | str | None = None,
    source_name: str = "",
) -> DataFlowGraph:
    """Parse raw SQL, Denodo VQL, dbt SQL, or JSON content into a DataFlowGraph."""
    if not sql or not sql.strip():
        raise InvalidSQLError("Input SQL/VQL/dbt content is empty.")

    resolved_dialect = _coerce_dialect(dialect)
    stripped = sql.lstrip()

    # Check JSON (DataFlowGraph v2.x or dbt manifest.json)
    if stripped.startswith("{"):
        try:
            data = json.loads(sql)
            if isinstance(data, dict):
                if data.get("version") in GRAPH_VERSIONS and "nodes" in data and "edges" in data:
                    return DataFlowGraph.from_dict(data)
                if is_dbt_manifest(sql):
                    return parse_dbt_manifest(data, source=source_name)
        except json.JSONDecodeError:
            pass

    if resolved_dialect == Dialect.AUTO:
        resolved_dialect = detect_dialect(source_name or None, sql)

    if resolved_dialect == Dialect.DENODO:
        return parse_denodo(sql, source=source_name)
    if resolved_dialect == Dialect.DBT:
        return parse_dbt_sql(sql, source=source_name)
    return parse_sql_ast(sql, dialect=resolved_dialect, source=source_name)


def parse_file(
    path: str | Path,
    dialect: Dialect | str | None = None,
) -> DataFlowGraph:
    """Parse a SQL, VQL, dbt model, dbt manifest.json, or DataFlow JSON file."""
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"File not found: {file_path}")

    content = file_path.read_text(encoding="utf-8", errors="replace")
    resolved_dialect = _coerce_dialect(dialect)
    if resolved_dialect == Dialect.AUTO:
        resolved_dialect = detect_dialect(file_path, content)

    if file_path.suffix.lower() == ".json":
        data = json.loads(content)
        if isinstance(data, dict):
            if data.get("version") in GRAPH_VERSIONS and "nodes" in data and "edges" in data:
                return DataFlowGraph.from_dict(data)
            if is_dbt_manifest(content):
                return parse_dbt_manifest(data, source=str(file_path))
        raise InvalidSQLError(
            f"JSON file {file_path} is neither a dbt manifest nor a DataFlowGraph."
        )

    return parse_sql(content, dialect=resolved_dialect, source_name=str(file_path))


def parse_directory(
    path: str | Path,
    dialect: Dialect | str | None = None,
) -> DataFlowGraph:
    """Parse a dbt project or a directory of SQL/VQL files into a merged DataFlowGraph."""
    dir_path = Path(path)
    if not dir_path.is_dir():
        raise NotADirectoryError(f"Directory not found: {dir_path}")

    resolved_dialect = _coerce_dialect(dialect)
    if resolved_dialect == Dialect.DBT or (
        resolved_dialect == Dialect.AUTO
        and (
            (dir_path / "dbt_project.yml").exists()
            or (dir_path / "target" / "manifest.json").exists()
        )
    ):
        return parse_dbt_project(dir_path)

    files = sorted(
        f
        for f in dir_path.rglob("*")
        if f.is_file() and f.suffix.lower() in SUPPORTED_DIR_EXTENSIONS
    )
    if not files:
        raise InvalidSQLError(f"No SQL/VQL files found in directory: {dir_path}")

    merged: DataFlowGraph | None = None
    for f in files:
        try:
            g = parse_file(f, dialect=resolved_dialect)
            merged = g if merged is None else merged.merge(g)
        except InvalidSQLError as exc:
            if merged is None:
                continue
            merged.warnings.append(f"{f.name}: {exc}")

    if merged is None:
        raise InvalidSQLError(f"No valid SQL/VQL statements parsed from {dir_path}")
    merged.source = str(dir_path)
    return merged


def parse(
    source: str | Path,
    dialect: Dialect | str | None = None,
) -> DataFlowGraph:
    """Unified entry point: parses a directory, file path, or raw SQL/VQL/dbt string."""
    if isinstance(source, Path):
        if source.is_dir():
            return parse_directory(source, dialect=dialect)
        return parse_file(source, dialect=dialect)

    if "\n" not in source and len(source) < 1024:
        candidate = Path(source)
        if candidate.is_dir():
            return parse_directory(candidate, dialect=dialect)
        if candidate.is_file():
            return parse_file(candidate, dialect=dialect)

    return parse_sql(source, dialect=dialect)


__all__ = [
    "parse",
    "parse_dbt_manifest",
    "parse_dbt_project",
    "parse_dbt_sql",
    "parse_denodo",
    "parse_directory",
    "parse_file",
    "parse_sql",
    "parse_sql_ast",
]
