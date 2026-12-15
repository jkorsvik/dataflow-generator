from __future__ import annotations

import re
from dataclasses import dataclass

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

SQL_VALIDATION_PATTERNS = (
    re.compile(
        r"\b(CREATE|SELECT|FROM|JOIN|VIEW|TABLE|DATASOURCE|WRAPPER|ASSOCIATION|CONNECT)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|WITH)\b", re.IGNORECASE),
)

DESC_SOURCE_RE = re.compile(r"source>>(.*?)<<source", re.IGNORECASE | re.DOTALL)

SQL_KEYWORDS_SKIP = frozenset(
    {
        "select",
        "with",
        "values",
        "lateral",
        "unnest",
        "table",
        "dual",
        "only",
        "where",
        "on",
        "using",
        "as",
        "set",
        "flatten",
        "join",
        "inner",
        "left",
        "right",
        "full",
        "outer",
        "cross",
        "natural",
        "union",
        "intersect",
        "except",
        "group",
        "order",
        "having",
        "limit",
        "offset",
        "fetch",
        "context",
        "sql",
        "true",
        "false",
        "null",
    }
)

EXPRESSION_KEYWORDS = frozenset(
    [
        "case",
        "when",
        "then",
        "else",
        "end",
        "and",
        "or",
        "not",
        "is",
        "in",
        "between",
        "like",
        "distinct",
        "cast",
        "over",
        "by",
        "asc",
        "desc",
        "partition",
        "nulls",
        "first",
        "last",
        "rows",
        "range",
        "unbounded",
        "preceding",
        "following",
        "current",
        "row",
    ]
)

CLAUSE_STOP_WORDS = frozenset(
    {
        "where",
        "group",
        "having",
        "order",
        "limit",
        "offset",
        "fetch",
        "union",
        "intersect",
        "except",
        "using",
        "context",
        "cache",
        "timetoliveincache",
        "searchmethods",
        "declare",
        "trace",
    }
)

JOIN_MODIFIERS = frozenset(
    {"inner", "left", "right", "full", "outer", "cross", "natural", "hash", "merge", "nested"}
)
AGG_FUNC_NAMES = frozenset(
    {
        "count",
        "sum",
        "avg",
        "min",
        "max",
        "array_agg",
        "string_agg",
        "group_concat",
        "listagg",
        "stddev",
        "variance",
        "median",
        "percentile_cont",
        "first",
        "last",
    }
)


@dataclass(slots=True, frozen=True)
class VqlToken:
    kind: str  # WORD | QUOTED | STRING | NUMBER | SYMBOL
    value: str
    pos: int

    @property
    def upper(self) -> str:
        return self.value.upper() if self.kind == "WORD" else ""

    @property
    def lower(self) -> str:
        return self.value.lower() if self.kind in {"WORD", "QUOTED"} else ""

    def is_kw(self, kw: str) -> bool:
        return self.kind == "WORD" and self.value.lower() == kw.lower()

    def is_sym(self, sym: str) -> bool:
        return self.kind == "SYMBOL" and self.value == sym


def tokenize_vql(text: str) -> list[VqlToken]:
    """Lex VQL text into typed tokens, skipping --, #, and /* */ comments outside literals."""
    tokens: list[VqlToken] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "-" and i + 1 < n and text[i + 1] == "-":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "#":
            i += 1
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if ch == "'":
            start = i
            i += 1
            buf: list[str] = []
            while i < n:
                c = text[i]
                if c == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        buf.append("'")
                        i += 2
                        continue
                    i += 1
                    break
                buf.append(c)
                i += 1
            tokens.append(VqlToken("STRING", "".join(buf), start))
            continue
        if ch == '"':
            start = i
            i += 1
            buf = []
            while i < n:
                c = text[i]
                if c == '"':
                    if i + 1 < n and text[i + 1] == '"':
                        buf.append('"')
                        i += 2
                        continue
                    i += 1
                    break
                buf.append(c)
                i += 1
            tokens.append(VqlToken("QUOTED", "".join(buf), start))
            continue
        if ch.isdigit():
            start = i
            i += 1
            while i < n and (
                text[i].isdigit() or (text[i] == "." and i + 1 < n and text[i + 1].isdigit())
            ):
                i += 1
            tokens.append(VqlToken("NUMBER", text[start:i], start))
            continue
        if ch.isalpha() or ch == "_":
            start = i
            i += 1
            while i < n and (text[i].isalnum() or text[i] in "_$"):
                i += 1
            tokens.append(VqlToken("WORD", text[start:i], start))
            continue
        tokens.append(VqlToken("SYMBOL", ch, i))
        i += 1
    return tokens


def _split_token_statements(
    tokens: list[VqlToken], raw_text: str
) -> list[tuple[list[VqlToken], str]]:
    """Split token list into statements on top-level semicolons, keeping raw source slices."""
    stmts: list[tuple[list[VqlToken], str]] = []
    cur: list[VqlToken] = []
    depth = 0
    for tok in tokens:
        if tok.is_sym("("):
            depth += 1
        elif tok.is_sym(")"):
            depth = max(0, depth - 1)
        if depth == 0 and tok.is_sym(";"):
            if cur:
                start_pos = cur[0].pos
                end_pos = tok.pos
                stmts.append((cur, raw_text[start_pos:end_pos].strip()))
                cur = []
            continue
        cur.append(tok)
    if cur:
        start_pos = cur[0].pos
        stmts.append((cur, raw_text[start_pos:].strip()))
    return stmts


def _match_paren_tokens(tokens: list[VqlToken], open_idx: int) -> int:
    """Return index of matching ')' token or -1."""
    depth = 1
    i = open_idx + 1
    n = len(tokens)
    while i < n:
        if tokens[i].is_sym("("):
            depth += 1
        elif tokens[i].is_sym(")"):
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _read_dotted_ident(tokens: list[VqlToken], pos: int) -> tuple[list[str], int]:
    """Read `a.b` or `"db"."view"` starting at `pos`."""
    n = len(tokens)
    if pos >= n or tokens[pos].kind not in {"WORD", "QUOTED"}:
        return [], pos
    parts = [tokens[pos].value]
    idx = pos + 1
    while idx + 1 < n and tokens[idx].is_sym(".") and tokens[idx + 1].kind in {"WORD", "QUOTED"}:
        parts.append(tokens[idx + 1].value)
        idx += 2
    return parts, idx


