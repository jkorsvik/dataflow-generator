from __future__ import annotations

import re
from bisect import bisect_left

from sqlglot import Dialect as SqlglotDialect
from sqlglot import ErrorLevel, TokenType, exp
from sqlglot import parse as sqlglot_parse

from ..graph import compute_stats
from ..models import (
    NODE_TYPE_PRIORITY,
    ColumnInfo,
    ColumnMapping,
    DataFlowGraph,
    Dialect,
    Edge,
    EdgeKind,
    InvalidSQLError,
    Node,
    NodeType,
    merge_column_mappings,
    merge_columns,
)

SQLGLOT_DIALECT_MAP: dict[Dialect, str | None] = {
    Dialect.POSTGRES: "postgres",
    Dialect.SNOWFLAKE: "snowflake",
    Dialect.MYSQL: "mysql",
    Dialect.TSQL: "tsql",
    Dialect.ORACLE: "oracle",
    Dialect.SQLITE: "sqlite",
    Dialect.BIGQUERY: "bigquery",
    Dialect.DUCKDB: "duckdb",
    Dialect.REDSHIFT: "redshift",
    Dialect.SPARK: "spark",
    Dialect.CLICKHOUSE: "clickhouse",
    Dialect.TRINO: "trino",
    Dialect.ANSI: None,
}

SQL_KEYWORD_CHECK = re.compile(
    r"\b(?:CREATE|SELECT|INSERT|MERGE|ALTER|WITH|FROM|UPDATE|DELETE|COPY|USE)\b",
    re.IGNORECASE,
)
IGNORED_CREATE_KINDS = frozenset(
    {
        "INDEX",
        "UNIQUE INDEX",
        "SCHEMA",
        "DATABASE",
        "FUNCTION",
        "PROCEDURE",
        "TRIGGER",
        "SEQUENCE",
        "TYPE",
        "DOMAIN",
        "ROLE",
        "USER",
        "EXTENSION",
        "POLICY",
        "RULE",
        "WAREHOUSE",
        "STAGE",
        "FILE FORMAT",
    }
)
ORACLE_FORCE_VIEW_RE = re.compile(
    r"\bCREATE\s+(?:OR\s+REPLACE\s+)?FORCE\s+(?:EDITIONABLE\s+|NONEDITIONABLE\s+)?VIEW\b",
    re.IGNORECASE,
)
SEARCH_PATH_RE = re.compile(
    r"^\s*SET\s+search_path\s*(?:=|TO)\s*(.+?)\s*;?\s*$",
    re.IGNORECASE,
)


def _preprocess_sql(content: str, dialect: Dialect) -> str:
    """Normalize dump noise (pg_dump COPY data, metacommands, T-SQL GO, Oracle /)."""
    lines = content.splitlines()
    out: list[str] = []
    in_copy_block = False

    for line in lines:
        stripped = line.strip()
        if in_copy_block:
            if stripped == r"\." or stripped.startswith(r"\."):
                in_copy_block = False
            continue

        if re.match(r"^COPY\s+.*\s+FROM\s+STDIN\b", stripped, re.IGNORECASE):
            if not stripped.endswith(r"\."):
                in_copy_block = True
            continue

        if stripped.startswith("\\"):
            # psql metacommands like \connect, \set, \restrict
            continue

        if dialect == Dialect.TSQL and re.match(r"^GO\s*$", stripped, re.IGNORECASE):
            out.append(";")
            continue

        if dialect == Dialect.ORACLE and stripped == "/":
            out.append(";")
            continue

        if re.match(
            r"^(?:SET\s+(?:statement_timeout|lock_timeout|client_encoding|standard_conforming_strings|check_function_bodies|xmloption|row_security|default_tablespace|default_table_access_method|ANSI_NULLS|QUOTED_IDENTIFIER|NOCOUNT|DEFINE)\b|SELECT\s+pg_catalog\.setval\s*\()",
            stripped,
            re.IGNORECASE,
        ):
            continue

        out.append(line)

    cleaned = "\n".join(out)
    if dialect == Dialect.ORACLE:
        cleaned = ORACLE_FORCE_VIEW_RE.sub("CREATE OR REPLACE VIEW", cleaned)
    return cleaned


def _split_statements_fallback(sql: str) -> list[str]:
    """Comment- and quote-aware (single, double, --, /* */, $tag$) semicolon splitter."""
    stmts: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    in_line_comment = False
    in_block_comment = False
    dollar_tag: str | None = None
    i = 0
    n = len(sql)

    while i < n:
        ch = sql[i]
        if in_line_comment:
            buf.append(ch)
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue

        if in_block_comment:
            if ch == "*" and i + 1 < n and sql[i + 1] == "/":
                buf.append("*/")
                i += 2
                in_block_comment = False
                continue
            buf.append(ch)
            i += 1
            continue

        if dollar_tag is not None:
            if sql.startswith(dollar_tag, i):
                buf.append(dollar_tag)
                i += len(dollar_tag)
                dollar_tag = None
                continue
            buf.append(ch)
            i += 1
            continue

        if not in_single and not in_double:
            if ch == "-" and i + 1 < n and sql[i + 1] == "-":
                buf.append("--")
                i += 2
                in_line_comment = True
                continue
            if ch == "/" and i + 1 < n and sql[i + 1] == "*":
                buf.append("/*")
                i += 2
                in_block_comment = True
                continue
            if ch == "$":
                m = re.match(r"^\$[a-zA-Z0-9_]*\$", sql[i:])
                if m:
                    dollar_tag = m.group(0)
                    buf.append(dollar_tag)
                    i += len(dollar_tag)
                    continue

        if ch == "'" and not in_double:
            buf.append(ch)
            if in_single and i + 1 < n and sql[i + 1] == "'":
                buf.append("'")
                i += 2
                continue
            in_single = not in_single
            i += 1
            continue

        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue

        if ch == ";" and not in_single and not in_double:
            stmt = "".join(buf).strip()
            if stmt:
                stmts.append(stmt)
            buf.clear()
            i += 1
            continue

        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


