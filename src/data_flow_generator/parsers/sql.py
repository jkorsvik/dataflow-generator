from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Iterator
from itertools import count

from sqlglot import Dialect as SqlglotDialect
from sqlglot import ErrorLevel, TokenType, exp
from sqlglot import parse as sqlglot_parse
from sqlglot.errors import ParseError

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
from .projection import query_result
from .sql_lineage import QueryLineage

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


def _extract_table_parts(table_expr: exp.Table) -> tuple[str, str, str]:
    """Return (database, schema, name) from a sqlglot Table expression."""
    name = table_expr.name or ""
    if isinstance(table_expr.this, exp.Identifier):
        if table_expr.this.args.get("temporary"):
            name = "#" + name
        elif table_expr.this.args.get("global_") or table_expr.this.args.get("global"):
            name = "##" + name
    schema = table_expr.db or ""
    database = table_expr.catalog or ""
    return database, schema, name


def _retry_snowflake_star(sql: str) -> exp.Create | None:
    """Older parsers misread a single EXCLUDE field followed by RENAME as an alias."""
    tokens = SqlglotDialect.get_or_raise("snowflake").tokenize(sql)
    rewritten = sql
    for i in range(len(tokens) - 3, -1, -1):
        if (
            tokens[i].token_type == TokenType.EXCEPT
            and tokens[i].text.upper() == "EXCLUDE"
            and tokens[i + 1].token_type in (TokenType.VAR, TokenType.IDENTIFIER)
            and tokens[i + 2].token_type == TokenType.RENAME
        ):
            start, end = tokens[i + 1].start, tokens[i + 1].end + 1
            rewritten = rewritten[:start] + "(" + rewritten[start:end] + ")" + rewritten[end:]
    if rewritten != sql:
        try:
            parsed = sqlglot_parse(rewritten, read="snowflake", error_level=ErrorLevel.RAISE)
        except ParseError:
            return None
        if len(parsed) == 1 and isinstance(parsed[0], exp.Create):
            return parsed[0]
    return None


def _source_ddl(stmt: exp.Expression, sql: str, stops: list[int]) -> str | None:
    """Locate a DDL or query statement by a token, even across empty statements.

    The dialect tokenizer distinguishes terminating semicolons from quoted ones.
    Fall back to SQLGlot rendering when an AST has no source position.
    """
    if isinstance(stmt, (exp.Select, exp.SetOperation)):
        anchor = stmt.find(exp.Identifier, exp.Literal)
    elif isinstance(stmt, (exp.Create, exp.Alter)):
        target = stmt.this.this if isinstance(stmt.this, exp.Schema) else stmt.this
        anchor = target.this if isinstance(target, exp.Table) else None
    else:
        return None
    position = anchor.meta.get("start") if isinstance(anchor, exp.Expression) else None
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

    def __init__(
        self,
        dialect: Dialect = Dialect.POSTGRES,
        source: str = "",
        *,
        query_numbers: Iterator[int] | None = None,
    ) -> None:
        self.dialect = dialect
        self.query_numbers = query_numbers if query_numbers is not None else count(1)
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
            elif isinstance(stmt, exp.Command) and str(stmt.this).upper() == "CREATE":
                if self.dialect == Dialect.SNOWFLAKE and "EXCLUDE" in raw_cmd.upper():
                    recovered = _retry_snowflake_star(raw_cmd)
                    if recovered is not None:
                        self._process_statement(recovered, raw_cmd, raw_cmd)
                        return
                self.warnings.append(
                    "Skipped unsupported CREATE statement. Check dialect and syntax."
                )
            return

        if isinstance(stmt, (exp.Select, exp.SetOperation)):
            left = stmt
            while isinstance(left, exp.SetOperation):
                left = left.this
            into = left.args.get("into")
            definition = source_ddl or self._safe_sql(stmt)
            if isinstance(into, exp.Into) and isinstance(into.this, exp.Table):
                db, schema, name = _extract_table_parts(into.this)
                db, schema = self._apply_session_context(db, schema)
                target_id = self._register_node(
                    db, schema, name, NodeType.TABLE, definition=definition
                )
            else:
                result = query_result(next(self.query_numbers), definition)
                target_id = result.id
                self.nodes[target_id] = result
            if target_id:
                QueryLineage(self, target_id).copy(stmt)
        elif isinstance(stmt, exp.Create):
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
                QueryLineage(self, target_id).write(stmt, query_expr)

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
                    QueryLineage(self, target_id).write(stmt, query_expr)

        elif isinstance(stmt, (exp.Merge, exp.Update, exp.Delete)) and isinstance(
            stmt.this, exp.Table
        ):
            db, schema, name = _extract_table_parts(stmt.this)
            db, schema = self._apply_session_context(db, schema)
            target_id = self._register_node(db, schema, name, NodeType.TABLE, is_dependency=False)
            if target_id:
                QueryLineage(self, target_id).modify(stmt)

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
                        QueryLineage(self, target_id).copy(f_expr.this)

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
    content: str,
    dialect: Dialect = Dialect.POSTGRES,
    source: str = "",
    *,
    query_numbers: Iterator[int] | None = None,
) -> DataFlowGraph:
    """Parse multi-dialect SQL content into a DataFlowGraph using sqlglot AST."""
    return SqlAstParser(dialect=dialect, source=source, query_numbers=query_numbers).parse(content)
