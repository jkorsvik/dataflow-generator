"""Track ordered SQL projections until a real target (including a CTE) is known."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from sqlglot import exp
from sqlglot.errors import SqlglotError

from ..models import EdgeKind, Node, NodeType, merge_columns
from .projection import (
    WILDCARD_WARNING,
    Field,
    Origin,
    Relation,
    Scope,
    rename,
    table_fields,
    union,
)

if TYPE_CHECKING:
    from .sql import SqlAstParser

# SQLGlot has used both spellings within the supported range.
_FROM = "from_" if "from_" in exp.Select.arg_types else "from"
_WITH = "with_" if "with_" in exp.Select.arg_types else "with"
_EXCEPT = "except_" if "except_" in exp.Star.arg_types else "except"
_QUERIES = (exp.Select, exp.SetOperation, exp.Subquery)


def _duckdb_label(expression: exp.Expression) -> str:
    """DuckDB displays parenthesized operators and internal names for some functions."""
    root = expression.copy()
    for part in reversed(list(root.walk())):
        replacement: exp.Expression
        if isinstance(part, exp.Binary) and not isinstance(part.parent, exp.Paren):
            replacement = exp.Paren(this=part.copy())
        elif isinstance(part, exp.Count) and isinstance(part.this, exp.Star):
            replacement = exp.Anonymous(this="count_star")
        elif isinstance(part, exp.Substring):
            replacement = exp.Anonymous(
                this=exp.to_identifier("substring", quoted=True),
                expressions=[a.copy() for a in part.iter_expressions()],
            )
        else:
            continue
        if part is root:
            root = replacement
        else:
            part.replace(replacement)
    return root.sql(dialect="duckdb", comments=False, normalize_functions="lower")


def _output_name(expression: exp.Expression, dialect: str | None) -> str:
    """Keep aliases and direct names. Give an anonymous calculation its own output.

    SQLGlot's alias_or_name can be the star in COUNT(*) or a string literal.
    Neither is a field name. Use a positional label for subqueries, sensitive
    literals and complex expressions instead of copying SQL into an identifier.
    """
    if isinstance(expression, exp.Alias):
        return expression.alias
    if isinstance(expression, exp.Column):
        return expression.name
    if (
        dialect in ("postgres", "redshift")
        and isinstance(expression, exp.Func)
        and not isinstance(expression, exp.Cast)
    ):
        return (
            expression.name
            if isinstance(expression, exp.Anonymous)
            else expression.sql_name().lower()
        )
    for i, part in enumerate(expression.walk()):
        if i >= 64 or isinstance(part, (*_QUERIES, exp.Parameter, exp.Placeholder)):
            return ""
        if isinstance(part, exp.Literal) and part.is_string:
            return ""
    try:
        if dialect == "duckdb":
            label = _duckdb_label(expression)
        else:
            label = expression.sql(dialect=dialect, comments=False)
    except (SqlglotError, ValueError, TypeError, NotImplementedError):
        return ""
    return label if len(label) <= 128 and "'" not in label and "\n" not in label else ""


class QueryLineage:
    """Record table reads immediately. Publish field mappings once per target."""

    def __init__(self, parser: SqlAstParser, target: str) -> None:
        self.parser = parser
        self.target = target
        self.node = parser.nodes[target]

    def _warn(self, detail: str) -> None:
        self.parser.warnings.append(f"{self.target}: {detail}")

    def _publish(self, fields: list[Field], names: list[str] | None = None) -> None:
        columns, groups = self.parser.context.collect(
            self.target, rename(fields, names or [], self._warn), self._warn
        )
        self.node.columns = merge_columns(self.node.columns, columns)
        for src_id, maps in groups.items():
            self.parser._add_edge(src_id, self.target, EdgeKind.DEPENDENCY, maps)

    def _with(self, owner: exp.Expression, outer_ctes: dict[str, str]) -> dict[str, str]:
        clause = owner.args.get(_WITH)
        if not isinstance(clause, exp.With):
            return outer_ctes
        visible = outer_ctes.copy()
        for cte in clause.expressions:
            if not isinstance(cte, exp.CTE) or not cte.alias_or_name:
                continue
            name = cte.alias_or_name
            base = f"{self.target}::cte::{name}"
            cid = base
            suffix = 1
            while cid in self.parser.nodes:
                suffix += 1
                cid = f"{base}::{suffix}"
            self.parser.nodes[cid] = Node(
                id=cid,
                label=name,
                full_name=f"{self.node.full_name}.{name}",
                type=NodeType.CTE,
                definition=self.parser._safe_sql(cte),
                database=self.node.database,
                schema=self.node.schema,
                metadata={"parent_id": self.target},
            )
            if clause.args.get("recursive"):
                visible[name.lower()] = cid
            nested = QueryLineage(self.parser, cid)
            nested._publish(nested._query(cte.this, visible), cte.alias_column_names)
            visible[name.lower()] = cid
        return visible

    def _table(self, item: exp.Table, ctes: dict[str, str]) -> str:
        if not item.db and not item.catalog and item.name.lower() in ctes:
            return ctes[item.name.lower()]
        return self.parser._resolve_table(
            item, default_database=self.node.database, default_schema=self.node.schema
        )

    def _array_source(
        self, item: exp.Expression, names: set[str], scope: Scope, ctes: dict[str, str]
    ) -> bool:
        """Bind UNNEST and lateral FLATTEN outputs to their input expressions."""
        fn = item.this if isinstance(item, exp.Lateral) else item
        if not isinstance(fn, (exp.Unnest, exp.Explode)):
            return False
        aliases = list(item.alias_column_names or fn.alias_column_names)
        args = fn.expressions if isinstance(fn, exp.Unnest) else [fn.this]
        values = [
            Field(
                "",
                tuple(
                    src._replace(transform="expression")
                    for src in self._value(arg, scope, ctes).inputs
                ),
            )
            for arg in args
            if isinstance(arg, exp.Expression)
        ]
        if not values:
            return True
        if not aliases and item.alias:
            aliases = [item.alias]
        if isinstance(fn, exp.Explode) and not aliases:
            aliases = ["col"]
        if len(values) == 1 and len(aliases) > 1:
            # Snowflake exposes SEQ, KEY, PATH, INDEX, VALUE and THIS.
            values *= len(aliases)
        fields = rename(values, aliases, self._warn)
        element = None
        if not names and len(fields) == 1 and fields[0].name:
            element = fields[0]
            names.add(element.name.lower())
        offset = fn.args.get("offset")
        if isinstance(offset, exp.Identifier):
            fields.append(Field(offset.name, values[0].inputs))
        scope.sources.append(Relation(names, fields, element=element))
        return True

    def _join(self, item: exp.Expression, scope: Scope, ctes: dict[str, str]) -> None:
        if isinstance(item, exp.Join):
            before = len(scope.sources)
            self._join(item.this, scope, ctes)
            if before and len(scope.sources) == before + 1:
                right = scope.sources[-1]
                left = Scope(sources=scope.sources[:before], using=scope.using)
                using = [key.name for key in item.args.get("using") or []]
                if item.args.get("method") == "NATURAL":
                    using = [
                        f.name
                        for f in left.expand()
                        if f.name.lower() in right.index and f.name != "*"
                    ]
                for key in using:
                    a, b = left.resolve(key), right.origins(key)
                    if a is None or b is None:
                        self._warn(f"Ambiguous join key {key}. Field mapping omitted.")
                        continue
                    side = item.args.get("side")
                    inputs = b if side == "RIGHT" else a + b if side == "FULL" else a
                    scope.using[key.lower()] = Field(key, inputs)
            self._predicates(item, scope, ctes, ("on",))
            return
        names = {item.alias_or_name.lower()} if item.alias_or_name else set()
        if self._array_source(item, names, scope, ctes):
            return
        node_id = ""
        if isinstance(item, exp.Table) and item.name:
            node_id = self._table(item, ctes)
            if not node_id:
                return
            if not item.alias:
                names.add(".".join(p.name for p in item.parts).lower())
            self.parser._add_edge(node_id, self.target, EdgeKind.DEPENDENCY)
            fields = table_fields(self.parser.nodes[node_id])
        elif isinstance(item, (exp.Subquery, exp.Lateral)):
            fields = self._query(item.this, ctes, scope if isinstance(item, exp.Lateral) else None)
        else:
            self._predicates(item, scope, ctes, ("this", "expressions"))
            return
        scope.sources.append(
            Relation(
                names,
                rename(fields, item.alias_column_names, self._warn),
                self.parser.nodes.get(node_id),
            )
        )
        for joined in item.args.get("joins") or []:
            self._join(joined, scope, ctes)

    def _sources(self, query: exp.Expression, scope: Scope, ctes: dict[str, str]) -> None:
        clause = query.args.get(_FROM)
        if isinstance(clause, exp.From) and isinstance(clause.this, exp.Expression):
            self._join(clause.this, scope, ctes)
        for joined in query.args.get("joins") or []:
            self._join(joined, scope, ctes)

    def _predicates(
        self, expr: exp.Expression, scope: Scope, ctes: dict[str, str], keys: tuple[str, ...]
    ) -> None:
        # A predicate subquery can change which rows survive. It contributes a
        # table dependency, but none of its projected fields are result fields.
        for key in keys:
            arg = expr.args.get(key)
            for item in arg if isinstance(arg, list) else [arg]:
                if isinstance(item, exp.Expression):
                    for part in item.walk(prune=lambda e: isinstance(e, _QUERIES)):
                        if isinstance(part, _QUERIES):
                            self._query(part, ctes, scope)

    def _value(self, expression: exp.Expression, scope: Scope, ctes: dict[str, str]) -> Field:
        while isinstance(expression, exp.Paren):
            expression = expression.this
        expr = (expression.this if isinstance(expression, exp.Alias) else expression).unnest()
        inputs: list[Origin] = []
        aggregate = False
        # A nested SELECT owns its own names, aggregation and predicates.
        # Only the selected scalar value crosses this boundary.
        for part in expr.walk(prune=lambda e: isinstance(e, _QUERIES)):
            if isinstance(part, _QUERIES):
                inner = self._query(part, ctes, scope)
                if len(inner) == 1 and not isinstance(part.parent, exp.Exists):
                    inputs.extend(inner[0].inputs)
            elif isinstance(part, exp.AggFunc):
                aggregate = True
            elif isinstance(part, exp.Column) and part.name and not part.is_star:
                prefix = ".".join(p for p in (part.catalog, part.db, part.table) if p)
                origins = scope.resolve(part.name, prefix)
                if origins == () and part.table and self.parser.sqlglot_dialect == "bigquery":
                    # For t.address.city the graph records the top-level field t.address.
                    owner = ".".join(p for p in (part.catalog, part.db) if p)
                    if owner or any(part.table.lower() in source.index for source in scope.sources):
                        origins = scope.resolve(part.table, owner)
                if origins is None:
                    self._warn(f"Ambiguous column {part.name}. Field mapping omitted.")
                else:
                    inputs.extend(origins)
        simple = isinstance(expr, (exp.Column, *_QUERIES))
        unique = tuple(
            dict.fromkeys(
                Origin(
                    src.node,
                    src.column,
                    "aggregation"
                    if aggregate or src.transform == "aggregation"
                    else src.transform
                    if simple
                    else "expression",
                )
                for src in inputs
            )
        )
        name = _output_name(expression, self.parser.sqlglot_dialect)
        formula = (
            scope.inherits_expression_name(name, unique)
            if isinstance(expression, exp.Column)
            else bool(name) and not isinstance(expression, exp.Alias)
        )
        return Field(name, unique, is_expression_name=formula)

    def _expand(
        self, star: exp.Star, table: str, scope: Scope, ctes: dict[str, str]
    ) -> list[Field]:
        fields = scope.expand(table)
        if not fields or any(f.name == "*" for f in fields):
            self._warn(WILDCARD_WARNING)
        excluded = {e.name.lower() for e in star.args.get(_EXCEPT) or []}
        replacements = {
            e.alias.lower(): self._value(e, scope, ctes) for e in star.args.get("replace") or []
        }
        renames = {e.this.name.lower(): e.alias for e in star.args.get("rename") or []}
        result = []
        for original in fields:
            if original.name == "*" and (excluded or replacements or renames):
                result.append(Field("*"))
                continue
            key = original.name.lower()
            if key not in excluded:
                value = replacements.get(key, original)
                result.append(
                    replace(value, name=renames[key], is_expression_name=False)
                    if key in renames
                    else value
                )
        return result

    def _set(
        self, query: exp.SetOperation, ctes: dict[str, str], parent: Scope | None
    ) -> list[Field]:
        left = self._query(query.this, ctes, parent)
        right = self._query(query.expression, ctes, parent)
        # INTERSECT and EXCEPT test membership in the right input.
        if not isinstance(query, exp.Union):
            return left
        return union(left, right, self._warn, by_name=bool(query.args.get("by_name")))

    def _query(
        self, expr: exp.Expression, outer_ctes: dict[str, str], parent: Scope | None = None
    ) -> list[Field]:
        ctes = self._with(expr, outer_ctes)
        if isinstance(expr, exp.SetOperation):
            return self._set(expr, ctes, parent)
        if isinstance(expr, exp.Subquery):
            return self._query(expr.this, ctes, parent)
        if not isinstance(expr, exp.Select):
            for table in expr.find_all(exp.Table):
                if table.name:
                    self.parser._add_edge(
                        self._table(table, ctes), self.target, EdgeKind.DEPENDENCY
                    )
            return []
        scope = Scope(parent)
        self._sources(expr, scope, ctes)
        self._predicates(expr, scope, ctes, ("where", "having", "qualify", "group", "order"))
        fields: list[Field] = []
        for value in expr.expressions:
            if isinstance(value, exp.Star):
                fields.extend(self._expand(value, "", scope, ctes))
            elif isinstance(value, exp.Column) and isinstance(value.this, exp.Star):
                fields.extend(self._expand(value.this, value.table, scope, ctes))
            else:
                fields.append(self._value(value, scope, ctes))
        return fields

    def write(self, statement: exp.Create | exp.Insert, query: exp.Expression) -> None:
        names = []
        if isinstance(statement.this, exp.Schema):
            names = [
                item.name
                for item in statement.this.expressions
                if isinstance(item, (exp.Identifier, exp.ColumnDef))
            ]
        if isinstance(statement, exp.Insert) and not names:
            names = [c.name for c in self.node.columns]
        fields = self._query(query, self._with(statement, {}))
        if isinstance(statement, exp.Insert) and names and fields and len(names) != len(fields):
            self._warn("INSERT projection width differs from the target. Check the column list.")
            return
        self._publish(fields, names)

    def _assign(self, update: exp.Update, scope: Scope, ctes: dict[str, str]) -> None:
        fields = []
        for assignment in update.expressions:
            if isinstance(assignment, exp.EQ) and isinstance(assignment.this, exp.Column):
                src = self._value(assignment.expression, scope, ctes)
                fields.append(replace(src, name=assignment.this.name, is_expression_name=False))
        self._publish(fields)

    def modify(self, statement: exp.Update | exp.Merge | exp.Delete) -> None:
        ctes = self._with(statement, {})
        scope = Scope()
        # Bind the target to its own table so a RHS reference to its old
        # value cannot be misattributed to the only other relation in scope.
        self._join(statement.this, scope, ctes)
        self._sources(statement, scope, ctes)
        using = statement.args.get("using")
        for source in using if isinstance(using, list) else [using]:
            if isinstance(source, exp.Expression):
                self._join(source, scope, ctes)
        self._predicates(statement, scope, ctes, ("where", "on"))
        if isinstance(statement, exp.Update):
            self._assign(statement, scope, ctes)
        elif isinstance(statement, exp.Merge):
            for branch in statement.find_all(exp.When):
                self._predicates(branch, scope, ctes, ("condition",))
                action = branch.args.get("then")
                if isinstance(action, exp.Update):
                    self._assign(action, scope, ctes)
                elif isinstance(action, exp.Insert) and isinstance(action.expression, exp.Tuple):
                    values = [self._value(v, scope, ctes) for v in action.expression.expressions]
                    targets = (
                        [v.name for v in action.this.expressions]
                        if isinstance(action.this, exp.Tuple)
                        else [col.name for col in self.node.columns]
                    )
                    if targets and len(targets) == len(values):
                        self._publish(values, targets)

    def copy(self, query: exp.Expression) -> None:
        self._publish(self._query(query, {}))