# SQLGlot renamed keyword arguments across releases. Reading only the old
# keys still produces a valid tree but silently loses primary sources and CTEs.
_FROM = "from_" if "from_" in exp.Select.arg_types else "from"
_WITH = "with_" if "with_" in exp.Select.arg_types else "with"


def _extract_table_parts(table_expr: exp.Table) -> tuple[str, str, str]:
    """Return (database, schema, name) from a sqlglot Table expression."""
    name = table_expr.name or ""
    schema = table_expr.db or ""
    database = table_expr.catalog or ""
    return database, schema, name


def _source_ddl(stmt: exp.Expression, sql: str, stops: list[int]) -> str | None:
    """Locate a CREATE or ALTER by its target token, even across empty statements.

    The dialect tokenizer distinguishes terminating semicolons from quoted ones.
    Fall back to SQLGlot rendering when an AST has no source position.
    """
    if not isinstance(stmt, (exp.Create, exp.Alter)):
        return None
    target = stmt.this.this if isinstance(stmt.this, exp.Schema) else stmt.this
    if not isinstance(target, exp.Table) or not isinstance(target.this, exp.Identifier):
        return None
    position = target.this.meta.get("start")
    if not isinstance(position, int) or not 0 <= position < len(sql):
        return None
    index = bisect_left(stops, position)
    start = stops[index - 1] + 1 if index else 0
    end = stops[index] if index < len(stops) else len(sql)
    return sql[start:end].strip() or None


# Rendering a type back through a dialect can change it. For example, DuckDB
# renders VARCHAR(50) as TEXT and SQLite can render DECIMAL(14,2) as REAL.
# Keep simple declarations at the parsed column's exact source position.
# Require a complete type so array suffixes and time zones stay with SQLGlot.
_SCALAR_TYPE = re.compile(
    r"\s*(BIGINT|SMALLINT|INTEGER|INT|REAL|FLOAT|BOOLEAN|DATE|TIMESTAMP|"
    r"DECIMAL|NUMERIC|NUMBER|VARCHAR|VARCHAR2|CHAR|TEXT|STRING)"
    r"(?:\s*\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\))?"
    r"(?=\s*(?:[,)]|(?:CONSTRAINT|PRIMARY|REFERENCES|NOT|NULL|DEFAULT|"
    r"UNIQUE|CHECK|GENERATED|COMMENT|COLLATE)\b))",
    re.IGNORECASE | re.ASCII,
)


def _declared_scalar(column: exp.ColumnDef, sql: str) -> str | None:
    if not isinstance(column.this, exp.Identifier):
        return None
    end = column.this.meta.get("end")
    if not isinstance(end, int) or not 0 <= end < len(sql):
        return None
    match = _SCALAR_TYPE.match(sql, end + 1)
    if not match:
        return None
    name, size, scale = match.groups()
    args = ",".join(n for n in (size, scale) if n)
    return name.upper() + (f"({args})" if args else "")


