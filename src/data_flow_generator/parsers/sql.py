from __future__ import annotations

import re
from bisect import bisect_left
from dataclasses import replace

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
from .projection import ProjectionContext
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
_SPECIAL_DDL_TRIGGER_RE = re.compile(
    r"\b(?:CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:TEMP|TEMPORARY|TRANSIENT|SECURE|REFRESH|TABLE)\s+)*"
    r"(?:STAGE|STREAM|TASK|DYNAMIC\s+TABLE|STREAMING\s+TABLE|PROCEDURE|FUNCTION|MACRO|"
    r"FOREIGN\s+TABLE|ICEBERG\s+TABLE|UNLOGGED\s+TABLE|EXTERNAL\s+TABLE|"
    r"SECURE\s+(?:MATERIALIZED\s+)?VIEW)|"
    r"COMMENT\s+ON\s+(?:MATERIALIZED\s+)?VIEW)\b",
    re.IGNORECASE,
)
_PROCEDURAL_CREATE_RE = re.compile(
    r"^CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:TEMP|TEMPORARY|SECURE|TABLE)\s+)*(?:PROCEDURE|FUNCTION|TRIGGER)\b",
    re.IGNORECASE | re.DOTALL,
)
_END_BLOCK_FOLLOWERS = frozenset({"IF", "LOOP", "WHILE", "FOR", "REPEAT", "SWITCH"})


def _strip_leading_sql_comments(sql: str) -> str:
    i = 0
    n = len(sql)
    while i < n:
        while i < n and sql[i].isspace():
            i += 1
        if i + 1 < n and sql[i] == "-" and sql[i + 1] == "-":
            nl = sql.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if i + 1 < n and sql[i] == "/" and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        break
    return sql[i:]


