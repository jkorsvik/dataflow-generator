"""Ordered output fields shared by the SQL, VQL and dbt lineage parsers.

A query inside a filter or FROM clause reads tables, but its internal aliases
are not columns on the enclosing model. Keep projections local until the real
boundary (view, CTE or write target) and resolve positional names there.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import NamedTuple

from ..models import ColumnInfo, ColumnMapping, Node


def query_result(number: int, definition: str) -> Node:
    """Represent a standalone SELECT without declaring a physical table or view."""
    label = f"Query {number}"
    return Node(
        id=f"query::{number}",
        label=label,
        full_name=label,
        definition=definition,
        metadata={"query_result": True},
    )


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


def rename(fields: list[Field], names: list[str], warn: Callable[[str], None]) -> list[Field]:
    if not names:
        return fields
    if not fields:
        return [Field(name) for name in names]
    if len(names) > len(fields) or any(f.name == "*" for f in fields):
        warn("Output names could not be aligned. Check wildcard expansion.")
        return [Field(name) for name in names]
    return [replace(f, name=names[i]) if i < len(names) else f for i, f in enumerate(fields)]


def union(
    left: list[Field], right: list[Field], warn: Callable[[str], None], *, by_name: bool = False
) -> list[Field]:
    """Combine corresponding fields without introducing the right-hand aliases."""
    if by_name:
        peers = {f.name.lower(): f for f in right}
        pairs = [(f, peers.pop(f.name.lower(), Field(""))) for f in left]
        extra = list(peers.values())
    elif len(left) != len(right) or any(f.name == "*" for f in (*left, *right)):
        warn("UNION branch widths could not be aligned. Check wildcard expansion.")
        return left
    else:
        pairs = list(zip(left, right, strict=True))
        extra = []
    return [replace(a, inputs=tuple(dict.fromkeys(a.inputs + b.inputs))) for a, b in pairs] + extra


def group_mappings(fields: list[Field]) -> tuple[list[ColumnInfo], dict[str, list[ColumnMapping]]]:
    """Group the final projection by source, retaining output order."""
    columns: list[ColumnInfo] = []
    groups: dict[str, list[ColumnMapping]] = defaultdict(list)
    for value in fields:
        if not value.name or value.name == "*":
            continue
        columns.append(ColumnInfo(value.name, value.data_type))
        for src in value.inputs:
            groups[src.node].append(ColumnMapping(src.column, value.name, src.transform))
    return columns, groups


def table_fields(node: Node) -> list[Field]:
    return [Field(col.name, (Origin(node.id, col.name),), col.data_type) for col in node.columns]


@dataclass(slots=True)
class Relation:
    names: set[str]
    fields: list[Field]
    node: str = ""
    element: Field | None = None
    index: dict[str, list[Field]] = field(init=False)

    def __post_init__(self) -> None:
        self.index = defaultdict(list)
        for value in self.fields:
            if value.name:
                self.index[value.name.lower()].append(value)

    def origins(self, column: str) -> tuple[Origin, ...] | None:
        matches = self.index.get(column.lower())
        if matches:
            return matches[0].inputs if len(matches) == 1 else None
        if self.element:
            # BigQuery exposes the fields of an unnested struct via the element alias.
            return self.element.inputs
        # A missing schema is common for an external table. Never invent a
        # base-table field for a constant or a missing derived-table output.
        if self.node and not self.fields:
            return (Origin(self.node, column),)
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
                matches = [s for s in self.sources if (s.node and not s.fields) or "*" in s.index]
        if len(matches) > 1:
            return None
        if matches:
            return matches[0].origins(name)
        if self.parent:
            return self.parent.resolve(name, prefix)
        return ()

    def expand(self, table: str = "") -> list[Field]:
        fields = [] if table else list(self.using.values())
        for source in self.sources:
            if table and table.lower() not in source.names:
                continue
            if not source.fields and source.node:
                fields.append(Field("*", (Origin(source.node, "*"),)))
            fields.extend(
                value for value in source.fields if table or value.name.lower() not in self.using
            )
        return fields