class SqlAstParser:
    """Stateless AST-based SQL lineage parser backed by sqlglot with column-level lineage."""

    def __init__(self, dialect: Dialect = Dialect.POSTGRES, source: str = "") -> None:
        self.dialect = dialect
        self.source = source
        self.sqlglot_dialect = SQLGLOT_DIALECT_MAP.get(dialect)
        self.nodes: dict[str, Node] = {}
        self.edges: dict[tuple[str, str, EdgeKind], list[ColumnMapping]] = {}
        self.id_lookup: dict[str, str] = {}
        self.base_index: dict[str, list[str]] = {}
        self.warnings: list[str] = []
        self.current_database: str = ""
        self.current_schema: str = ""

    def _apply_session_context(self, db: str, schema: str) -> tuple[str, str]:
        if db or schema:
            return db or self.current_database, schema
        return self.current_database, self.current_schema

    def _register_node(
        self,
        database: str,
        schema: str,
        name: str,
        node_type: NodeType,
        *,
        is_dependency: bool = False,
        definition: str | None = None,
        description: str = "",
        columns: list[ColumnInfo] | None = None,
    ) -> str:
        if not name:
            return ""
        parts = [p for p in (database, schema, name) if p]
        full_name = ".".join(parts)
        norm_key = full_name.lower()

        if norm_key in self.id_lookup:
            node_id = self.id_lookup[norm_key]
            existing = self.nodes[node_id]
            if existing.type != NodeType.CTE:
                existing_prio = NODE_TYPE_PRIORITY.get(existing.type, 0)
                incoming_prio = NODE_TYPE_PRIORITY.get(node_type, 0)
                if (
                    not is_dependency
                    and incoming_prio >= existing_prio
                    or (
                        existing.type in {NodeType.UNKNOWN, NodeType.EXTERNAL}
                        and incoming_prio > existing_prio
                    )
                ):
                    existing.type = node_type
            if not existing.database and database:
                existing.database = database
            if not existing.schema and schema:
                existing.schema = schema
            if definition and not is_dependency:
                if not existing.definition:
                    existing.definition = definition
                elif definition not in existing.definition:
                    existing.definition = (
                        f"{existing.definition}\n\n-- Additional DDL --\n{definition}"
                    )
            if description and not existing.description:
                existing.description = description
            if columns:
                existing.columns = merge_columns(existing.columns, columns)
            return node_id

        node_id = full_name
        self.id_lookup[norm_key] = node_id
        if node_type != NodeType.CTE:
            self.base_index.setdefault(name.lower(), [])
            if node_id not in self.base_index[name.lower()]:
                self.base_index[name.lower()].append(node_id)

        self.nodes[node_id] = Node(
            id=node_id,
            label=name,
            full_name=full_name,
            type=node_type,
            database=database,
            schema=schema,
            definition=definition if (definition and not is_dependency) else None,
            description=description,
            columns=list(columns or []),
        )
        return node_id

    def _resolve_table(
        self,
        table_expr: exp.Table,
        *,
        default_database: str = "",
        default_schema: str = "",
        node_type: NodeType = NodeType.TABLE,
    ) -> str:
        db, schema, name = _extract_table_parts(table_expr)
        if not name:
            return ""
        if name.startswith("@"):
            return self._register_node("", "", name, NodeType.EXTERNAL, is_dependency=True)
        if db or schema:
            eff_db = db or default_database or self.current_database
            return self._register_node(eff_db, schema, name, node_type, is_dependency=True)

        low = name.lower()
        if default_database and default_schema:
            qualified_key = f"{default_database}.{default_schema}.{name}".lower()
            if qualified_key in self.id_lookup:
                return self.id_lookup[qualified_key]
        if default_schema:
            schema_key = f"{default_schema}.{name}".lower()
            if schema_key in self.id_lookup:
                return self.id_lookup[schema_key]
        if self.current_schema:
            sess_key = (
                f"{self.current_database}.{self.current_schema}.{name}".lower()
                if self.current_database
                else f"{self.current_schema}.{name}".lower()
            )
            if sess_key in self.id_lookup:
                return self.id_lookup[sess_key]
        if low in self.id_lookup:
            return self.id_lookup[low]
        candidates = self.base_index.get(low, [])
        if len(candidates) == 1:
            return candidates[0]
        if candidates and default_schema:
            for cand in candidates:
                if f".{default_schema.lower()}." in f".{cand.lower()}":
                    return cand
        return self._register_node(
            default_database or self.current_database,
            default_schema or self.current_schema,
            name,
            node_type,
            is_dependency=True,
        )

    def _add_edge(
        self,
        source_id: str,
        target_id: str,
        kind: EdgeKind,
        mappings: list[ColumnMapping] | None = None,
    ) -> None:
        if not source_id or not target_id or source_id == target_id:
            return
        key = (source_id, target_id, kind)
        existing = self.edges.get(key)
        if existing is None:
            self.edges[key] = merge_column_mappings([], mappings or [])
        elif mappings:
            self.edges[key] = merge_column_mappings(existing, mappings)

    def _safe_sql(self, expr: exp.Expression) -> str:
        try:
            return expr.sql(dialect=self.sqlglot_dialect, pretty=True)
        except Exception:
            return expr.sql(pretty=True)

    def _extract_table_columns_and_fks(
        self,
        stmt: exp.Expression,
        target_id: str,
        target_db: str,
        target_schema: str,
        sql: str,
    ) -> None:
        cols: list[ColumnInfo] = []
        pk_cols: set[str] = set()
        fk_cols: set[str] = set()

        schema_expr = stmt.this if isinstance(stmt, exp.Create) else None
        if isinstance(schema_expr, exp.Schema):
            for item in schema_expr.expressions:
                if isinstance(item, exp.ColumnDef):
                    col_name = item.name or ""
                    if not col_name:
                        continue
                    kind_expr = item.args.get("kind")
                    data_type = (
                        _declared_scalar(item, sql)
                        or kind_expr.sql(dialect=self.sqlglot_dialect, comments=False)
                        if isinstance(kind_expr, exp.Expression)
                        else ""
                    )
                    is_pk = False
                    is_fk = False
                    for cc in item.constraints or []:
                        if isinstance(cc.kind, exp.PrimaryKeyColumnConstraint):
                            is_pk = True
                            pk_cols.add(col_name.lower())
                        elif isinstance(cc.kind, exp.Reference):
                            is_fk = True
                            fk_cols.add(col_name.lower())
                            self._wire_reference(
                                cc.kind,
                                [col_name],
                                target_id,
                                target_db,
                                target_schema,
                            )
                    cols.append(
                        ColumnInfo(
                            name=col_name,
                            data_type=data_type,
                            is_pk=is_pk,
                            is_fk=is_fk,
                        )
                    )
                elif isinstance(item, exp.PrimaryKey):
                    for pk_ident in item.expressions:
                        pk_name = pk_ident.name
                        if pk_name:
                            pk_cols.add(pk_name.lower())
                elif isinstance(item, exp.ForeignKey):
                    local_cols = [e.name for e in item.expressions if e.name]
                    for lc in local_cols:
                        fk_cols.add(lc.lower())
                    ref = item.args.get("reference")
                    if isinstance(ref, exp.Reference):
                        self._wire_reference(
                            ref,
                            local_cols,
                            target_id,
                            target_db,
                            target_schema,
                        )

        # Also catch any ALTER TABLE ADD CONSTRAINT FOREIGN KEY or nested References not yet wired
        for ref in stmt.find_all(exp.Reference):
            parent = ref.parent
            if isinstance(parent, (exp.ColumnConstraint, exp.ForeignKey)):
                continue
            self._wire_reference(ref, [], target_id, target_db, target_schema)

        if isinstance(stmt, exp.Alter):
            for fk in stmt.find_all(exp.ForeignKey):
                local_cols = [e.name for e in fk.expressions if e.name]
                for lc in local_cols:
                    fk_cols.add(lc.lower())
                ref = fk.args.get("reference")
                if isinstance(ref, exp.Reference):
                    self._wire_reference(ref, local_cols, target_id, target_db, target_schema)

        # Re-apply pk/fk flags to existing and newly discovered columns
        target_node = self.nodes.get(target_id)
        if target_node:
            combined = merge_columns(target_node.columns, cols)
            target_node.columns = [
                ColumnInfo(
                    name=c.name,
                    data_type=c.data_type,
                    is_pk=c.is_pk or c.name.lower() in pk_cols,
                    is_fk=c.is_fk or c.name.lower() in fk_cols,
                    description=c.description,
                )
                for c in combined
            ]

    def _wire_reference(
        self,
        ref: exp.Reference,
        local_cols: list[str],
        target_id: str,
        target_db: str,
        target_schema: str,
    ) -> None:
        ref_this = ref.this
        ref_cols: list[str] = []
        if isinstance(ref_this, exp.Schema):
            ref_table = ref_this.this
            ref_cols = [e.name for e in ref_this.expressions if e.name]
        else:
            ref_table = ref_this
        if not isinstance(ref_table, exp.Table):
            return
        ref_id = self._resolve_table(
            ref_table,
            default_database=target_db,
            default_schema=target_schema,
        )
        mappings: list[ColumnMapping] = []
        if local_cols:
            for idx, lc in enumerate(local_cols):
                rc = ref_cols[idx] if idx < len(ref_cols) else (ref_cols[0] if ref_cols else lc)
                mappings.append(
                    ColumnMapping(source_column=rc, target_column=lc, transform="join_key")
                )
        self._add_edge(ref_id, target_id, EdgeKind.FOREIGN_KEY, mappings)

    def _infer_column_sources(
        self,
        expr: exp.Expression,
        alias_map: dict[str, str],
        subquery_outputs: dict[str, tuple[list[ColumnInfo], dict[str, list[tuple[str, str, str]]]]],
        direct_sources: list[str],
    ) -> list[tuple[str, str, str]]:
        """Return list of (src_node_id, src_col_name, transform) referenced in a projection."""
        # Simple direct column reference
        unwrapped = expr.this if isinstance(expr, exp.Alias) else expr
        if isinstance(unwrapped, exp.Column):
            col_name = unwrapped.name
            if not col_name:
                return []
            tbl = (unwrapped.table or "").lower()
            resolved = self._resolve_col_origin(
                tbl, col_name, "direct", alias_map, subquery_outputs, direct_sources
            )
            return resolved

        has_agg = isinstance(unwrapped, exp.AggFunc) or any(
            isinstance(n, exp.AggFunc) for n in unwrapped.walk()
        )
        transform = "aggregation" if has_agg else "expression"
        hits: list[tuple[str, str, str]] = []
        seen: set[tuple[str, str]] = set()
        for col_node in unwrapped.find_all(exp.Column):
            cname = col_node.name
            if not cname:
                continue
            tbl = (col_node.table or "").lower()
            for src_id, src_col, _ in self._resolve_col_origin(
                tbl, cname, transform, alias_map, subquery_outputs, direct_sources
            ):
                if (src_id, src_col.lower()) not in seen:
                    seen.add((src_id, src_col.lower()))
                    hits.append((src_id, src_col, transform))
        if not hits and has_agg and len(direct_sources) == 1:
            # Handle COUNT(*) -> mark wildcard fallback cleanly if helpful
            return []
        return hits

    def _resolve_col_origin(
        self,
        alias_key: str,
        col_name: str,
        transform: str,
        alias_map: dict[str, str],
        subquery_outputs: dict[str, tuple[list[ColumnInfo], dict[str, list[tuple[str, str, str]]]]],
        direct_sources: list[str],
    ) -> list[tuple[str, str, str]]:
        if alias_key:
            if alias_key in subquery_outputs:
                _sub_cols, sub_origins = subquery_outputs[alias_key]
                if col_name.lower() in sub_origins:
                    return [
                        (sid, scol, transform if transform != "direct" else stx)
                        for sid, scol, stx in sub_origins[col_name.lower()]
                    ]
            if alias_key in alias_map:
                return [(alias_map[alias_key], col_name, transform)]
            return []

        # Unqualified column lookup across sources in FROM/JOIN
        col_low = col_name.lower()
        # 1) Check derived subquery outputs
        sub_matches: list[tuple[str, str, str]] = []
        for _sub_alias, (_sub_cols, sub_origins) in subquery_outputs.items():
            if col_low in sub_origins:
                for sid, scol, stx in sub_origins[col_low]:
                    sub_matches.append((sid, scol, transform if transform != "direct" else stx))
        if sub_matches:
            return sub_matches

        # 2) Check known columns on direct table/CTE sources
        matching_nodes: list[str] = []
        for src_id in direct_sources:
            nd = self.nodes.get(src_id)
            if nd and any(c.name.lower() == col_low for c in nd.columns):
                matching_nodes.append(src_id)
        if len(matching_nodes) == 1:
            return [(matching_nodes[0], col_name, transform)]

        # 3) If unambiguous single direct source in scope
        if len(direct_sources) == 1:
            return [(direct_sources[0], col_name, transform)]
        return []

    def _process_query_expression(
        self,
        query_expr: exp.Expression,
        target_id: str,
        target_db: str,
        target_schema: str,
        outer_ctes: dict[str, str],
        *,
        emit_edges: bool = True,
    ) -> tuple[list[ColumnInfo], dict[str, list[tuple[str, str, str]]]]:
        with_expr = query_expr if isinstance(query_expr, exp.With) else query_expr.args.get(_WITH)
        local_ctes = dict(outer_ctes)
        target_node = self.nodes.get(target_id)
        target_full = target_node.full_name if target_node else target_id

        if isinstance(with_expr, exp.With):
            for cte_expr in with_expr.expressions:
                if not isinstance(cte_expr, exp.CTE):
                    continue
                cte_name = cte_expr.alias_or_name
                if not cte_name:
                    continue
                cte_id = f"{target_id}::cte::{cte_name}"
                self.nodes[cte_id] = Node(
                    id=cte_id,
                    label=cte_name,
                    full_name=f"{target_full}.{cte_name}",
                    type=NodeType.CTE,
                    definition=self._safe_sql(cte_expr),
                    metadata={"parent_id": target_id},
                )
                if cte_expr.this is not None:
                    cte_cols, _cte_origins = self._process_query_expression(
                        cte_expr.this,
                        cte_id,
                        target_db,
                        target_schema,
                        local_ctes,
                        emit_edges=True,
                    )
                    if cte_cols:
                        self.nodes[cte_id].columns = merge_columns(
                            self.nodes[cte_id].columns, cte_cols
                        )
                local_ctes[cte_name.lower()] = cte_id

        body_root = query_expr.this if isinstance(query_expr, exp.With) else query_expr
        if body_root is None:
            return [], {}

        # Handle set operations (UNION / INTERSECT / EXCEPT)
        if isinstance(body_root, exp.SetOperation):
            left_cols, left_orig = (
                self._process_query_expression(
                    body_root.this,
                    target_id,
                    target_db,
                    target_schema,
                    local_ctes,
                    emit_edges=emit_edges,
                )
                if isinstance(body_root.this, exp.Expression)
                else ([], {})
            )
            if isinstance(body_root.expression, exp.Expression):
                self._process_query_expression(
                    body_root.expression,
                    target_id,
                    target_db,
                    target_schema,
                    local_ctes,
                    emit_edges=emit_edges,
                )
            return left_cols, left_orig

        if isinstance(body_root, exp.Subquery) and body_root.this is not None:
            return self._process_query_expression(
                body_root.this,
                target_id,
                target_db,
                target_schema,
                local_ctes,
                emit_edges=emit_edges,
            )

        if not isinstance(body_root, exp.Select):
            # Generic walk fallback for non-SELECT expressions (e.g. MERGE source table)
            self._walk_tables_fallback(
                body_root, with_expr, target_id, target_db, target_schema, local_ctes
            )
            return [], {}

        alias_map: dict[str, str] = {}
        subquery_outputs: dict[
            str, tuple[list[ColumnInfo], dict[str, list[tuple[str, str, str]]]]
        ] = {}
        direct_sources: list[str] = []

        def _register_from_item(item: exp.Expression, idx: int) -> None:
            if isinstance(item, exp.Join):
                if isinstance(item.this, exp.Expression):
                    _register_from_item(item.this, idx)
                return
            if isinstance(item, exp.Table):
                db, schema, name = _extract_table_parts(item)
                if not name:
                    return
                if not db and not schema and name.lower() in local_ctes:
                    src_id = local_ctes[name.lower()]
                else:
                    src_id = self._resolve_table(
                        item, default_database=target_db, default_schema=target_schema
                    )
                if src_id:
                    if src_id not in direct_sources:
                        direct_sources.append(src_id)
                    if emit_edges:
                        self._add_edge(src_id, target_id, EdgeKind.DEPENDENCY)
                    alias_name = (item.alias_or_name or name).lower()
                    alias_map[alias_name] = src_id
                    alias_map.setdefault(name.lower(), src_id)
                return
            if isinstance(item, exp.Subquery) and item.this is not None:
                sub_cols, sub_origins = self._process_query_expression(
                    item.this,
                    target_id,
                    target_db,
                    target_schema,
                    local_ctes,
                    emit_edges=emit_edges,
                )
                sub_alias = (item.alias_or_name or f"_sub_{idx}").lower()
                subquery_outputs[sub_alias] = (sub_cols, sub_origins)

        from_clause = body_root.args.get(_FROM)
        if isinstance(from_clause, exp.From) and isinstance(from_clause.this, exp.Expression):
            _register_from_item(from_clause.this, 0)
        for j_idx, join_expr in enumerate(body_root.args.get("joins") or [], start=1):
            if isinstance(join_expr, exp.Join):
                _register_from_item(join_expr, j_idx)

        # Also catch any nested subqueries inside WHERE / JOIN ON / HAVING / QUALIFY / SELECT projections
        for arg_name in ("joins", "where", "having", "qualify", "group", "order"):
            arg_val = body_root.args.get(arg_name)
            arg_list = arg_val if isinstance(arg_val, list) else ([arg_val] if arg_val else [])
            for node_item in arg_list:
                if not isinstance(node_item, exp.Expression):
                    continue
                for sub_node in node_item.walk(
                    prune=lambda n: isinstance(n, exp.Select) and n is not body_root
                ):
                    if isinstance(sub_node, (exp.Select, exp.With)) and sub_node is not body_root:
                        self._process_query_expression(
                            sub_node,
                            target_id,
                            target_db,
                            target_schema,
                            local_ctes,
                            emit_edges=emit_edges,
                        )

        # Extract projection columns & column lineage
        output_cols: list[ColumnInfo] = []
        col_origins: dict[str, list[tuple[str, str, str]]] = {}
        seen_out: set[str] = set()

        def _record_mapping(
            out_col: str,
            src_id: str,
            src_col: str,
            tx: str,
            data_type: str = "",
        ) -> None:
            low = out_col.lower()
            if low not in seen_out:
                seen_out.add(low)
                output_cols.append(ColumnInfo(name=out_col, data_type=data_type))
            col_origins.setdefault(low, [])
            if (src_id, src_col, tx) not in col_origins[low]:
                col_origins[low].append((src_id, src_col, tx))
            if emit_edges and src_id:
                self._add_edge(
                    src_id,
                    target_id,
                    EdgeKind.DEPENDENCY,
                    [ColumnMapping(source_column=src_col, target_column=out_col, transform=tx)],
                )

        for proj in body_root.expressions:
            # Handle scalar subqueries inside SELECT list
            for sub in proj.find_all(exp.Select):
                self._process_query_expression(
                    sub,
                    target_id,
                    target_db,
                    target_schema,
                    local_ctes,
                    emit_edges=emit_edges,
                )

            if isinstance(proj, exp.Star):
                star_sources = direct_sources
                for sub_alias, (sub_cols, sub_origins) in subquery_outputs.items():
                    _ = sub_alias
                    for sc in sub_cols:
                        for sid, scol, stx in sub_origins.get(sc.name.lower(), []):
                            _record_mapping(sc.name, sid, scol, stx, sc.data_type)
                for src_id in star_sources:
                    nd = self.nodes.get(src_id)
                    if nd:
                        for sc in nd.columns:
                            _record_mapping(sc.name, src_id, sc.name, "direct", sc.data_type)
                continue

            if isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star):
                tbl_alias = (proj.table or "").lower()
                if tbl_alias in subquery_outputs:
                    sub_cols, sub_origins = subquery_outputs[tbl_alias]
                    for sc in sub_cols:
                        for sid, scol, stx in sub_origins.get(sc.name.lower(), []):
                            _record_mapping(sc.name, sid, scol, stx, sc.data_type)
                elif tbl_alias in alias_map:
                    src_id = alias_map[tbl_alias]
                    nd = self.nodes.get(src_id)
                    if nd:
                        for sc in nd.columns:
                            _record_mapping(sc.name, src_id, sc.name, "direct", sc.data_type)
                continue

            out_name = proj.alias_or_name or ""
            inferred = self._infer_column_sources(proj, alias_map, subquery_outputs, direct_sources)
            if not out_name and len(inferred) == 1:
                out_name = inferred[0][1]
            if not out_name:
                continue

            if out_name.lower() not in seen_out:
                seen_out.add(out_name.lower())
                output_cols.append(ColumnInfo(name=out_name))
            for src_id, src_col, tx in inferred:
                col_origins.setdefault(out_name.lower(), [])
                if (src_id, src_col, tx) not in col_origins[out_name.lower()]:
                    col_origins[out_name.lower()].append((src_id, src_col, tx))
                if emit_edges and src_id:
                    self._add_edge(
                        src_id,
                        target_id,
                        EdgeKind.DEPENDENCY,
                        [
                            ColumnMapping(
                                source_column=src_col, target_column=out_name, transform=tx
                            )
                        ],
                    )

        return output_cols, col_origins

    def _walk_tables_fallback(
        self,
        body_root: exp.Expression,
        with_expr: exp.Expression | None,
        target_id: str,
        target_db: str,
        target_schema: str,
        local_ctes: dict[str, str],
    ) -> None:
        nested_scopes: list[exp.Expression] = []

        def _should_prune(node: object) -> bool:
            if node is with_expr or isinstance(node, exp.With):
                return True
            return (
                isinstance(node, exp.Expression)
                and node is not body_root
                and node.args.get(_WITH) is not None
            )

        for node in body_root.walk(prune=_should_prune):
            if not isinstance(node, exp.Expression):
                continue
            if node is not body_root and (
                (isinstance(node, exp.With) and node is not with_expr)
                or node.args.get(_WITH) is not None
            ):
                nested_scopes.append(node)
                continue
            if isinstance(node, exp.Table):
                db, schema, name = _extract_table_parts(node)
                if not name:
                    continue
                if not db and not schema and name.lower() in local_ctes:
                    self._add_edge(local_ctes[name.lower()], target_id, EdgeKind.DEPENDENCY)
                else:
                    dep_id = self._resolve_table(
                        node, default_database=target_db, default_schema=target_schema
                    )
                    self._add_edge(dep_id, target_id, EdgeKind.DEPENDENCY)

        for nested in nested_scopes:
            self._process_query_expression(nested, target_id, target_db, target_schema, local_ctes)

    def _determine_create_type(self, stmt: exp.Create) -> NodeType | None:
        kind = str(stmt.args.get("kind") or "TABLE").upper()
        if kind in IGNORED_CREATE_KINDS:
            return None
        props = stmt.args.get("properties")
        prop_exprs = props.expressions if isinstance(props, exp.Properties) else []
        is_materialized = any(isinstance(p, exp.MaterializedProperty) for p in prop_exprs)
        is_dynamic = hasattr(exp, "DynamicProperty") and any(
            isinstance(p, exp.DynamicProperty) for p in prop_exprs
        )
        if "MATERIALIZED" in kind or is_materialized or is_dynamic:
            return NodeType.MATERIALIZED_VIEW
        if "VIEW" in kind:
            return NodeType.VIEW
        if "TABLE" in kind:
            return NodeType.TABLE
        return None

    def _process_statement(self, stmt: exp.Expression, source_ddl: str | None, sql: str) -> None:
        # Track USE DATABASE / USE SCHEMA
        if isinstance(stmt, exp.Use) and isinstance(stmt.this, exp.Table):
            kind_str = str(stmt.args.get("kind") or "").upper()
            db, schema, name = _extract_table_parts(stmt.this)
            if kind_str == "SCHEMA":
                if schema:
                    self.current_database = schema
                elif db:
                    self.current_database = db
                self.current_schema = name
            else:
                self.current_database = name
            return

        # Track SET search_path = schema1, schema2 (parsed as exp.Set or exp.Command by sqlglot)
        if isinstance(stmt, (exp.Command, exp.Set)):
            raw_cmd = self._safe_sql(stmt)
            sp = SEARCH_PATH_RE.match(raw_cmd)
            if sp:
                for candidate in sp.group(1).split(","):
                    clean = candidate.strip().strip('"').strip("'")
                    if clean and clean.lower() != "pg_catalog" and not clean.startswith("$"):
                        self.current_schema = clean
                        break
            return

        if isinstance(stmt, exp.Create):
            node_type = self._determine_create_type(stmt)
            if node_type is None:
                return
            target_expr = stmt.this.this if isinstance(stmt.this, exp.Schema) else stmt.this
            if not isinstance(target_expr, exp.Table):
                return
            db, schema, name = _extract_table_parts(target_expr)
            db, schema = self._apply_session_context(db, schema)
            target_id = self._register_node(
                db,
                schema,
                name,
                node_type,
                is_dependency=False,
                definition=source_ddl or self._safe_sql(stmt),
            )
            if not target_id:
                return
            self._extract_table_columns_and_fks(stmt, target_id, db, schema, sql)

            # Handle CLONE and LIKE
            clone_expr = stmt.args.get("clone")
            if isinstance(clone_expr, exp.Clone) and isinstance(clone_expr.this, exp.Table):
                src_id = self._resolve_table(
                    clone_expr.this, default_database=db, default_schema=schema
                )
                self._add_edge(src_id, target_id, EdgeKind.DEPENDENCY)
            props = stmt.args.get("properties")
            if isinstance(props, exp.Properties):
                for p in props.expressions:
                    if isinstance(p, exp.LikeProperty) and isinstance(p.this, exp.Table):
                        src_id = self._resolve_table(
                            p.this, default_database=db, default_schema=schema
                        )
                        self._add_edge(src_id, target_id, EdgeKind.DEPENDENCY)

            query_expr = stmt.args.get("expression")
            if isinstance(query_expr, exp.Expression):
                out_cols, _ = self._process_query_expression(query_expr, target_id, db, schema, {})
                if out_cols:
                    nd = self.nodes.get(target_id)
                    if nd:
                        nd.columns = merge_columns(nd.columns, out_cols)

        elif isinstance(stmt, exp.Alter) and isinstance(stmt.this, exp.Table):
            db, schema, name = _extract_table_parts(stmt.this)
            db, schema = self._apply_session_context(db, schema)
            target_id = self._register_node(
                db,
                schema,
                name,
                NodeType.TABLE,
                is_dependency=False,
                definition=source_ddl or self._safe_sql(stmt),
            )
            if target_id:
                self._extract_table_columns_and_fks(stmt, target_id, db, schema, sql)

        elif isinstance(stmt, exp.Insert):
            target_expr = stmt.this.this if isinstance(stmt.this, exp.Schema) else stmt.this
            if isinstance(target_expr, exp.Table):
                db, schema, name = _extract_table_parts(target_expr)
                db, schema = self._apply_session_context(db, schema)
                target_id = self._register_node(
                    db, schema, name, NodeType.TABLE, is_dependency=False
                )
                query_expr = stmt.args.get("expression")
                if target_id and isinstance(query_expr, exp.Expression):
                    out_cols, _ = self._process_query_expression(
                        query_expr, target_id, db, schema, {}
                    )
                    if out_cols:
                        nd = self.nodes.get(target_id)
                        if nd:
                            nd.columns = merge_columns(nd.columns, out_cols)

        elif isinstance(stmt, exp.Merge) and isinstance(stmt.this, exp.Table):
            db, schema, name = _extract_table_parts(stmt.this)
            db, schema = self._apply_session_context(db, schema)
            target_id = self._register_node(db, schema, name, NodeType.TABLE, is_dependency=False)
            using_expr = stmt.args.get("using")
            if target_id and isinstance(using_expr, exp.Expression):
                self._process_query_expression(using_expr, target_id, db, schema, {})

        elif isinstance(stmt, exp.Update) and isinstance(stmt.this, exp.Table):
            db, schema, name = _extract_table_parts(stmt.this)
            db, schema = self._apply_session_context(db, schema)
            target_id = self._register_node(db, schema, name, NodeType.TABLE, is_dependency=False)
            if target_id:
                for arg_name in (_FROM, "joins", "where"):
                    arg_val = stmt.args.get(arg_name)
                    items = arg_val if isinstance(arg_val, list) else ([arg_val] if arg_val else [])
                    for item in items:
                        if not isinstance(item, exp.Expression):
                            continue
                        for tbl in item.find_all(exp.Table):
                            src_id = self._resolve_table(
                                tbl, default_database=db, default_schema=schema
                            )
                            self._add_edge(src_id, target_id, EdgeKind.DEPENDENCY)
                for expr_item in stmt.expressions or []:
                    for sub in expr_item.find_all(exp.Select):
                        self._process_query_expression(sub, target_id, db, schema, {})

        elif isinstance(stmt, exp.Delete) and isinstance(stmt.this, exp.Table):
            db, schema, name = _extract_table_parts(stmt.this)
            db, schema = self._apply_session_context(db, schema)
            target_id = self._register_node(db, schema, name, NodeType.TABLE, is_dependency=False)
            if target_id:
                using_val = stmt.args.get("using")
                using_items = (
                    using_val if isinstance(using_val, list) else ([using_val] if using_val else [])
                )
                for item in using_items:
                    if isinstance(item, exp.Table):
                        src_id = self._resolve_table(
                            item, default_database=db, default_schema=schema
                        )
                        self._add_edge(src_id, target_id, EdgeKind.DEPENDENCY)
                    elif isinstance(item, exp.Expression):
                        self._process_query_expression(item, target_id, db, schema, {})
                where_expr = stmt.args.get("where")
                if isinstance(where_expr, exp.Expression):
                    for sub in where_expr.find_all(exp.Select):
                        self._process_query_expression(sub, target_id, db, schema, {})

        elif isinstance(stmt, exp.Copy) and isinstance(stmt.this, exp.Table):
            db, schema, name = _extract_table_parts(stmt.this)
            db, schema = self._apply_session_context(db, schema)
            target_id = self._register_node(db, schema, name, NodeType.TABLE, is_dependency=False)
            if target_id:
                for f_expr in stmt.args.get("files") or []:
                    if isinstance(f_expr, exp.Table):
                        src_id = self._resolve_table(
                            f_expr,
                            default_database=db,
                            default_schema=schema,
                            node_type=NodeType.EXTERNAL,
                        )
                        self._add_edge(src_id, target_id, EdgeKind.DEPENDENCY)
                    elif isinstance(f_expr, exp.Subquery) and f_expr.this is not None:
                        self._process_query_expression(f_expr.this, target_id, db, schema, {})

        elif isinstance(stmt, exp.Comment):
            comment_expr = stmt.args.get("expression")
            comment_text = comment_expr.name if isinstance(comment_expr, exp.Literal) else ""
            if not comment_text:
                return
            if isinstance(stmt.this, exp.Table):
                db, schema, name = _extract_table_parts(stmt.this)
                db, schema = self._apply_session_context(db, schema)
                self._register_node(
                    db,
                    schema,
                    name,
                    NodeType.TABLE,
                    is_dependency=True,
                    description=comment_text,
                )
            elif isinstance(stmt.this, exp.Column):
                col_name = stmt.this.name
                tbl_name = stmt.this.table
                sch_name = stmt.this.db
                db_name = stmt.this.catalog
                if tbl_name and col_name:
                    db_eff, sch_eff = self._apply_session_context(db_name or "", sch_name or "")
                    nid = self._register_node(
                        db_eff,
                        sch_eff,
                        tbl_name,
                        NodeType.TABLE,
                        is_dependency=True,
                        columns=[ColumnInfo(name=col_name, description=comment_text)],
                    )
                    if nid in self.nodes:
                        # Update existing column description even if already present
                        updated: list[ColumnInfo] = []
                        found = False
                        for c in self.nodes[nid].columns:
                            if c.name.lower() == col_name.lower():
                                updated.append(
                                    ColumnInfo(
                                        name=c.name,
                                        data_type=c.data_type,
                                        is_pk=c.is_pk,
                                        is_fk=c.is_fk,
                                        description=comment_text,
                                    )
                                )
                                found = True
                            else:
                                updated.append(c)
                        if not found:
                            updated.append(ColumnInfo(name=col_name, description=comment_text))
                        self.nodes[nid].columns = updated

    def parse(self, content: str) -> DataFlowGraph:
        if not content or not content.strip():
            raise InvalidSQLError("SQL content is empty.")
        cleaned = _preprocess_sql(content, self.dialect)
        if not SQL_KEYWORD_CHECK.search(cleaned):
            raise InvalidSQLError("Invalid SQL: no SQL DDL/query keywords found.")

        statements: list[tuple[exp.Expression, str | None, str]] = []
        try:
            dialect = SqlglotDialect.get_or_raise(self.sqlglot_dialect)
            tokens = dialect.tokenize(cleaned)
            stops = [token.start for token in tokens if token.token_type == TokenType.SEMICOLON]
            parsed = dialect.parser(error_level=ErrorLevel.WARN).parse(tokens, cleaned)
            statements = [
                (s, _source_ddl(s, cleaned, stops), cleaned)
                for s in parsed
                if isinstance(s, exp.Expression)
            ]
        except Exception as batch_err:
            self.warnings.append(f"Batch SQL parse fallback triggered: {batch_err}")
            for raw_stmt in _split_statements_fallback(cleaned):
                try:
                    parsed_one = sqlglot_parse(
                        raw_stmt, read=self.sqlglot_dialect, error_level=ErrorLevel.WARN
                    )
                    statements.extend(
                        (s, None, raw_stmt) for s in parsed_one if isinstance(s, exp.Expression)
                    )
                except Exception as stmt_err:
                    self.warnings.append(f"Skipped unparseable statement: {stmt_err}")

        for stmt, source_ddl, sql in statements:
            self._process_statement(stmt, source_ddl, sql)

        graph = DataFlowGraph(
            nodes=sorted(self.nodes.values(), key=lambda n: n.id),
            edges=sorted(
                (
                    Edge(source=s, target=t, kind=k, column_lineage=cl)
                    for (s, t, k), cl in self.edges.items()
                ),
                key=lambda e: (e.source, e.target, str(e.kind)),
            ),
            dialect=self.dialect,
            source=self.source,
            warnings=list(dict.fromkeys(self.warnings)),
        )
        graph.stats = compute_stats(graph)
        return graph


def parse_sql_ast(
    content: str, dialect: Dialect = Dialect.POSTGRES, source: str = ""
) -> DataFlowGraph:
    """Parse multi-dialect SQL content into a DataFlowGraph using sqlglot AST."""
    return SqlAstParser(dialect=dialect, source=source).parse(content)
