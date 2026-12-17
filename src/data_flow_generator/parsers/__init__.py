from __future__ import annotations

import json
from collections.abc import Iterator
from itertools import count
from pathlib import Path

from ..dialect import detect_dialect, is_dbt_document
from ..models import DataFlowGraph, Dialect, InvalidSQLError
from ..source_text import read_source
from .dbt import parse_dbt_manifest, parse_dbt_project, parse_dbt_sql
from .denodo import parse_denodo
from .snapshots import parse_snapshot
from .sql import parse_sql_ast

SUPPORTED_DIR_EXTENSIONS = frozenset(
    {".sql", ".vql", ".ddl", ".psql", ".pgdump", ".tsql", ".ora", ".bq", ".hql", ".ch"}
)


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
    return _parse_document(sql, dialect, source_name, count(1))


def _parse_document(
    sql: str, dialect: Dialect | str | None, source_name: str, query_numbers: Iterator[int]
) -> DataFlowGraph:
    sql = sql.removeprefix("\ufeff")
    if not sql or not sql.strip():
        raise InvalidSQLError("Input SQL/VQL/dbt content is empty.")

    resolved_dialect = _coerce_dialect(dialect)
    stripped = sql.lstrip()

    # A dbt model starting with Jinja isn't a JSON document.
    json_file = source_name.lower().endswith(".json")
    if json_file or stripped.startswith("{"):
        try:
            data = json.loads(sql)
        except json.JSONDecodeError as exc:
            if json_file or stripped[1:].lstrip().startswith('"'):
                raise InvalidSQLError(
                    f"Invalid JSON at line {exc.lineno}, column {exc.colno}."
                ) from exc
        else:
            if isinstance(data, dict):
                if "version" in data and "nodes" in data and "edges" in data:
                    return parse_snapshot(data)
                if is_dbt_document(data):
                    return parse_dbt_manifest(data, source=source_name)
            raise InvalidSQLError("Choose a dbt manifest or DataFlow graph JSON file.")

    if resolved_dialect == Dialect.AUTO:
        resolved_dialect = detect_dialect(source_name or None, sql)

    if resolved_dialect == Dialect.DENODO:
        return parse_denodo(sql, source=source_name, query_numbers=query_numbers)
    if resolved_dialect == Dialect.DBT:
        return parse_dbt_sql(sql, source=source_name)
    return parse_sql_ast(
        sql, dialect=resolved_dialect, source=source_name, query_numbers=query_numbers
    )


def parse_file(
    path: str | Path,
    dialect: Dialect | str | None = None,
) -> DataFlowGraph:
    """Parse a SQL, VQL, dbt model, dbt manifest.json, or DataFlow JSON file."""
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"File not found: {file_path}")

    content = read_source(file_path)
    return parse_sql(content, dialect=dialect, source_name=str(file_path))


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
        if not f.is_symlink() and f.is_file() and f.suffix.lower() in SUPPORTED_DIR_EXTENSIONS
    )
    if not files:
        raise InvalidSQLError(f"No SQL/VQL files found in directory: {dir_path}")

    merged: DataFlowGraph | None = None
    skipped: list[str] = []
    query_numbers = count(1)
    for f in files:
        try:
            g = _parse_document(read_source(f), resolved_dialect, str(f), query_numbers)
            merged = g if merged is None else merged.merge(g)
        except (InvalidSQLError, OSError) as exc:
            skipped.append(f"{f.relative_to(dir_path)}: {exc}")

    if merged is None:
        raise InvalidSQLError(f"No valid SQL/VQL statements parsed from {dir_path}. {skipped[0]}")
    merged.warnings.extend(skipped)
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