def _is_procedural_create(prefix: str) -> bool:
    return bool(_PROCEDURAL_CREATE_RE.match(_strip_leading_sql_comments(prefix)))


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
    """Comment-, quote-, backtick-, and procedural BEGIN/END-aware semicolon splitter."""
    stmts: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    in_backtick = False
    in_line_comment = False
    in_block_comment = False
    dollar_tag: str | None = None
    paren_depth = 0
    begin_depth = 0
    prev_word = ""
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

        if not in_single and not in_double and not in_backtick:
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

        if ch == "'" and not in_double and not in_backtick:
            buf.append(ch)
            if in_single and i + 1 < n and sql[i + 1] == "'":
                buf.append("'")
                i += 2
                continue
            in_single = not in_single
            i += 1
            continue

        if ch == '"' and not in_single and not in_backtick:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue

        if ch == "`" and not in_single and not in_double:
            in_backtick = not in_backtick
            buf.append(ch)
            i += 1
            continue

        if not in_single and not in_double and not in_backtick:
            if ch.isalpha() or ch == "_":
                w_start = i
                while i < n and (sql[i].isalnum() or sql[i] == "_"):
                    i += 1
                word_raw = sql[w_start:i]
                word = word_raw.upper()
                if paren_depth == 0 and _is_procedural_create("".join(buf)):
                    if word == "BEGIN" or (word == "CASE" and prev_word != "END"):
                        begin_depth += 1
                    elif word == "END" and begin_depth > 0:
                        k = i
                        while k < n and sql[k].isspace():
                            k += 1
                        nw_start = k
                        while k < n and (sql[k].isalnum() or sql[k] == "_"):
                            k += 1
                        if sql[nw_start:k].upper() not in _END_BLOCK_FOLLOWERS:
                            begin_depth -= 1
                buf.append(word_raw)
                prev_word = word
                continue
            if ch == "(":
                paren_depth += 1
            elif ch == ")":
                paren_depth = max(0, paren_depth - 1)
            elif ch == ";" and paren_depth == 0 and begin_depth == 0:
                stmt = "".join(buf).strip()
                if stmt:
                    stmts.append(stmt)
                buf.clear()
                prev_word = ""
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
        context: ProjectionContext | None = None,
    ) -> None:
        self.dialect = dialect
        self.context = context if context is not None else ProjectionContext()
        self._finish = context is None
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
            return self._resolve_stage_ref(name)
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
                replace(
                    c,
                    is_pk=c.is_pk or c.name.lower() in pk_cols,
                    is_fk=c.is_fk or c.name.lower() in fk_cols,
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

    def _set_meta(self, node_id: str, key: str, value: str) -> None:
        trimmed = value.strip()
        if not node_id or not trimmed:
            return
        nd = self.nodes.get(node_id)
        if nd is not None:
            nd.metadata[key] = trimmed

    def _set_meta_if_empty(self, node_id: str, key: str, value: str) -> None:
        trimmed = value.strip()
        if not node_id or not trimmed:
            return
        nd = self.nodes.get(node_id)
        if nd is not None and not str(nd.metadata.get(key) or "").strip():
            nd.metadata[key] = trimmed

    @staticmethod
    def _clean_ident_part(raw: str) -> str:
        s = raw.strip()
        while len(s) >= 2 and (
            (s[0] == '"' and s[-1] == '"')
            or (s[0] == "`" and s[-1] == "`")
            or (s[0] == "[" and s[-1] == "]")
            or (s[0] == "'" and s[-1] == "'")
        ):
            s = s[1:-1].strip()
        return s

    @classmethod
    def _parse_ident_parts(cls, raw: str) -> list[str]:
        trimmed = raw.strip().rstrip(";").strip()
        parts: list[str] = []
        cur: list[str] = []
        quote: str | None = None
        for ch in trimmed:
            if quote is not None:
                cur.append(ch)
                if ch == quote or (quote == "[" and ch == "]"):
                    quote = None
            elif ch in {'"', "`", "'"}:
                quote = ch
                cur.append(ch)
            elif ch == "[":
                quote = "["
                cur.append(ch)
            elif ch == ".":
                cleaned = cls._clean_ident_part("".join(cur))
                if cleaned:
                    parts.append(cleaned)
                cur.clear()
            else:
                cur.append(ch)
        cleaned = cls._clean_ident_part("".join(cur))
        if cleaned:
            parts.append(cleaned)
        return parts

    def _parts_to_db_schema_name(
        self, parts: list[str], *, apply_session: bool = True
    ) -> tuple[str, str, str]:
        if not parts:
            return "", "", ""
        if len(parts) >= 3:
            return parts[-3], parts[-2], parts[-1]
        if len(parts) == 2:
            db = self.current_database if apply_session else ""
            return db, parts[0], parts[1]
        if apply_session:
            return self.current_database, self.current_schema, parts[0]
        return "", "", parts[0]

    def _resolve_stage_ref(self, raw_stage: str) -> str:
        cleaned = raw_stage.strip().rstrip("/")
        has_at = cleaned.startswith("@")
        stripped = cleaned.lstrip("@")
        stripped_parts = self._parse_ident_parts(stripped)
        stripped_full = ".".join(stripped_parts).lower()
        if stripped_full:
            if stripped_full in self.id_lookup:
                sid = self.id_lookup[stripped_full]
                self._set_meta(sid, "materialized", "stage")
                return sid
            if len(stripped_parts) == 1:
                stage_cands = [
                    cid
                    for cid in self.base_index.get(stripped_parts[0].lower(), [])
                    if cid in self.nodes and self.nodes[cid].type == NodeType.STAGE
                ]
                if len(stage_cands) == 1:
                    return stage_cands[0]
        if has_at:
            sid = self._register_node("", "", cleaned, NodeType.STAGE, is_dependency=True)
            self._set_meta(sid, "materialized", "stage")
            return sid
        db, schema, name = self._parts_to_db_schema_name(
            stripped_parts, apply_session=len(stripped_parts) == 1
        )
        sid = self._register_node(db, schema, name, NodeType.STAGE, is_dependency=True)
        self._set_meta(sid, "materialized", "stage")
        return sid

    @staticmethod
    def _find_top_level_kw(sql: str, kw: str) -> int | None:
        kw_upper = kw.upper()
        n = len(sql)
        i = 0
        depth = 0
        in_single = False
        in_double = False
        in_backtick = False
        dollar_tag: str | None = None
        while i < n:
            if dollar_tag is not None:
                if sql.startswith(dollar_tag, i):
                    i += len(dollar_tag)
                    dollar_tag = None
                    continue
                i += 1
                continue
            ch = sql[i]
            if in_single:
                if ch == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    in_single = False
                i += 1
                continue
            if in_double:
                if ch == '"':
                    in_double = False
                i += 1
                continue
            if in_backtick:
                if ch == "`":
                    in_backtick = False
                i += 1
                continue
            if ch == "-" and i + 1 < n and sql[i + 1] == "-":
                nl = sql.find("\n", i + 2)
                i = n if nl == -1 else nl + 1
                continue
            if ch == "/" and i + 1 < n and sql[i + 1] == "*":
                end = sql.find("*/", i + 2)
                i = n if end == -1 else end + 2
                continue
            if ch == "'":
                in_single = True
                i += 1
                continue
            if ch == '"':
                in_double = True
                i += 1
                continue
            if ch == "`":
                in_backtick = True
                i += 1
                continue
            if ch == "$":
                m = re.match(r"^\$[a-zA-Z0-9_]*\$", sql[i:])
                if m:
                    dollar_tag = m.group(0)
                    i += len(dollar_tag)
                    continue
            if ch == "(":
                depth += 1
                i += 1
                continue
            if ch == ")":
                depth = max(0, depth - 1)
                i += 1
                continue
            if ch.isalpha() or ch == "_":
                ws = i
                while i < n and (sql[i].isalnum() or sql[i] == "_"):
                    i += 1
                if depth == 0 and sql[ws:i].upper() == kw_upper:
                    return ws
                continue
            i += 1
        return None

    @staticmethod
    def _extract_body_text(after_as: str) -> str:
        trimmed = after_as.strip().rstrip(";").strip()
        inner = trimmed
        if trimmed.startswith("$"):
            end_tag = trimmed.find("$", 1)
            if end_tag != -1:
                tag = trimmed[: end_tag + 1]
                close_pos = trimmed.find(tag, len(tag))
                if close_pos != -1:
                    inner = trimmed[len(tag) : close_pos].strip()
        elif trimmed.startswith("'"):
            out: list[str] = []
            i = 1
            while i < len(trimmed):
                if trimmed[i] == "'":
                    if i + 1 < len(trimmed) and trimmed[i + 1] == "'":
                        out.append("'")
                        i += 2
                        continue
                    inner = "".join(out).strip()
                    break
                out.append(trimmed[i])
                i += 1
        m = re.search(r"^\s*BEGIN\b(.*)\bEND\b\s*;?\s*$", inner, re.IGNORECASE | re.DOTALL)
        if m:
            return m.group(1).strip()
        return inner

    @staticmethod
    def _extract_write_target_ident(raw_stmt: str) -> str | None:
        cleaned = _strip_leading_sql_comments(raw_stmt)
        m = re.match(
            r"^(?:MERGE\s+(?:INTO\s+)?|INSERT\s+(?:OVERWRITE\s+)?(?:INTO\s+|TABLE\s+)?|COPY\s+INTO\s+|UPDATE\s+|CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:TEMP|TEMPORARY|TRANSIENT|DYNAMIC|STREAMING|MATERIALIZED|SECURE|EXTERNAL|FOREIGN|ICEBERG|UNLOGGED|VOLATILE)\s+)*(?:TABLE|VIEW)\s+(?:IF\s+NOT\s+EXISTS\s+)?)([^\s(;]+)",
            cleaned,
            re.IGNORECASE | re.DOTALL,
        )
        return m.group(1).strip() if m else None

    def _attach_location_dep(self, sql: str, target_id: str) -> None:
        m = re.search(r"""\bLOCATION\s*=?\s*(@[\w."'`/\-]+|'[^']+')""", sql, re.IGNORECASE)
        if not m:
            return
        raw_loc = m.group(1).strip()
        if raw_loc.startswith("@"):
            sid = self._resolve_stage_ref(raw_loc)
            self._add_edge(sid, target_id, EdgeKind.DEPENDENCY)
        else:
            url = raw_loc.strip("'").strip()
            if url:
                ext_id = self._register_node("", "", url, NodeType.EXTERNAL, is_dependency=True)
                self._add_edge(ext_id, target_id, EdgeKind.DEPENDENCY)

    def _process_normalized_statement(self, normalized: str, raw_stmt: str) -> None:
        try:
            parsed = sqlglot_parse(
                normalized, read=self.sqlglot_dialect, error_level=ErrorLevel.WARN
            )
            for s in parsed:
                if isinstance(s, exp.Expression):
                    self._process_statement(s, raw_stmt, normalized)
        except Exception:
            try:
                parsed = sqlglot_parse(normalized, read=None, error_level=ErrorLevel.WARN)
                for s in parsed:
                    if isinstance(s, exp.Expression):
                        self._process_statement(s, raw_stmt, normalized)
            except Exception:
                pass

    def _try_handle_special_ddl(self, raw_stmt: str) -> bool:
        cleaned = _strip_leading_sql_comments(raw_stmt).strip().rstrip(";").strip()
        if not cleaned:
            return True

        # 1. COMMENT ON VIEW / MATERIALIZED VIEW
        m_cv = re.match(
            r"^COMMENT\s+ON\s+(MATERIALIZED\s+)?VIEW\s+([^\s]+)\s+IS\s+'((?:''|[^'])*)'$",
            cleaned,
            re.IGNORECASE | re.DOTALL,
        )
        if m_cv:
            is_mat = m_cv.group(1) is not None
            parts = self._parse_ident_parts(m_cv.group(2))
            desc = m_cv.group(3).replace("''", "'")
            db, schema, name = self._parts_to_db_schema_name(parts, apply_session=len(parts) == 1)
            nid = self._register_node(
                db,
                schema,
                name,
                NodeType.MATERIALIZED_VIEW if is_mat else NodeType.VIEW,
                is_dependency=True,
                description=desc,
            )
            if nid in self.nodes:
                self.nodes[nid].description = desc
            return True

        # 2. CREATE [OR REPLACE] [TEMP|TEMPORARY] STAGE
        m_stage = re.match(
            r"^CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:TEMP|TEMPORARY)\s+)?STAGE\s+(?:IF\s+NOT\s+EXISTS\s+)?([^\s(;]+)",
            cleaned,
            re.IGNORECASE | re.DOTALL,
        )
        if m_stage:
            parts = self._parse_ident_parts(m_stage.group(1))
            db, schema, name = self._parts_to_db_schema_name(parts)
            stage_id = self._register_node(
                db, schema, name, NodeType.STAGE, is_dependency=False, definition=raw_stmt
            )
            self._set_meta(stage_id, "materialized", "stage")
            m_url = re.search(r"\bURL\s*=\s*'([^']+)'", cleaned, re.IGNORECASE)
            if m_url:
                url = m_url.group(1).strip()
                ext_id = self._register_node("", "", url, NodeType.EXTERNAL, is_dependency=True)
                self._add_edge(ext_id, stage_id, EdgeKind.DEPENDENCY)
            return True

        # 3. CREATE [OR REPLACE] STREAM ... ON (EXTERNAL TABLE|TABLE|VIEW|STAGE) <src>
        m_stream = re.match(
            r"^CREATE\s+(?:OR\s+REPLACE\s+)?STREAM\s+(?:IF\s+NOT\s+EXISTS\s+)?([^\s(;]+)\s+ON\s+(EXTERNAL\s+TABLE|TABLE|VIEW|STAGE)\s+([^\s(;]+)",
            cleaned,
            re.IGNORECASE | re.DOTALL,
        )
        if m_stream:
            parts = self._parse_ident_parts(m_stream.group(1))
            db, schema, name = self._parts_to_db_schema_name(parts)
            stream_id = self._register_node(
                db, schema, name, NodeType.STREAM, is_dependency=False, definition=raw_stmt
            )
            self._set_meta(stream_id, "materialized", "stream")
            on_kind = m_stream.group(2).upper()
            src_raw = m_stream.group(3).strip()
            if on_kind == "STAGE":
                src_id = self._resolve_stage_ref(src_raw)
            else:
                sp = self._parse_ident_parts(src_raw)
                sdb, ssch, sname = self._parts_to_db_schema_name(sp, apply_session=len(sp) == 1)
                stype = NodeType.VIEW if on_kind == "VIEW" else NodeType.TABLE
                src_id = self._register_node(sdb, ssch, sname, stype, is_dependency=True)
            self._add_edge(src_id, stream_id, EdgeKind.DEPENDENCY)
            return True

        # 4. CREATE [OR REPLACE] TASK ... AS <body_sql>
        m_task = re.match(
            r"^CREATE\s+(?:OR\s+REPLACE\s+)?TASK\s+(?:IF\s+NOT\s+EXISTS\s+)?([^\s(;]+)",
            cleaned,
            re.IGNORECASE | re.DOTALL,
        )
        if m_task:
            parts = self._parse_ident_parts(m_task.group(1))
            db, schema, name = self._parts_to_db_schema_name(parts)
            task_id = self._register_node(
                db, schema, name, NodeType.TASK, is_dependency=False, definition=raw_stmt
            )
            self._set_meta(task_id, "materialized", "task")
            as_pos = self._find_top_level_kw(cleaned, "AS")
            header, body = (
                (cleaned[:as_pos], cleaned[as_pos + 2 :].strip())
                if as_pos is not None
                else (cleaned, "")
            )
            m_sched = re.search(r"\bSCHEDULE\s*=\s*'([^']+)'", header, re.IGNORECASE)
            if m_sched:
                self._set_meta(task_id, "schedule", m_sched.group(1))
            m_after = re.search(
                r"\bAFTER\s+([^;]+?)(?=\b(?:WHEN|AS|COMMENT|WAREHOUSE|SCHEDULE|CONFIG|ALLOW_OVERLAPPING_EXECUTION|ERROR_INTEGRATION|SUSPEND_TASK_AFTER_NUM_FAILURES|USER_TASK_TIMEOUT_MS)\b|$)",
                header,
                re.IGNORECASE | re.DOTALL,
            )
            if m_after:
                for raw_parent in m_after.group(1).split(","):
                    pp = self._parse_ident_parts(raw_parent)
                    if pp:
                        pdb, psch, pname = self._parts_to_db_schema_name(
                            pp, apply_session=len(pp) == 1
                        )
                        pid = self._register_node(
                            pdb, psch, pname, NodeType.TASK, is_dependency=True
                        )
                        self._add_edge(pid, task_id, EdgeKind.DEPENDENCY)
            for hd_match in re.finditer(
                r"SYSTEM\$STREAM_HAS_DATA\s*\(\s*'([^']+)'\s*\)", header, re.IGNORECASE
            ):
                sp = self._parse_ident_parts(hd_match.group(1))
                if sp:
                    sdb, ssch, sname = self._parts_to_db_schema_name(sp, apply_session=len(sp) == 1)
                    sid = self._register_node(sdb, ssch, sname, NodeType.STREAM, is_dependency=True)
                    self._add_edge(sid, task_id, EdgeKind.DEPENDENCY)
            if body:
                m_call = re.match(r"^CALL\s+([^\s(;]+)", body, re.IGNORECASE)
                if m_call:
                    pp = self._parse_ident_parts(m_call.group(1))
                    if pp:
                        pdb, psch, pname = self._parts_to_db_schema_name(
                            pp, apply_session=len(pp) == 1
                        )
                        pid = self._register_node(
                            pdb, psch, pname, NodeType.PROCEDURE, is_dependency=True
                        )
                        self._add_edge(task_id, pid, EdgeKind.DEPENDENCY)
                else:
                    for sub in _split_statements_fallback(body):
                        tgt_raw = self._extract_write_target_ident(sub)
                        if tgt_raw:
                            tp = self._parse_ident_parts(tgt_raw)
                            if tp:
                                tdb, tsch, tname = self._parts_to_db_schema_name(
                                    tp, apply_session=len(tp) == 1
                                )
                                tid = self._register_node(
                                    tdb, tsch, tname, NodeType.TABLE, is_dependency=True
                                )
                                self._add_edge(task_id, tid, EdgeKind.DEPENDENCY)
                        self._process_raw_statement(sub)
            return True

        # 5. CREATE [OR REPLACE] [REFRESH] (DYNAMIC|STREAMING) TABLE <name> ... AS <query>
        m_dyn = re.match(
            r"^CREATE\s+(?:OR\s+REPLACE\s+)?(?:REFRESH\s+)?(DYNAMIC|STREAMING)\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([^\s(;]+)",
            cleaned,
            re.IGNORECASE | re.DOTALL,
        )
        if m_dyn:
            is_streaming = m_dyn.group(1).upper() == "STREAMING"
            mat = "streaming_table" if is_streaming else "dynamic_table"
            parts = self._parse_ident_parts(m_dyn.group(2))
            db, schema, name = self._parts_to_db_schema_name(parts)
            target_id = self._register_node(
                db, schema, name, NodeType.DYNAMIC_TABLE, is_dependency=False, definition=raw_stmt
            )
            self._set_meta(target_id, "materialized", mat)
            as_pos = self._find_top_level_kw(cleaned, "AS")
            if as_pos is not None:
                header = cleaned[:as_pos]
                m_lag = re.search(r"\bTARGET_LAG\s*=\s*(?:'([^']+)'|(\w+))", header, re.IGNORECASE)
                if m_lag:
                    self._set_meta(target_id, "target_lag", m_lag.group(1) or m_lag.group(2) or "")
                query_sql = cleaned[as_pos + 2 :].strip()
                if query_sql:
                    q_expr = None
                    try:
                        parsed = sqlglot_parse(
                            query_sql, read=self.sqlglot_dialect, error_level=ErrorLevel.WARN
                        )
                        q_expr = next((s for s in parsed if s is not None), None)
                    except Exception:
                        try:
                            parsed = sqlglot_parse(
                                query_sql, read=None, error_level=ErrorLevel.WARN
                            )
                            q_expr = next((s for s in parsed if s is not None), None)
                        except Exception:
                            q_expr = None
                    if isinstance(q_expr, exp.Expression) and target_id:
                        QueryLineage(self, target_id).copy(q_expr)
            return True

        # 6. CREATE [OR REPLACE] PROCEDURE <name>(...) ... AS <body_sql>
        m_proc = re.match(
            r"^CREATE\s+(?:OR\s+REPLACE\s+)?PROCEDURE\s+(?:IF\s+NOT\s+EXISTS\s+)?([^\s(;]+)",
            cleaned,
            re.IGNORECASE | re.DOTALL,
        )
        if m_proc:
            parts = self._parse_ident_parts(m_proc.group(1))
            db, schema, name = self._parts_to_db_schema_name(parts)
            proc_id = self._register_node(
                db, schema, name, NodeType.PROCEDURE, is_dependency=False, definition=raw_stmt
            )
            self._set_meta(proc_id, "materialized", "procedure")
            m_lang = re.search(r"\bLANGUAGE\s+([a-zA-Z0-9_]+)", cleaned, re.IGNORECASE)
            lang = m_lang.group(1).lower() if m_lang else ""
            if not lang or lang in {"sql", "plpgsql", "tsql", "plsql"}:
                as_pos = self._find_top_level_kw(cleaned, "AS")
                if as_pos is not None:
                    body = self._extract_body_text(cleaned[as_pos + 2 :])
                    parsed_any = False
                    for sub in _split_statements_fallback(body):
                        trimmed_sub = _strip_leading_sql_comments(sub)
                        if not trimmed_sub:
                            continue
                        tgt_raw = self._extract_write_target_ident(trimmed_sub)
                        if tgt_raw:
                            tp = self._parse_ident_parts(tgt_raw)
                            if tp:
                                tdb, tsch, tname = self._parts_to_db_schema_name(
                                    tp, apply_session=len(tp) == 1
                                )
                                tid = self._register_node(
                                    tdb, tsch, tname, NodeType.TABLE, is_dependency=True
                                )
                                self._add_edge(proc_id, tid, EdgeKind.DEPENDENCY)
                            parsed_any = True
                        self._process_raw_statement(trimmed_sub)
                    if not lang and parsed_any:
                        lang = "sql"
            if lang:
                self._set_meta(proc_id, "language", lang)
            return True

        # 7. CREATE [OR REPLACE] [TEMP|TEMPORARY] [SECURE] [TABLE] FUNCTION | MACRO [TABLE]
        m_fn = re.match(
            r"^CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:TEMP|TEMPORARY|SECURE)\s+)*(?:(TABLE)\s+)?(FUNCTION|MACRO)\s+(?:(TABLE)\s+)?(?:IF\s+NOT\s+EXISTS\s+)?([^\s(;]+)",
            cleaned,
            re.IGNORECASE | re.DOTALL,
        )
        if m_fn:
            is_macro = m_fn.group(2).upper() == "MACRO"
            is_table_fn = (
                m_fn.group(1) is not None
                or m_fn.group(3) is not None
                or bool(re.search(r"\bRETURNS\s+TABLE\b", cleaned, re.IGNORECASE))
            )
            mat = "macro" if is_macro else ("table_function" if is_table_fn else "function")
            parts = self._parse_ident_parts(m_fn.group(4))
            db, schema, name = self._parts_to_db_schema_name(parts)
            fn_id = self._register_node(
                db, schema, name, NodeType.FUNCTION, is_dependency=False, definition=raw_stmt
            )
            self._set_meta(fn_id, "materialized", mat)
            m_lang = re.search(r"\bLANGUAGE\s+([a-zA-Z0-9_]+)", cleaned, re.IGNORECASE)
            lang = m_lang.group(1).lower() if m_lang else ""
            if lang:
                self._set_meta(fn_id, "language", lang)
            if not lang or lang in {"sql", "plpgsql", "duckdb"}:
                kw_pos = self._find_top_level_kw(cleaned, "AS")
                kw_len = 2
                if kw_pos is None:
                    kw_pos = self._find_top_level_kw(cleaned, "RETURN")
                    kw_len = 6
                if kw_pos is not None:
                    b = (
                        self._extract_body_text(cleaned[kw_pos + kw_len :])
                        .strip()
                        .rstrip(";")
                        .strip()
                    )
                    upper_b = b.upper()
                    if (
                        upper_b.startswith("SELECT")
                        or upper_b.startswith("WITH")
                        or upper_b.startswith("(SELECT")
                        or upper_b.startswith("(WITH")
                        or " FROM " in upper_b
                    ):
                        inner_q = b[1:-1] if b.startswith("(") and b.endswith(")") else b
                        q_expr = None
                        try:
                            parsed = sqlglot_parse(
                                inner_q, read=self.sqlglot_dialect, error_level=ErrorLevel.WARN
                            )
                            q_expr = next((s for s in parsed if s is not None), None)
                        except Exception:
                            try:
                                parsed = sqlglot_parse(
                                    inner_q, read=None, error_level=ErrorLevel.WARN
                                )
                                q_expr = next((s for s in parsed if s is not None), None)
                            except Exception:
                                q_expr = None
                        if isinstance(q_expr, exp.Expression) and fn_id:
                            QueryLineage(self, fn_id).copy(q_expr)
            return True

        # 8. CREATE [OR REPLACE] SECURE [MATERIALIZED] VIEW
        m_sec = re.match(
            r"^(CREATE\s+(?:OR\s+REPLACE\s+)?)(SECURE\s+)((?:MATERIALIZED\s+)?VIEW\b.*)$",
            cleaned,
            re.IGNORECASE | re.DOTALL,
        )
        if m_sec:
            is_mat = m_sec.group(3).upper().startswith("MATERIALIZED")
            normalized = f"{m_sec.group(1)}{m_sec.group(3)}"
            m_nm = re.match(
                r"^(?:MATERIALIZED\s+)?VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?([^\s(;]+)",
                m_sec.group(3),
                re.IGNORECASE,
            )
            target_id = ""
            if m_nm:
                parts = self._parse_ident_parts(m_nm.group(1))
                db, schema, name = self._parts_to_db_schema_name(parts)
                target_id = self._register_node(
                    db,
                    schema,
                    name,
                    NodeType.MATERIALIZED_VIEW if is_mat else NodeType.VIEW,
                    is_dependency=False,
                    definition=raw_stmt,
                )
            self._process_normalized_statement(normalized, raw_stmt)
            if target_id:
                self._set_meta(
                    target_id, "materialized", "materialized_view" if is_mat else "secure_view"
                )
                self._set_meta(target_id, "secure", "true")
            return True

        # 9. CREATE [OR REPLACE] (FOREIGN|ICEBERG|UNLOGGED) TABLE
        m_st = re.match(
            r"^(CREATE\s+(?:OR\s+REPLACE\s+)?)(FOREIGN|ICEBERG|UNLOGGED)\s+(TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([^\s(;]+).*)$",
            cleaned,
            re.IGNORECASE | re.DOTALL,
        )
        if m_st:
            modifier = m_st.group(2).lower()
            mat = {
                "foreign": "foreign_table",
                "iceberg": "iceberg_table",
                "unlogged": "unlogged_table",
            }[modifier]
            parts = self._parse_ident_parts(m_st.group(4))
            db, schema, name = self._parts_to_db_schema_name(parts)
            target_id = self._register_node(
                db, schema, name, NodeType.TABLE, is_dependency=False, definition=raw_stmt
            )
            self._set_meta(target_id, "materialized", mat)
            if modifier == "foreign":
                m_srv = re.search(r"\bSERVER\s+([^\s(;]+)", cleaned, re.IGNORECASE)
                if m_srv:
                    self._set_meta(
                        target_id, "foreign_server", self._clean_ident_part(m_srv.group(1))
                    )
            self._attach_location_dep(cleaned, target_id)
            normalized = f"{m_st.group(1)}{m_st.group(3)}"
            norm_clean = re.sub(
                r"\s+SERVER\s+[^\s(;]+.*$", "", normalized, flags=re.IGNORECASE | re.DOTALL
            )
            self._process_normalized_statement(norm_clean, raw_stmt)
            return True

        # 10. CREATE [OR REPLACE] EXTERNAL TABLE
        m_ext = re.match(
            r"^CREATE\s+(?:OR\s+REPLACE\s+)?EXTERNAL\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([^\s(;]+)",
            cleaned,
            re.IGNORECASE | re.DOTALL,
        )
        if m_ext:
            parts = self._parse_ident_parts(m_ext.group(1))
            db, schema, name = self._parts_to_db_schema_name(parts)
            target_id = self._register_node(
                db, schema, name, NodeType.TABLE, is_dependency=False, definition=raw_stmt
            )
            self._set_meta(target_id, "materialized", "external_table")
            self._attach_location_dep(cleaned, target_id)
            self._process_normalized_statement(cleaned, raw_stmt)
            return True

        return False

    def _determine_create_type(self, stmt: exp.Create) -> tuple[NodeType | None, str]:
        kind = str(stmt.args.get("kind") or "TABLE").upper()
        if kind in IGNORED_CREATE_KINDS:
            return None, ""
        props = stmt.args.get("properties")
        prop_exprs = props.expressions if isinstance(props, exp.Properties) else []
        is_materialized = any(isinstance(p, exp.MaterializedProperty) for p in prop_exprs)
        is_dynamic = hasattr(exp, "DynamicProperty") and any(
            isinstance(p, exp.DynamicProperty) for p in prop_exprs
        )
        is_streaming = hasattr(exp, "StreamingTableProperty") and any(
            isinstance(p, exp.StreamingTableProperty) for p in prop_exprs
        )
        is_temp = (
            any(isinstance(p, exp.TemporaryProperty) for p in prop_exprs)
            or "TEMP" in kind
            or "VOLATILE" in kind
        )
        is_transient = (
            hasattr(exp, "TransientProperty")
            and any(isinstance(p, exp.TransientProperty) for p in prop_exprs)
            or "TRANSIENT" in kind
        )
        is_external = (
            hasattr(exp, "ExternalProperty")
            and any(isinstance(p, exp.ExternalProperty) for p in prop_exprs)
            or "EXTERNAL" in kind
        )
        is_iceberg = hasattr(exp, "IcebergProperty") and any(
            isinstance(p, exp.IcebergProperty) for p in prop_exprs
        )
        is_unlogged = hasattr(exp, "UnloggedProperty") and any(
            isinstance(p, exp.UnloggedProperty) for p in prop_exprs
        )

        if is_streaming or "STREAMING" in kind:
            return NodeType.DYNAMIC_TABLE, "streaming_table"
        if is_dynamic or "DYNAMIC" in kind:
            return NodeType.DYNAMIC_TABLE, "dynamic_table"
        if "MATERIALIZED" in kind or is_materialized:
            return NodeType.MATERIALIZED_VIEW, "materialized_view"
        if "VIEW" in kind:
            return NodeType.VIEW, "temp_view" if is_temp else "view"
        if "TABLE" in kind:
            if is_external:
                return NodeType.TABLE, "external_table"
            if is_iceberg:
                return NodeType.TABLE, "iceberg_table"
            if is_transient:
                return NodeType.TABLE, "transient_table"
            if is_unlogged:
                return NodeType.TABLE, "unlogged_table"
            if is_temp:
                return NodeType.TABLE, "temp_table"
            return NodeType.TABLE, ""
        return None, ""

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
            raw_cmd = source_ddl or self._safe_sql(stmt)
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
                result = self.context.result(definition)
                target_id = result.id
                self.nodes[target_id] = result
            if target_id:
                QueryLineage(self, target_id).copy(stmt)
        elif isinstance(stmt, exp.Create):
            node_type, mat = self._determine_create_type(stmt)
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
            if mat:
                self._set_meta(target_id, "materialized", mat)
            self._extract_table_columns_and_fks(stmt, target_id, db, schema, sql)

            # Handle CLONE, LIKE, and ClickHouse MV TO <target>
            clone_expr = stmt.args.get("clone")
            if isinstance(clone_expr, exp.Clone) and isinstance(clone_expr.this, exp.Table):
                src_id = self._resolve_table(
                    clone_expr.this, default_database=db, default_schema=schema
                )
                self._add_edge(src_id, target_id, EdgeKind.DEPENDENCY)
            to_table_expr: exp.Table | None = None
            props = stmt.args.get("properties")
            if isinstance(props, exp.Properties):
                for p in props.expressions:
                    if isinstance(p, exp.LikeProperty) and isinstance(p.this, exp.Table):
                        src_id = self._resolve_table(
                            p.this, default_database=db, default_schema=schema
                        )
                        self._add_edge(src_id, target_id, EdgeKind.DEPENDENCY)
                    elif (
                        hasattr(exp, "ToTableProperty")
                        and isinstance(p, exp.ToTableProperty)
                        and isinstance(p.this, exp.Table)
                    ):
                        to_table_expr = p.this

            query_expr = stmt.args.get("expression")
            if isinstance(query_expr, exp.Expression):
                QueryLineage(self, target_id).write(stmt, query_expr)

            if to_table_expr is not None:
                dst_id = self._resolve_table(
                    to_table_expr, default_database=db, default_schema=schema
                )
                mv_node = self.nodes.get(target_id)
                mappings = (
                    [
                        ColumnMapping(
                            source_column=c.name, target_column=c.name, transform="direct"
                        )
                        for c in mv_node.columns
                    ]
                    if mv_node
                    else []
                )
                self._add_edge(target_id, dst_id, EdgeKind.DEPENDENCY, mappings)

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
                    db,
                    schema,
                    name,
                    NodeType.TABLE,
                    is_dependency=False,
                    definition=source_ddl or None,
                )
                if target_id:
                    sql_txt = source_ddl or self._safe_sql(stmt)
                    conflict = stmt.args.get("conflict")
                    has_conflict_update = (
                        hasattr(exp, "OnConflict")
                        and isinstance(conflict, exp.OnConflict)
                        and bool(
                            conflict.expressions
                            or "UPDATE" in str(conflict.args.get("action") or "").upper()
                        )
                    ) or bool(
                        re.search(
                            r"\bON\s+CONFLICT\b.*\bDO\s+UPDATE\b|\bON\s+DUPLICATE\s+KEY\s+UPDATE\b",
                            sql_txt,
                            re.IGNORECASE | re.DOTALL,
                        )
                    )
                    if stmt.args.get("overwrite") or re.search(
                        r"\bINSERT\s+OVERWRITE\b", sql_txt, re.IGNORECASE
                    ):
                        self._set_meta(target_id, "incremental_strategy", "insert_overwrite")
                        self._set_meta_if_empty(target_id, "materialized", "incremental")
                    elif has_conflict_update:
                        self._set_meta(target_id, "incremental_strategy", "merge")
                        self._set_meta_if_empty(target_id, "materialized", "incremental")
                query_expr = stmt.args.get("expression")
                if target_id and isinstance(query_expr, exp.Expression):
                    QueryLineage(self, target_id).write(stmt, query_expr)

        elif isinstance(stmt, (exp.Merge, exp.Update, exp.Delete)) and isinstance(
            stmt.this, exp.Table
        ):
            db, schema, name = _extract_table_parts(stmt.this)
            db, schema = self._apply_session_context(db, schema)
            target_id = self._register_node(
                db,
                schema,
                name,
                NodeType.TABLE,
                is_dependency=False,
                definition=source_ddl or None,
            )
            if target_id and isinstance(stmt, exp.Merge):
                self._set_meta(target_id, "incremental_strategy", "merge")
                self._set_meta_if_empty(target_id, "materialized", "incremental")
            if target_id:
                QueryLineage(self, target_id).modify(stmt)

        elif isinstance(stmt, exp.Copy) and isinstance(stmt.this, exp.Table):
            db, schema, name = _extract_table_parts(stmt.this)
            db, schema = self._apply_session_context(db, schema)
            target_id = self._register_node(
                db,
                schema,
                name,
                NodeType.TABLE,
                is_dependency=False,
                definition=source_ddl or None,
            )
            if target_id:
                for f_expr in stmt.args.get("files") or []:
                    if isinstance(f_expr, exp.Table):
                        src_raw = f_expr.name or ""
                        if src_raw.startswith("@"):
                            src_id = self._resolve_stage_ref(src_raw)
                        else:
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
                                updated.append(replace(c, description=comment_text))
                                found = True
                            else:
                                updated.append(c)
                        if not found:
                            updated.append(ColumnInfo(name=col_name, description=comment_text))
                        self.nodes[nid].columns = updated

    def _process_raw_statement(self, raw_stmt: str) -> None:
        if self._try_handle_special_ddl(raw_stmt):
            return
        try:
            dialect = SqlglotDialect.get_or_raise(self.sqlglot_dialect)
            tokens = dialect.tokenize(raw_stmt)
            stops = [token.start for token in tokens if token.token_type == TokenType.SEMICOLON]
            parsed_one = dialect.parser(error_level=ErrorLevel.WARN).parse(tokens, raw_stmt)
            for s in parsed_one:
                if isinstance(s, exp.Expression):
                    self._process_statement(
                        s, _source_ddl(s, raw_stmt, stops) or raw_stmt, raw_stmt
                    )
        except Exception as stmt_err:
            try:
                parsed_one = sqlglot_parse(raw_stmt, read=None, error_level=ErrorLevel.WARN)
                for s in parsed_one:
                    if isinstance(s, exp.Expression):
                        self._process_statement(s, raw_stmt, raw_stmt)
            except Exception:
                self.warnings.append(f"Skipped unparseable statement: {stmt_err}")

    def parse(self, content: str) -> DataFlowGraph:
        if not content or not content.strip():
            raise InvalidSQLError("SQL content is empty.")
        cleaned = _preprocess_sql(content, self.dialect)
        if not SQL_KEYWORD_CHECK.search(cleaned):
            raise InvalidSQLError("Invalid SQL: no SQL DDL/query keywords found.")

        if _SPECIAL_DDL_TRIGGER_RE.search(cleaned) is not None:
            for raw_stmt in _split_statements_fallback(cleaned):
                self._process_raw_statement(raw_stmt)
        else:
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
        if self._finish:
            self.context.finish(graph)
        graph.stats = compute_stats(graph)
        return graph


def parse_sql_ast(
    content: str,
    dialect: Dialect = Dialect.POSTGRES,
    source: str = "",
) -> DataFlowGraph:
    """Parse multi-dialect SQL content into a DataFlowGraph using sqlglot AST."""
    return SqlAstParser(dialect=dialect, source=source).parse(content)
