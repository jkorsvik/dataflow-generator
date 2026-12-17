"""Ordered output fields shared by the SQL, VQL and dbt lineage parsers.

A query inside a filter or FROM clause reads tables, but its internal aliases
are not columns on the enclosing model. Keep projections local until the real
boundary (view, CTE or write target) and resolve positional names there.
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import NamedTuple

from ..models import (
    ColumnInfo,
    ColumnMapping,
    DataFlowGraph,
    EdgeKind,
    Node,
    NodeType,
    merge_column_mappings,
)

WILDCARD_WARNING = "Cannot fully expand * without source columns."


class Origin(NamedTuple):
    node: str
    column: str
    transform: str = "direct"


@dataclass(frozen=True, slots=True)
class Field:
    # Constants and unnamed expressions still occupy a slot in a UNION or INSERT.
    name: str
    inputs: tuple[Origin, ...] = ()
    data_type: str = ""
    is_expression_name: bool = False


def rename(fields: list[Field], names: list[str], warn: Callable[[str], None]) -> list[Field]:
    if not names:
        return fields
    if not fields:
        return [Field(name) for name in names]
    if len(names) > len(fields) or any(f.name == "*" for f in fields):
        warn("Output names could not be aligned. Check wildcard expansion.")
        return [Field(name) for name in names]
    return [
        replace(f, name=names[i], is_expression_name=False) if i < len(names) else f
        for i, f in enumerate(fields)
    ]


def union(
    left: list[Field], right: list[Field], warn: Callable[[str], None], *, by_name: bool = False
) -> list[Field]:
    """Combine corresponding fields without introducing the right-hand aliases."""
    if any(f.name == "*" for f in (*left, *right)):
        warn("UNION branch widths could not be aligned. Check wildcard expansion.")
        return [Field("*") if f.name == "*" else f for f in left]
    if by_name:
        peers = {f.name.lower(): f for f in right}
        pairs = [(f, peers.pop(f.name.lower(), Field(""))) for f in left]
        extra = list(peers.values())
    elif len(left) != len(right):
        warn("UNION branch widths could not be aligned. Check wildcard expansion.")
        return left
    else:
        pairs = list(zip(left, right, strict=True))
        extra = []
    return [replace(a, inputs=tuple(dict.fromkeys(a.inputs + b.inputs))) for a, b in pairs] + extra


@dataclass(slots=True)
class ProjectionContext:
    """Number query results across files and remember unexpanded, unmodified stars."""

    query_count: int = 0
    stars: dict[str, str] = field(default_factory=dict)

    def result(self, definition: str) -> Node:
        """Represent a standalone SELECT without declaring a physical table or view."""
        self.query_count += 1
        label = f"Query {self.query_count}"
        return Node(
            id=f"query::{self.query_count}",
            label=label,
            full_name=label,
            definition=definition,
            metadata={"query_result": True},
        )

    def collect(
        self, target: str, fields: list[Field], warn: Callable[[str], None]
    ) -> tuple[list[ColumnInfo], dict[str, list[ColumnMapping]]]:
        """Group final mappings by source and remember pass-throughs for a second pass."""
        if len(fields) == 1 and fields[0].name == "*" and len(fields[0].inputs) == 1:
            parent = fields[0].inputs[0].node
            if parent != target:
                self.stars[target] = parent
        else:
            self.stars.pop(target, None)
        columns: list[ColumnInfo] = []
        groups: dict[str, list[ColumnMapping]] = defaultdict(list)
        # A graph addresses a field by name. Never merge repeated SELECT slots,
        # and never let a generated label steal the name of a later alias.
        reserved = {f.name.lower() for f in fields if f.name}
        seen: set[str] = set()
        suffixes: dict[str, int] = defaultdict(int)
        for position, value in enumerate(fields, 1):
            if value.name == "*":
                continue
            base = value.name or f"expression_{position}"
            key = base.lower()
            name = base
            if key in seen or (not value.name and key in reserved):
                while name.lower() in reserved or name.lower() in seen:
                    suffixes[key] += 1
                    name = f"{base}_{suffixes[key]}"
            if name != value.name:
                reason = "Repeated" if value.name else "Unnamed"
                warn(
                    f"{reason} output at position {position}. Showing {name}. Add an explicit alias."
                )
            seen.add(name.lower())
            columns.append(
                ColumnInfo(name, value.data_type, is_expression_name=value.is_expression_name)
            )
            for src in value.inputs:
                groups[src.node].append(ColumnMapping(src.column, name, src.transform))
        return columns, groups

    def resolve(
        self, nodes: dict[str, Node], edges: dict[tuple[str, str, EdgeKind], list[ColumnMapping]]
    ) -> set[str]:
        """Propagate complete schemas forward and named uses backward through SELECT *.

        Only walk a single explicit pass-through, never arbitrary table dependencies.
        The queue and per-field visited set also handle cycles and long view chains.
        """
        if not self.stars:
            return set()
        parents = {
            child: parent
            for child, parent in self.stars.items()
            if (parent, child, EdgeKind.DEPENDENCY) in edges and not nodes[child].columns
        }
        children: dict[str, list[str]] = defaultdict(list)
        for child, parent in parents.items():
            children[parent].append(child)

        # A schema may be declared later in a dump or a separate file.
        complete: set[str] = set()
        forward = deque(parent for parent in children if nodes[parent].columns)
        while forward:
            parent = forward.popleft()
            for child in children[parent]:
                if child not in complete:
                    nodes[child].columns = [
                        ColumnInfo(c.name, c.data_type, is_expression_name=c.is_expression_name)
                        for c in nodes[parent].columns
                    ]
                    complete.add(child)
                    forward.append(child)

        # With no declared schema, only claim fields requested by consumers.
        pending = deque(
            (source, m.source_column)
            for (source, _, kind), mappings in edges.items()
            if source in parents and kind == EdgeKind.DEPENDENCY
            for m in mappings
        )
        seen: set[tuple[str, str]] = set()
        while pending:
            child, name = pending.popleft()
            key = child, name.lower()
            if child in complete or key in seen:
                continue
            seen.add(key)
            nodes[child].columns.append(ColumnInfo(name))
            parent = parents[child]
            if parent in parents:
                pending.append((parent, name))

        for child, parent in parents.items():
            existing = edges[(parent, child, EdgeKind.DEPENDENCY)]
            inferred = [ColumnMapping(c.name, c.name, "direct") for c in nodes[child].columns]
            existing[:] = merge_column_mappings(existing, inferred)
        return complete

    def finish(self, graph: DataFlowGraph) -> None:
        if not self.stars:
            return
        complete = self.resolve(
            graph.node_map(), {(e.source, e.target, e.kind): e.column_lineage for e in graph.edges}
        )
        if complete:
            resolved = {f"{node}: {WILDCARD_WARNING}" for node in complete}
            graph.warnings[:] = [w for w in graph.warnings if w not in resolved]


def table_fields(node: Node) -> list[Field]:
    return [
        Field(col.name, (Origin(node.id, col.name),), col.data_type, col.is_expression_name)
        for col in node.columns
    ]


@dataclass(slots=True)
class Relation:
    names: set[str]
    fields: list[Field]
    table: Node | None = None
    element: Field | None = None
    index: dict[str, list[Field]] = field(init=False)

    def __post_init__(self) -> None:
        self.index = defaultdict(list)
        for value in self.fields:
            if value.name:
                self.index[value.name.lower()].append(value)

    @property
    def open_schema(self) -> bool:
        # The documented dbt columns can be a subset of the actual schema.
        return self.table is not None and (
            not self.fields
            or self.table.type
            in {NodeType.DBT_MODEL, NodeType.DBT_SOURCE, NodeType.DBT_SEED, NodeType.DBT_SNAPSHOT}
        )

    def origins(self, column: str) -> tuple[Origin, ...] | None:
        matches = self.index.get(column.lower())
        if matches:
            return matches[0].inputs if len(matches) == 1 else None
        if self.element:
            # BigQuery exposes the fields of an unnested struct via the element alias.
            return self.element.inputs
        # A missing schema is common for an external table. Never invent a
        # base-table field for a constant or a missing derived-table output.
        if self.table and self.open_schema:
            return (Origin(self.table.id, column),)
        wildcards = self.index.get("*", [])
        if len(wildcards) > 1:
            return None
        if wildcards:
            return tuple(o._replace(column=column) for o in wildcards[0].inputs)
        return ()


@dataclass(slots=True)
class Scope:
    parent: Scope | None = None
    sources: list[Relation] = field(default_factory=list)
    using: dict[str, Field] = field(default_factory=dict)

    def resolve(self, name: str, prefix: str = "") -> tuple[Origin, ...] | None:
        """None means ambiguous. Do not fall through to a parent in that case."""
        key = name.lower()
        if prefix:
            matches = [s for s in self.sources if prefix.lower() in s.names]
        elif key in self.using:
            return self.using[key].inputs
        else:
            matches = [s for s in self.sources if key in s.index]
            if not matches:
                matches = [s for s in self.sources if s.open_schema or "*" in s.index]
        if len(matches) > 1:
            return None
        if matches:
            return matches[0].origins(name)
        if self.parent:
            return self.parent.resolve(name, prefix)
        return ()

    def inherits_expression_name(self, name: str, inputs: tuple[Origin, ...]) -> bool:
        """A quoted reference can re-use an implicit formula as its output heading."""
        return any(
            field.is_expression_name and field.inputs == inputs
            for source in self.sources
            for field in source.index.get(name.lower(), [])
        )

    def expand(self, table: str = "") -> list[Field]:
        fields = [] if table else list(self.using.values())
        for source in self.sources:
            if table and table.lower() not in source.names:
                continue
            if not source.fields and source.table:
                fields.append(Field("*", (Origin(source.table.id, "*"),)))
            fields.extend(
                value for value in source.fields if table or value.name.lower() not in self.using
            )
        return fields