def _split_top_level_commas(tokens: list[VqlToken]) -> list[list[VqlToken]]:
    groups: list[list[VqlToken]] = []
    cur: list[VqlToken] = []
    depth = 0
    for tok in tokens:
        if tok.is_sym("("):
            depth += 1
        elif tok.is_sym(")"):
            depth = max(0, depth - 1)
        if depth == 0 and tok.is_sym(","):
            if cur:
                groups.append(cur)
                cur = []
            continue
        cur.append(tok)
    if cur:
        groups.append(cur)
    return groups


def _parse_vql_columns(schema_tokens: list[VqlToken]) -> list[ColumnInfo]:
    """Parse Denodo `col:type (props)` or SQL `col TYPE` column definitions."""
    cols: list[ColumnInfo] = []
    for item in _split_top_level_commas(schema_tokens):
        if not item:
            continue
        first_kw = item[0].lower
        if first_kw in {"constraint", "primary", "foreign", "unique", "check"}:
            continue
        if item[0].kind not in {"WORD", "QUOTED"}:
            continue
        col_name = item[0].value
        data_type = ""
        is_pk = False
        upper_words = {t.lower for t in item if t.kind == "WORD"}
        if "primary" in upper_words and "key" in upper_words:
            is_pk = True
        if len(item) >= 3 and item[1].is_sym(":") and item[2].kind in {"WORD", "QUOTED"}:
            data_type = item[2].value
        elif len(item) >= 2 and item[1].kind in {"WORD", "QUOTED"} and not item[1].is_sym("("):
            data_type = item[1].value
        cols.append(ColumnInfo(name=col_name, data_type=data_type, is_pk=is_pk))
    return cols


def _guess_denodo_type(base_name: str) -> NodeType:
    lower = base_name.lower()
    if lower.startswith(("v_", "iv_", "rv_", "bv_", "wv_", "u_")):
        return NodeType.VIEW
    if lower.startswith(("t_", "it_", "ft_", "i_")):
        return NodeType.TABLE
    return NodeType.VIEW if "view" in lower else NodeType.TABLE


def _clean_ident(raw: str) -> str:
    return raw.strip().strip('"').strip("'")


class DenodoParser:
    """Stateless tokenizing recursive-descent parser for Denodo VQL dumps."""

    def __init__(self, source: str = "") -> None:
        self.source = source
        self.nodes: dict[str, Node] = {}
        self.edges: dict[tuple[str, str, EdgeKind], list[ColumnMapping]] = {}
        self.id_lookup: dict[str, str] = {}
        self.base_index: dict[str, list[str]] = {}
        self.warnings: list[str] = []
        self.current_db: str = ""

    def _register_node(
        self,
        raw_name: str,
        node_type: NodeType,
        *,
        is_dependency: bool = False,
        definition: str | None = None,
        folder: str = "",
        description: str = "",
        columns: list[ColumnInfo] | None = None,
        use_current_db: bool = True,
    ) -> str:
        cleaned = _clean_ident(raw_name)
        if not cleaned:
            return ""
        parts = [_clean_ident(p) for p in cleaned.split(".") if _clean_ident(p)]
        if not parts:
            return ""
        base_name = parts[-1]
        db = (
            parts[0]
            if len(parts) > 1
            else (self.current_db if use_current_db and node_type != NodeType.CTE else "")
        )
        full_name = f"{db}.{base_name}" if db else base_name
        canonical_key = full_name.lower()

        if canonical_key in self.id_lookup:
            node_id = self.id_lookup[canonical_key]
            existing = self.nodes[node_id]
            if existing.type != NodeType.CTE:
                existing_prio = NODE_TYPE_PRIORITY.get(existing.type, 0)
                incoming_prio = NODE_TYPE_PRIORITY.get(node_type, 0)
                if node_type == NodeType.CTE:
                    existing.type = NodeType.CTE
                    existing.database = ""
                elif (not is_dependency and incoming_prio >= existing_prio) or (
                    existing.type in {NodeType.UNKNOWN, NodeType.EXTERNAL}
                    and incoming_prio > existing_prio
                ):
                    existing.type = node_type
            if not existing.database and db and existing.type != NodeType.CTE:
                existing.database = db
            if definition and not is_dependency:
                if not existing.definition:
                    existing.definition = definition
                elif definition not in existing.definition:
                    existing.definition = f"{existing.definition}\n\n{definition}"
            if folder and not existing.folder:
                existing.folder = folder
            if description and not existing.description:
                existing.description = description
            if columns:
                existing.columns = merge_columns(existing.columns, columns)
            return node_id

        node_id = full_name
        self.id_lookup[canonical_key] = node_id
        if node_type != NodeType.CTE:
            self.base_index.setdefault(base_name.lower(), [])
            if node_id not in self.base_index[base_name.lower()]:
                self.base_index[base_name.lower()].append(node_id)

        self.nodes[node_id] = Node(
            id=node_id,
            label=base_name,
            full_name=full_name,
            type=node_type,
            database="" if node_type == NodeType.CTE else db,
            folder=folder,
            definition=definition if (definition and not is_dependency) else None,
            description=description,
            columns=list(columns or []),
        )
        return node_id

    def _resolve_dependency(
        self,
        parts: list[str],
        current_db: str,
        default_type: NodeType | None = None,
    ) -> str:
        clean_parts = [_clean_ident(p) for p in parts if _clean_ident(p)]
        if not clean_parts:
            return ""
        base_name = clean_parts[-1]
        if base_name.lower() in SQL_KEYWORDS_SKIP:
            return ""

        guessed = default_type or _guess_denodo_type(base_name)
        if len(clean_parts) > 1:
            return self._register_node(
                f"{clean_parts[0]}.{base_name}",
                guessed,
                is_dependency=True,
                use_current_db=False,
            )

        low = base_name.lower()
        if current_db and f"{current_db.lower()}.{low}" in self.id_lookup:
            return self.id_lookup[f"{current_db.lower()}.{low}"]
        if low in self.id_lookup:
            return self.id_lookup[low]
        candidates = self.base_index.get(low, [])
        if len(candidates) == 1:
            return candidates[0]
        if candidates and current_db:
            for cand in candidates:
                if cand.lower().startswith(f"{current_db.lower()}."):
                    return cand
        qual_name = f"{current_db}.{base_name}" if current_db else base_name
        return self._register_node(
            qual_name,
            guessed,
            is_dependency=True,
            use_current_db=False,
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

    def _scan_subqueries_in_expr(
        self,
        tokens: list[VqlToken],
        target_id: str,
        target_db: str,
        local_ctes: dict[str, str],
    ) -> None:
        """Find nested (SELECT ...) or (WITH ...) inside expression/filter token spans."""
        i = 0
        n = len(tokens)
        while i < n:
            if (
                tokens[i].is_sym("(")
                and i + 1 < n
                and tokens[i + 1].lower in {"select", "with", "sql"}
            ):
                end = _match_paren_tokens(tokens, i)
                if end != -1:
                    inner = tokens[i + 1 : end]
                    if any(t.lower in {"from", "join", "with"} for t in inner):
                        self._parse_query_tokens(inner, target_id, target_db, local_ctes)
                        i = end + 1
                        continue
            i += 1

    def _parse_query_tokens(
        self,
        tokens: list[VqlToken],
        target_id: str,
        target_db: str,
        outer_ctes: dict[str, str],
        *,
        emit_edges: bool = True,
    ) -> tuple[list[ColumnInfo], dict[str, list[tuple[str, str, str]]]]:
        """Recursive-descent VQL query parser extracting tables, CTEs, subqueries, and column lineage."""
        if not tokens:
            return [], {}

        # Strip optional leading `SQL` prefix
        idx = 0
        if tokens[idx].is_kw("SQL"):
            idx += 1
        local_ctes = dict(outer_ctes)
        target_node = self.nodes.get(target_id)
        target_full = target_node.full_name if target_node else target_id

        # Handle optional leading WITH [RECURSIVE] ...
        if idx < len(tokens) and tokens[idx].is_kw("WITH"):
            idx += 1
            if idx < len(tokens) and tokens[idx].is_kw("RECURSIVE"):
                idx += 1
            while idx < len(tokens):
                if tokens[idx].kind not in {"WORD", "QUOTED"}:
                    break
                cte_name = tokens[idx].value
                scan = idx + 1
                declared_cols: list[ColumnInfo] = []
                if scan < len(tokens) and tokens[scan].is_sym("("):
                    col_end = _match_paren_tokens(tokens, scan)
                    if col_end == -1:
                        break
                    declared_cols = _parse_vql_columns(tokens[scan + 1 : col_end])
                    scan = col_end + 1
                if scan >= len(tokens) or not tokens[scan].is_kw("AS"):
                    break
                scan += 1
                if scan >= len(tokens) or not tokens[scan].is_sym("("):
                    break
                body_end = _match_paren_tokens(tokens, scan)
                if body_end == -1:
                    self.warnings.append(f"Unclosed parenthesis in CTE '{cte_name}'")
                    break
                cte_body_tokens = tokens[scan + 1 : body_end]
                cte_def = " ".join(
                    f"'{t.value}'" if t.kind == "STRING" else t.value for t in cte_body_tokens
                )
                cte_id = f"{target_id}::cte::{cte_name}"
                self.nodes[cte_id] = Node(
                    id=cte_id,
                    label=cte_name,
                    full_name=f"{target_full}.{cte_name}",
                    type=NodeType.CTE,
                    database="",
                    definition=cte_def,
                    columns=list(declared_cols),
                    metadata={"parent_id": target_id},
                )
                inferred_cols, _ = self._parse_query_tokens(
                    cte_body_tokens, cte_id, target_db, local_ctes, emit_edges=True
                )
                if inferred_cols:
                    self.nodes[cte_id].columns = merge_columns(
                        self.nodes[cte_id].columns, inferred_cols
                    )
                local_ctes[cte_name.lower()] = cte_id
                idx = body_end + 1
                if idx < len(tokens) and tokens[idx].is_sym(","):
                    idx += 1
                    continue
                break

        rest = tokens[idx:]
        if not rest:
            return [], {}

        # Split set operations at top level (SQL UNION / UNION ALL / INTERSECT / EXCEPT)
        branches: list[list[VqlToken]] = []
        cur_branch: list[VqlToken] = []
        depth = 0
        b_i = 0
        while b_i < len(rest):
            tok = rest[b_i]
            if tok.is_sym("("):
                depth += 1
            elif tok.is_sym(")"):
                depth = max(0, depth - 1)
            if depth == 0:
                if (
                    tok.is_kw("SQL")
                    and b_i + 1 < len(rest)
                    and rest[b_i + 1].lower in {"union", "intersect", "except"}
                ):
                    if cur_branch:
                        branches.append(cur_branch)
                        cur_branch = []
                    b_i += 2
                    if b_i < len(rest) and rest[b_i].lower in {"all", "distinct"}:
                        b_i += 1
                    continue
                if tok.lower in {"union", "intersect", "except"}:
                    if cur_branch:
                        branches.append(cur_branch)
                        cur_branch = []
                    b_i += 1
                    if b_i < len(rest) and rest[b_i].lower in {"all", "distinct"}:
                        b_i += 1
                    continue
            cur_branch.append(tok)
            b_i += 1
        if cur_branch:
            branches.append(cur_branch)

        first_cols: list[ColumnInfo] = []
        first_orig: dict[str, list[tuple[str, str, str]]] = {}
        for b_idx, branch in enumerate(branches):
            b_cols, b_orig = self._parse_select_branch(
                branch, target_id, target_db, local_ctes, emit_edges=emit_edges
            )
            if b_idx == 0:
                first_cols, first_orig = b_cols, b_orig
        return first_cols, first_orig

    def _parse_select_branch(
        self,
        tokens: list[VqlToken],
        target_id: str,
        target_db: str,
        local_ctes: dict[str, str],
        *,
        emit_edges: bool = True,
    ) -> tuple[list[ColumnInfo], dict[str, list[tuple[str, str, str]]]]:
        # Unwrap parenthesized SELECT branch
        while (
            len(tokens) >= 2
            and tokens[0].is_sym("(")
            and _match_paren_tokens(tokens, 0) == len(tokens) - 1
        ):
            tokens = tokens[1:-1]
        if not tokens:
            return [], {}

        pos = 0
        if tokens[pos].is_kw("SQL"):
            pos += 1
        if pos >= len(tokens):
            return [], {}
        if tokens[pos].is_kw("WITH"):
            return self._parse_query_tokens(
                tokens[pos:], target_id, target_db, local_ctes, emit_edges=emit_edges
            )

        if not tokens[pos].is_kw("SELECT"):
            self._scan_subqueries_in_expr(tokens, target_id, target_db, local_ctes)
            return [], {}

        pos += 1
        while pos < len(tokens) and tokens[pos].lower in {"distinct", "all"}:
            pos += 1
        if pos < len(tokens) and tokens[pos].is_kw("TOP") and pos + 1 < len(tokens):
            pos += 2

        # Find top-level FROM keyword separating projection from FROM/JOIN
        from_idx: int | None = None
        depth = 0
        scan = pos
        while scan < len(tokens):
            tok = tokens[scan]
            if tok.is_sym("("):
                depth += 1
            elif tok.is_sym(")"):
                depth = max(0, depth - 1)
            elif depth == 0 and tok.is_kw("FROM"):
                from_idx = scan
                break
            elif depth == 0 and tok.lower in CLAUSE_STOP_WORDS:
                break
            scan += 1

        proj_tokens = tokens[pos:from_idx] if from_idx is not None else tokens[pos:]
        self._scan_subqueries_in_expr(proj_tokens, target_id, target_db, local_ctes)

        alias_map: dict[str, str] = {}
        subquery_outputs: dict[
            str, tuple[list[ColumnInfo], dict[str, list[tuple[str, str, str]]]]
        ] = {}
        direct_sources: list[str] = []

        if from_idx is not None:
            tail_tokens = tokens[from_idx + 1 :]
            self._scan_subqueries_in_expr(tail_tokens, target_id, target_db, local_ctes)
            self._parse_from_clause(
                tail_tokens,
                target_id,
                target_db,
                local_ctes,
                alias_map,
                subquery_outputs,
                direct_sources,
                emit_edges=emit_edges,
            )

        return self._resolve_projections(
            proj_tokens,
            target_id,
            alias_map,
            subquery_outputs,
            direct_sources,
            emit_edges=emit_edges,
        )

    def _parse_from_clause(
        self,
        tokens: list[VqlToken],
        target_id: str,
        target_db: str,
        local_ctes: dict[str, str],
        alias_map: dict[str, str],
        subquery_outputs: dict[str, tuple[list[ColumnInfo], dict[str, list[tuple[str, str, str]]]]],
        direct_sources: list[str],
        *,
        emit_edges: bool,
    ) -> None:
        i = 0
        n = len(tokens)
        sub_counter = 0

        def _register_source_item(cur_pos: int) -> int:
            nonlocal sub_counter
            if cur_pos < n and tokens[cur_pos].is_kw("SQL"):
                cur_pos += 1
            if cur_pos < n and tokens[cur_pos].is_kw("FLATTEN"):
                cur_pos += 1
            if cur_pos >= n:
                return cur_pos

            # Derived subquery: (SELECT ...) [AS] alias
            if tokens[cur_pos].is_sym("("):
                end_p = _match_paren_tokens(tokens, cur_pos)
                if end_p == -1:
                    return cur_pos + 1
                sub_tokens = tokens[cur_pos + 1 : end_p]
                sub_cols, sub_origins = self._parse_query_tokens(
                    sub_tokens, target_id, target_db, local_ctes, emit_edges=emit_edges
                )
                cur_pos = end_p + 1
                alias = ""
                if cur_pos < n and tokens[cur_pos].is_kw("AS") and cur_pos + 1 < n:
                    alias = tokens[cur_pos + 1].value.lower()
                    cur_pos += 2
                elif (
                    cur_pos < n
                    and tokens[cur_pos].kind in {"WORD", "QUOTED"}
                    and tokens[cur_pos].lower not in CLAUSE_STOP_WORDS
                    and tokens[cur_pos].lower not in JOIN_MODIFIERS
                    and tokens[cur_pos].lower not in {"join", "on", "using"}
                ):
                    alias = tokens[cur_pos].value.lower()
                    cur_pos += 1
                if not alias:
                    sub_counter += 1
                    alias = f"_sub_{sub_counter}"
                subquery_outputs[alias] = (sub_cols, sub_origins)
                return cur_pos

            parts, next_pos = _read_dotted_ident(tokens, cur_pos)
            if not parts:
                return cur_pos + 1
            base = parts[-1]
            if base.lower() in SQL_KEYWORDS_SKIP:
                return next_pos

            if len(parts) == 1 and base.lower() in local_ctes:
                src_id = local_ctes[base.lower()]
            else:
                src_id = self._resolve_dependency(parts, target_db)
            if src_id:
                if src_id not in direct_sources:
                    direct_sources.append(src_id)
                if emit_edges:
                    self._add_edge(src_id, target_id, EdgeKind.DEPENDENCY)
                alias_map.setdefault(base.lower(), src_id)

            # Read optional alias
            if next_pos < n and tokens[next_pos].is_kw("AS") and next_pos + 1 < n:
                if tokens[next_pos + 1].kind in {"WORD", "QUOTED"}:
                    if src_id:
                        alias_map[tokens[next_pos + 1].value.lower()] = src_id
                    next_pos += 2
            elif (
                next_pos < n
                and tokens[next_pos].kind in {"WORD", "QUOTED"}
                and tokens[next_pos].lower not in CLAUSE_STOP_WORDS
                and tokens[next_pos].lower not in JOIN_MODIFIERS
                and tokens[next_pos].lower not in {"join", "on", "using", "sql"}
            ):
                if src_id:
                    alias_map[tokens[next_pos].value.lower()] = src_id
                next_pos += 1
            return next_pos

        # First table factor after FROM
        i = _register_source_item(i)

        # Remaining comma-joins and JOIN clauses until top-level stop keyword
        depth = 0
        while i < n:
            tok = tokens[i]
            if tok.is_sym("("):
                depth += 1
                i += 1
                continue
            if tok.is_sym(")"):
                depth = max(0, depth - 1)
                i += 1
                continue
            if depth > 0:
                i += 1
                continue
            if tok.lower in CLAUSE_STOP_WORDS:
                break
            if tok.is_sym(","):
                i = _register_source_item(i + 1)
                continue
            if tok.is_kw("JOIN"):
                i = _register_source_item(i + 1)
                continue
            if tok.lower in JOIN_MODIFIERS:
                # Look ahead to see if this modifier leads to JOIN
                j = i + 1
                while j < n and tokens[j].lower in JOIN_MODIFIERS:
                    j += 1
                if j < n and tokens[j].is_kw("JOIN"):
                    i = _register_source_item(j + 1)
                    continue
            i += 1

    def _resolve_projections(
        self,
        proj_tokens: list[VqlToken],
        target_id: str,
        alias_map: dict[str, str],
        subquery_outputs: dict[str, tuple[list[ColumnInfo], dict[str, list[tuple[str, str, str]]]]],
        direct_sources: list[str],
        *,
        emit_edges: bool,
    ) -> tuple[list[ColumnInfo], dict[str, list[tuple[str, str, str]]]]:
        output_cols: list[ColumnInfo] = []
        col_origins: dict[str, list[tuple[str, str, str]]] = {}
        seen_cols: set[str] = set()

        def _record(out_col: str, src_id: str, src_col: str, tx: str, dtype: str = "") -> None:
            low = out_col.lower()
            if low not in seen_cols:
                seen_cols.add(low)
                output_cols.append(ColumnInfo(name=out_col, data_type=dtype))
            col_origins.setdefault(low, [])
            if src_id and (src_id, src_col, tx) not in col_origins[low]:
                col_origins[low].append((src_id, src_col, tx))
            if emit_edges and src_id:
                self._add_edge(
                    src_id,
                    target_id,
                    EdgeKind.DEPENDENCY,
                    [ColumnMapping(source_column=src_col, target_column=out_col, transform=tx)],
                )

        def _resolve_col(alias_key: str, col_name: str, tx: str) -> list[tuple[str, str, str]]:
            clow = col_name.lower()
            if alias_key:
                if alias_key in subquery_outputs:
                    _sc, sorig = subquery_outputs[alias_key]
                    return [
                        (sid, scol, tx if tx != "direct" else stx)
                        for sid, scol, stx in sorig.get(clow, [])
                    ]
                if alias_key in alias_map:
                    return [(alias_map[alias_key], col_name, tx)]
                return []
            # Unqualified
            sub_hits: list[tuple[str, str, str]] = []
            for _sc, sorig in subquery_outputs.values():
                for sid, scol, stx in sorig.get(clow, []):
                    sub_hits.append((sid, scol, tx if tx != "direct" else stx))
            if sub_hits:
                return sub_hits
            matching = [
                sid
                for sid in direct_sources
                if (nd := self.nodes.get(sid)) and any(c.name.lower() == clow for c in nd.columns)
            ]
            if len(matching) == 1:
                return [(matching[0], col_name, tx)]
            if len(direct_sources) == 1:
                return [(direct_sources[0], col_name, tx)]
            return []

        for item in _split_top_level_commas(proj_tokens):
            if not item:
                continue
            # Bare `*`
            if len(item) == 1 and item[0].is_sym("*"):
                for _sc, sorig in subquery_outputs.values():
                    for sc in _sc:
                        for sid, scol, stx in sorig.get(sc.name.lower(), []):
                            _record(sc.name, sid, scol, stx, sc.data_type)
                for sid in direct_sources:
                    nd = self.nodes.get(sid)
                    if nd:
                        for sc in nd.columns:
                            _record(sc.name, sid, sc.name, "direct", sc.data_type)
                continue
            # Qualified `alias.*`
            if (
                len(item) == 3
                and item[0].kind in {"WORD", "QUOTED"}
                and item[1].is_sym(".")
                and item[2].is_sym("*")
            ):
                ak = item[0].value.lower()
                if ak in subquery_outputs:
                    scols, sorig = subquery_outputs[ak]
                    for sc in scols:
                        for sid, scol, stx in sorig.get(sc.name.lower(), []):
                            _record(sc.name, sid, scol, stx, sc.data_type)
                elif ak in alias_map:
                    sid = alias_map[ak]
                    nd = self.nodes.get(sid)
                    if nd:
                        for sc in nd.columns:
                            _record(sc.name, sid, sc.name, "direct", sc.data_type)
                continue

            # Split optional top-level `AS alias` or trailing identifier alias
            expr_toks = item
            out_name = ""
            as_pos: int | None = None
            depth = 0
            for k, tok in enumerate(item):
                if tok.is_sym("("):
                    depth += 1
                elif tok.is_sym(")"):
                    depth = max(0, depth - 1)
                elif depth == 0 and tok.is_kw("AS"):
                    as_pos = k
            if (
                as_pos is not None
                and as_pos + 1 < len(item)
                and item[as_pos + 1].kind in {"WORD", "QUOTED"}
            ):
                out_name = item[as_pos + 1].value
                expr_toks = item[:as_pos]
            elif (
                len(item) >= 2
                and item[-1].kind in {"WORD", "QUOTED"}
                and (
                    item[-2].kind in {"WORD", "QUOTED", "NUMBER", "STRING"} or item[-2].is_sym(")")
                )
                and not item[-2].is_sym(".")
                and item[-1].lower not in {"end", "null", "true", "false"}
                and not (len(item) == 3 and item[1].is_sym("."))
            ):
                # Trailing alias like `SUM(total) rev` (not `a.col`)
                out_name = item[-1].value
                expr_toks = item[:-1]

            # Simple column ref: `col` or `alias.col`
            if (
                len(expr_toks) == 1
                and expr_toks[0].kind in {"WORD", "QUOTED"}
                and (expr_toks[0].kind == "QUOTED" or expr_toks[0].lower not in SQL_KEYWORDS_SKIP)
            ):
                src_col = expr_toks[0].value
                col_out = out_name or src_col
                hits = _resolve_col("", src_col, "direct")
                if col_out.lower() not in seen_cols:
                    seen_cols.add(col_out.lower())
                    output_cols.append(ColumnInfo(name=col_out))
                for sid, scol, tx in hits:
                    _record(col_out, sid, scol, tx)
                continue

            if (
                len(expr_toks) == 3
                and expr_toks[0].kind in {"WORD", "QUOTED"}
                and expr_toks[1].is_sym(".")
                and expr_toks[2].kind in {"WORD", "QUOTED"}
            ):
                ak = expr_toks[0].value.lower()
                src_col = expr_toks[2].value
                col_out = out_name or src_col
                hits = _resolve_col(ak, src_col, "direct")
                if col_out.lower() not in seen_cols:
                    seen_cols.add(col_out.lower())
                    output_cols.append(ColumnInfo(name=col_out))
                for sid, scol, tx in hits:
                    _record(col_out, sid, scol, tx)
                continue

            # Complex expression / aggregation
            if not out_name:
                continue
            has_agg = any(
                expr_toks[k].lower in AGG_FUNC_NAMES
                and k + 1 < len(expr_toks)
                and expr_toks[k + 1].is_sym("(")
                for k in range(len(expr_toks))
            )
            tx = "aggregation" if has_agg else "expression"
            if out_name.lower() not in seen_cols:
                seen_cols.add(out_name.lower())
                output_cols.append(ColumnInfo(name=out_name))

            t_i = 0
            while t_i < len(expr_toks):
                tok = expr_toks[t_i]
                if tok.kind in {"WORD", "QUOTED"}:
                    # Skip function names followed by '('
                    if t_i + 1 < len(expr_toks) and expr_toks[t_i + 1].is_sym("("):
                        t_i += 1
                        continue
                    if (
                        t_i + 2 < len(expr_toks)
                        and expr_toks[t_i + 1].is_sym(".")
                        and expr_toks[t_i + 2].kind in {"WORD", "QUOTED"}
                    ):
                        for sid, scol, stx in _resolve_col(
                            tok.value.lower(), expr_toks[t_i + 2].value, tx
                        ):
                            _record(out_name, sid, scol, stx)
                        t_i += 3
                        continue
                    # Exclude CAST types and window syntax, but preserve quoted fields.
                    is_type = (t_i > 0 and expr_toks[t_i - 1].is_kw("as")) or (
                        t_i > 1
                        and expr_toks[t_i - 2].is_sym(":")
                        and expr_toks[t_i - 1].is_sym(":")
                    )
                    if not is_type and (
                        tok.kind == "QUOTED"
                        or tok.lower not in SQL_KEYWORDS_SKIP
                        and tok.lower not in EXPRESSION_KEYWORDS
                    ):
                        for sid, scol, stx in _resolve_col("", tok.value, tx):
                            _record(out_name, sid, scol, stx)
                t_i += 1

        return output_cols, col_origins

    def _extract_kv_string(self, tokens: list[VqlToken], key: str) -> list[str]:
        """Extract all string values for `KEY = '...'` at token level."""
        vals: list[str] = []
        i = 0
        n = len(tokens)
        while i + 2 < n:
            if (
                tokens[i].is_kw(key)
                and tokens[i + 1].is_sym("=")
                and tokens[i + 2].kind == "STRING"
            ):
                vals.append(tokens[i + 2].value)
                i += 3
                continue
            i += 1
        return vals

    def _extract_kv_ident(self, tokens: list[VqlToken], key: str) -> list[str]:
        vals: list[str] = []
        i = 0
        n = len(tokens)
        while i + 2 < n:
            if tokens[i].is_kw(key) and tokens[i + 1].is_sym("="):
                parts, next_i = _read_dotted_ident(tokens, i + 2)
                if parts:
                    vals.append(".".join(parts))
                    i = next_i
                    continue
                if tokens[i + 2].kind == "STRING":
                    vals.append(tokens[i + 2].value)
                    i += 3
                    continue
            i += 1
        return vals

    def _process_statement(self, tokens: list[VqlToken], raw_stmt: str) -> None:
        if not tokens:
            return
        n = len(tokens)
        pos = 0

        # CONNECT DATABASE <db> | CREATE [OR REPLACE] DATABASE <db>
        if tokens[0].is_kw("CONNECT") and n >= 3 and tokens[1].is_kw("DATABASE"):
            self.current_db = _clean_ident(tokens[2].value)
            return

        if not tokens[0].is_kw("CREATE") and not tokens[0].is_kw("ALTER"):
            return

        is_alter = tokens[0].is_kw("ALTER")
        pos = 1
        if (
            not is_alter
            and pos + 1 < n
            and tokens[pos].is_kw("OR")
            and tokens[pos + 1].is_kw("REPLACE")
        ):
            pos += 2
        if pos >= n:
            return

        # CREATE [OR REPLACE] DATABASE <db>
        if not is_alter and tokens[pos].is_kw("DATABASE") and pos + 1 < n:
            self.current_db = _clean_ident(tokens[pos + 1].value)
            return

        # ALTER INTERFACE VIEW <name> ... SET IMPLEMENTATION <impl>
        if is_alter:
            if tokens[pos].is_kw("INTERFACE"):
                pos += 1
            if pos >= n or not (tokens[pos].is_kw("VIEW") or tokens[pos].is_kw("TABLE")):
                return
            is_view = tokens[pos].is_kw("VIEW")
            pos += 1
            parts, next_pos = _read_dotted_ident(tokens, pos)
            if not parts:
                return
            target_id = self._register_node(
                ".".join(parts),
                NodeType.VIEW if is_view else NodeType.TABLE,
                is_dependency=True,
                definition=raw_stmt,
            )
            target_db = (
                self.nodes[target_id].database if target_id in self.nodes else self.current_db
            )
            for k in range(next_pos, n - 2):
                if tokens[k].is_kw("SET") and tokens[k + 1].is_kw("IMPLEMENTATION"):
                    impl_parts, _ = _read_dotted_ident(tokens, k + 2)
                    if impl_parts:
                        impl_id = self._resolve_dependency(impl_parts, target_db, NodeType.VIEW)
                        self._add_edge(impl_id, target_id, EdgeKind.IMPLEMENTATION)
            return

        # CREATE [OR REPLACE] DATASOURCE <kind> <name>
        if tokens[pos].is_kw("DATASOURCE"):
            pos += 1
            # Skip datasource kind word (JDBC, DF, JSON, XML, WS, ODBC, CUSTOM, etc.)
            if pos < n and tokens[pos].kind == "WORD":
                pos += 1
            parts, _ = _read_dotted_ident(tokens, pos)
            if not parts:
                return
            folders = self._extract_kv_string(tokens, "FOLDER")
            descs = self._extract_kv_string(tokens, "DESCRIPTION")
            self._register_node(
                ".".join(parts),
                NodeType.DATASOURCE,
                is_dependency=False,
                definition=raw_stmt,
                folder=folders[-1].strip() if folders else "",
                description=descs[-1].strip() if descs else "",
            )
            return

        # CREATE [OR REPLACE] WRAPPER <kind> <name> ... DATASOURCENAME = <ds>
        if tokens[pos].is_kw("WRAPPER"):
            pos += 1
            if pos < n and tokens[pos].kind == "WORD":
                pos += 1
            parts, _ = _read_dotted_ident(tokens, pos)
            if not parts:
                return
            folders = self._extract_kv_string(tokens, "FOLDER")
            descs = self._extract_kv_string(tokens, "DESCRIPTION")
            cols: list[ColumnInfo] = []
            # Extract optional OUTPUTSCHEMA (col:type, ...)
            for k in range(n - 1):
                if tokens[k].is_kw("OUTPUTSCHEMA") and tokens[k + 1].is_sym("("):
                    end_p = _match_paren_tokens(tokens, k + 1)
                    if end_p != -1:
                        cols = _parse_vql_columns(tokens[k + 2 : end_p])
                        break
            wrapper_id = self._register_node(
                ".".join(parts),
                NodeType.WRAPPER,
                is_dependency=False,
                definition=raw_stmt,
                folder=folders[-1].strip() if folders else "",
                description=descs[-1].strip() if descs else "",
                columns=cols,
            )
            wrapper_db = (
                self.nodes[wrapper_id].database if wrapper_id in self.nodes else self.current_db
            )
            for ds_name in self._extract_kv_ident(tokens, "DATASOURCENAME"):
                ds_parts = [p for p in ds_name.split(".") if p]
                ds_id = self._resolve_dependency(ds_parts, wrapper_db, NodeType.DATASOURCE)
                self._add_edge(ds_id, wrapper_id, EdgeKind.WRAPPER_SOURCE)
            return

        # CREATE [OR REPLACE] ASSOCIATION <name> ... ENDPOINT <ep> / ROLE <r> <view>
        if tokens[pos].is_kw("ASSOCIATION"):
            pos += 1
            assoc_parts, _ = _read_dotted_ident(tokens, pos)
            endpoints: list[list[str]] = []
            k = 0
            while k < n:
                if tokens[k].is_kw("ENDPOINT"):
                    p1, np1 = _read_dotted_ident(tokens, k + 1)
                    if p1:
                        # Check for `ENDPOINT role_name view_name` vs `ENDPOINT view_name`
                        p2, np2 = _read_dotted_ident(tokens, np1)
                        if p2 and tokens[np1].lower not in {
                            "description",
                            "preconditions",
                            "add",
                            "alter",
                        }:
                            endpoints.append(p2)
                            k = np2
                            continue
                        endpoints.append(p1)
                        k = np1
                        continue
                elif tokens[k].is_kw("ROLE") and k > 2:
                    # Denodo syntax: ROLE <role_name> <view_name> (mult)
                    p1, np1 = _read_dotted_ident(tokens, k + 1)
                    p2, np2 = _read_dotted_ident(tokens, np1)
                    if p1 and p2:
                        endpoints.append(p2)
                        k = np2
                        continue
                k += 1
            if len(endpoints) >= 2:
                assoc_db = assoc_parts[0] if len(assoc_parts) > 1 else self.current_db
                ep1_id = self._resolve_dependency(endpoints[0], assoc_db, NodeType.VIEW)
                ep2_id = self._resolve_dependency(endpoints[1], assoc_db, NodeType.VIEW)
                self._add_edge(ep1_id, ep2_id, EdgeKind.ASSOCIATION)
            return

        # CREATE [OR REPLACE] [INTERFACE] VIEW | [MATERIALIZED|EXTERNAL|TEMPORARY|TEMP] TABLE
        is_view = False
        is_table = False
        if tokens[pos].is_kw("INTERFACE"):
            pos += 1
        if pos < n and tokens[pos].is_kw("VIEW"):
            is_view = True
            pos += 1
        else:
            while pos < n and tokens[pos].lower in {
                "materialized",
                "external",
                "temporary",
                "temp",
            }:
                pos += 1
            if pos < n and tokens[pos].is_kw("TABLE"):
                is_table = True
                pos += 1

        if not (is_view or is_table):
            return

        name_parts, header_end = _read_dotted_ident(tokens, pos)
        if not name_parts:
            return
        raw_target_name = ".".join(name_parts)
        target_base_lower = name_parts[-1].lower()

        # Optional `I18N <locale>` then `(col:type, ...)` before body keywords
        schema_scan = header_end
        if schema_scan + 1 < n and tokens[schema_scan].is_kw("I18N"):
            schema_scan += 2
        declared_cols: list[ColumnInfo] = []
        if schema_scan < n and tokens[schema_scan].is_sym("("):
            end_p = _match_paren_tokens(tokens, schema_scan)
            if end_p != -1:
                declared_cols = _parse_vql_columns(tokens[schema_scan + 1 : end_p])
                header_end = end_p + 1

        folders = self._extract_kv_string(tokens, "FOLDER")
        folder = folders[-1].strip() if folders else ""
        descs = self._extract_kv_string(tokens, "DESCRIPTION")
        description = descs[-1].strip() if descs else ""
        dlq_vals = self._extract_kv_string(tokens, "DATA_LOAD_QUERY")

        # Find `WRAPPER (<kind> <wrapper_name>)` clauses in table/searchmethod metadata
        wrapper_refs: list[list[str]] = []
        for k in range(header_end, n - 3):
            if tokens[k].is_kw("WRAPPER") and tokens[k + 1].is_sym("("):
                w_end = _match_paren_tokens(tokens, k + 1)
                if w_end != -1:
                    inner_pos = k + 2
                    if inner_pos < w_end and tokens[inner_pos].kind == "WORD":
                        # Either `WRAPPER (jdbc wrapper_name)` or `WRAPPER (wrapper_name)`
                        p_first, np_first = _read_dotted_ident(tokens, inner_pos)
                        p_second, _ = _read_dotted_ident(tokens, np_first)
                        if p_second:
                            wrapper_refs.append(p_second)
                        elif p_first and tokens[inner_pos].lower not in {
                            "jdbc",
                            "df",
                            "json",
                            "ws",
                            "xml",
                            "odbc",
                            "custom",
                        }:
                            wrapper_refs.append(p_first)

        # Base view vs Table: `CREATE TABLE ... WRAPPER (kind external_wrapper)` without DATA_LOAD_QUERY -> BASE_VIEW
        distinct_wrappers = [
            w
            for w in wrapper_refs
            if w[-1].lower() != target_base_lower or ".".join(w).lower() in self.id_lookup
        ]
        if is_view:
            target_type = NodeType.VIEW
        elif distinct_wrappers and not dlq_vals:
            target_type = NodeType.BASE_VIEW
        else:
            target_type = NodeType.TABLE

        target_id = self._register_node(
            raw_target_name,
            target_type,
            is_dependency=False,
            definition=raw_stmt,
            folder=folder,
            description=description,
            columns=declared_cols,
        )
        if not target_id:
            return
        target_db = self.nodes[target_id].database

        # Wire WRAPPER_SOURCE edges for distinct external wrappers
        for w_parts in distinct_wrappers:
            w_id = self._resolve_dependency(w_parts, target_db, NodeType.WRAPPER)
            if w_id != target_id:
                self._add_edge(w_id, target_id, EdgeKind.WRAPPER_SOURCE)

        # SET IMPLEMENTATION <impl>
        if is_view:
            for k in range(header_end, n - 2):
                if tokens[k].is_kw("SET") and tokens[k + 1].is_kw("IMPLEMENTATION"):
                    impl_parts, _ = _read_dotted_ident(tokens, k + 2)
                    if impl_parts:
                        impl_id = self._resolve_dependency(impl_parts, target_db, NodeType.VIEW)
                        self._add_edge(impl_id, target_id, EdgeKind.IMPLEMENTATION)

        # DESCRIPTION source>>...<<source annotations
        for desc_raw in descs:
            for src_raw in DESC_SOURCE_RE.findall(desc_raw):
                src_parts = [p for p in _clean_ident(src_raw).split(".") if p]
                if src_parts:
                    src_id = self._resolve_dependency(src_parts, target_db)
                    self._add_edge(src_id, target_id, EdgeKind.DESCRIPTION)

        # Extract AS <query> at top level
        query_tokens: list[VqlToken] = []
        depth = 0
        for k in range(header_end, n):
            if tokens[k].is_sym("("):
                depth += 1
            elif tokens[k].is_sym(")"):
                depth = max(0, depth - 1)
            elif depth == 0 and tokens[k].is_kw("AS"):
                query_tokens = tokens[k + 1 :]
                break

        if query_tokens:
            out_cols, _ = self._parse_query_tokens(query_tokens, target_id, target_db, {})
            if out_cols:
                self.nodes[target_id].columns = merge_columns(
                    self.nodes[target_id].columns, out_cols
                )
        elif not is_view and dlq_vals:
            for dlq in dlq_vals:
                dlq_tokens = tokenize_vql(dlq)
                out_cols, _ = self._parse_query_tokens(dlq_tokens, target_id, target_db, {})
                if out_cols:
                    self.nodes[target_id].columns = merge_columns(
                        self.nodes[target_id].columns, out_cols
                    )

    def parse(self, content: str) -> DataFlowGraph:
        if not content or not any(pat.search(content) for pat in SQL_VALIDATION_PATTERNS):
            raise InvalidSQLError("Invalid SQL/VQL: content is empty or contains no SQL keywords.")

        tokens = tokenize_vql(content)
        for stmt_tokens, raw_stmt in _split_token_statements(tokens, content):
            self._process_statement(stmt_tokens, raw_stmt)

        for (src_id, tgt_id, kind), mappings in list(self.edges.items()):
            if kind != EdgeKind.IMPLEMENTATION or mappings:
                continue
            src_node = self.nodes.get(src_id)
            tgt_node = self.nodes.get(tgt_id)
            if not src_node or not tgt_node or not src_node.columns or not tgt_node.columns:
                continue
            src_by_lower: dict[str, str] = {}
            for col in src_node.columns:
                if col.name:
                    src_by_lower.setdefault(col.name.lower(), col.name)
            inferred = [
                ColumnMapping(
                    source_column=src_by_lower[col.name.lower()],
                    target_column=col.name,
                    transform="direct",
                )
                for col in tgt_node.columns
                if col.name and col.name.lower() in src_by_lower
            ]
            if inferred:
                self.edges[(src_id, tgt_id, kind)] = merge_column_mappings(mappings, inferred)

        graph = DataFlowGraph(
            nodes=sorted(self.nodes.values(), key=lambda nd: nd.id),
            edges=sorted(
                (
                    Edge(source=s, target=t, kind=k, column_lineage=cl)
                    for (s, t, k), cl in self.edges.items()
                ),
                key=lambda e: (e.source, e.target, str(e.kind)),
            ),
            dialect=Dialect.DENODO,
            source=self.source,
            warnings=list(dict.fromkeys(self.warnings)),
        )
        graph.stats = compute_stats(graph)
        return graph


def parse_denodo(content: str, source: str = "") -> DataFlowGraph:
    """Parse Denodo VQL content into a DataFlowGraph using a recursive-descent parser."""
    return DenodoParser(source=source).parse(content)
