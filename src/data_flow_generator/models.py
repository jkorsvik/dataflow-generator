from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class InvalidSQLError(ValueError):
    """Raised when input SQL/VQL/dbt content is empty or invalid."""


class Dialect(StrEnum):
    AUTO = "auto"
    DENODO = "denodo"
    DBT = "dbt"
    POSTGRES = "postgres"
    SNOWFLAKE = "snowflake"
    MYSQL = "mysql"
    TSQL = "tsql"
    ORACLE = "oracle"
    SQLITE = "sqlite"
    BIGQUERY = "bigquery"
    DUCKDB = "duckdb"
    REDSHIFT = "redshift"
    SPARK = "spark"
    CLICKHOUSE = "clickhouse"
    TRINO = "trino"
    ANSI = "ansi"


class NodeType(StrEnum):
    TABLE = "table"
    VIEW = "view"
    MATERIALIZED_VIEW = "materialized_view"
    DYNAMIC_TABLE = "dynamic_table"
    FUNCTION = "function"
    PROCEDURE = "procedure"
    STREAM = "stream"
    TASK = "task"
    STAGE = "stage"
    CTE = "cte"
    DATASOURCE = "datasource"
    WRAPPER = "wrapper"
    BASE_VIEW = "base_view"
    DBT_MODEL = "dbt_model"
    DBT_SOURCE = "dbt_source"
    DBT_SEED = "dbt_seed"
    DBT_SNAPSHOT = "dbt_snapshot"
    DBT_ANALYSIS = "dbt_analysis"
    DBT_EXPOSURE = "dbt_exposure"
    DBT_METRIC = "dbt_metric"
    DBT_SAVED_QUERY = "dbt_saved_query"
    DBT_SEMANTIC_MODEL = "dbt_semantic_model"
    EXTERNAL = "external"
    UNKNOWN = "unknown"


class EdgeKind(StrEnum):
    DEPENDENCY = "dependency"
    FOREIGN_KEY = "foreign_key"
    IMPLEMENTATION = "implementation"
    WRAPPER_SOURCE = "wrapper_source"
    ASSOCIATION = "association"
    DBT_REF = "dbt_ref"
    DBT_SOURCE = "dbt_source"
    DBT_EXPOSURE = "dbt_exposure"
    DESCRIPTION = "description"


NODE_TYPE_PRIORITY: dict[NodeType, int] = {
    NodeType.UNKNOWN: 0,
    NodeType.EXTERNAL: 1,
    NodeType.STAGE: 2,
    NodeType.CTE: 2,
    NodeType.DATASOURCE: 3,
    NodeType.WRAPPER: 4,
    NodeType.TABLE: 5,
    NodeType.BASE_VIEW: 6,
    NodeType.VIEW: 7,
    NodeType.MATERIALIZED_VIEW: 8,
    NodeType.DYNAMIC_TABLE: 9,
    NodeType.FUNCTION: 9,
    NodeType.PROCEDURE: 9,
    NodeType.STREAM: 9,
    NodeType.TASK: 9,
    NodeType.DBT_SOURCE: 9,
    NodeType.DBT_SEED: 10,
    NodeType.DBT_SNAPSHOT: 11,
    NodeType.DBT_ANALYSIS: 11,
    NodeType.DBT_MODEL: 12,
    NodeType.DBT_SEMANTIC_MODEL: 13,
    NodeType.DBT_METRIC: 14,
    NodeType.DBT_SAVED_QUERY: 14,
    NodeType.DBT_EXPOSURE: 15,
}


@dataclass(slots=True, frozen=True)
class ColumnInfo:
    name: str
    data_type: str = ""
    is_pk: bool = False
    is_fk: bool = False
    description: str = ""
    # Some SQL engines use a formula as an unaliased column's heading.
    is_expression_name: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "data_type": self.data_type,
            "is_pk": self.is_pk,
            "is_fk": self.is_fk,
            "description": self.description,
            **({"is_expression_name": True} if self.is_expression_name else {}),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ColumnInfo:
        return cls(
            name=str(data["name"]),
            data_type=str(data.get("data_type") or ""),
            is_pk=bool(data.get("is_pk", False)),
            is_fk=bool(data.get("is_fk", False)),
            is_expression_name=bool(data.get("is_expression_name", False)),
            description=str(data.get("description") or ""),
        )


VALID_TRANSFORMS = frozenset({"direct", "expression", "aggregation", "join_key", "unknown"})


@dataclass(slots=True, frozen=True)
class ColumnMapping:
    source_column: str
    target_column: str
    transform: str = "direct"

    def __post_init__(self) -> None:
        # A vendor-specific expression is not evidence of a direct value copy.
        if self.transform not in VALID_TRANSFORMS:
            object.__setattr__(self, "transform", "unknown")

    def to_dict(self) -> dict[str, str]:
        return {
            "source_column": self.source_column,
            "target_column": self.target_column,
            "transform": self.transform,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ColumnMapping:
        return cls(
            source_column=str(data["source_column"]),
            target_column=str(data["target_column"]),
            transform=str(data.get("transform") or "direct"),
        )


def merge_columns(existing: list[ColumnInfo], incoming: list[ColumnInfo]) -> list[ColumnInfo]:
    """Merge two column lists deterministically by lowercased name, preserving richer metadata."""
    ordered_keys: list[str] = []
    merged: dict[str, ColumnInfo] = {}
    for col in (*existing, *incoming):
        if not col.name:
            continue
        key = col.name.lower()
        prev = merged.get(key)
        if prev is None:
            ordered_keys.append(key)
            merged[key] = col
        else:
            merged[key] = ColumnInfo(
                name=prev.name if len(prev.name) >= len(col.name) else col.name,
                data_type=prev.data_type or col.data_type,
                is_pk=prev.is_pk or col.is_pk,
                is_fk=prev.is_fk or col.is_fk,
                is_expression_name=prev.is_expression_name or col.is_expression_name,
                description=prev.description or col.description,
            )
    return [merged[k] for k in ordered_keys]


def merge_column_mappings(
    existing: list[ColumnMapping], incoming: list[ColumnMapping]
) -> list[ColumnMapping]:
    """Merge column mappings deduplicating by (source_column.lower(), target_column.lower(), transform)."""
    seen: dict[tuple[str, str, str], ColumnMapping] = {}
    for m in (*existing, *incoming):
        if not m.source_column or not m.target_column:
            continue
        key = (m.source_column.lower(), m.target_column.lower(), m.transform)
        if key not in seen:
            seen[key] = m
    return list(seen.values())


@dataclass(slots=True)
class Node:
    id: str
    label: str
    full_name: str
    type: NodeType = NodeType.UNKNOWN
    database: str = ""
    schema: str = ""
    folder: str = ""
    definition: str | None = None
    description: str = ""
    tags: list[str] = field(default_factory=list)
    columns: list[ColumnInfo] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "full_name": self.full_name,
            "type": str(self.type),
            "database": self.database,
            "schema": self.schema,
            "folder": self.folder,
            "definition": self.definition,
            "description": self.description,
            "tags": list(self.tags),
            "columns": [c.to_dict() for c in self.columns],
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Node:
        raw_type = str(data.get("type", NodeType.UNKNOWN))
        try:
            node_type = NodeType(raw_type)
        except ValueError:
            node_type = NodeType.UNKNOWN
        return cls(
            id=str(data["id"]),
            label=str(data.get("label") or data["id"]),
            full_name=str(data.get("full_name") or data.get("label") or data["id"]),
            type=node_type,
            database=str(data.get("database") or ""),
            schema=str(data.get("schema") or ""),
            folder=str(data.get("folder") or ""),
            definition=data.get("definition"),
            description=str(data.get("description") or ""),
            tags=[str(t) for t in data.get("tags") or []],
            columns=[
                ColumnInfo.from_dict(c) for c in data.get("columns") or [] if isinstance(c, dict)
            ],
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass(slots=True)
class Edge:
    source: str
    target: str
    kind: EdgeKind = EdgeKind.DEPENDENCY
    column_lineage: list[ColumnMapping] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "source": self.source,
            "target": self.target,
            "kind": str(self.kind),
            "column_lineage": [m.to_dict() for m in self.column_lineage],
        }
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Edge:
        raw_kind = str(data.get("kind", EdgeKind.DEPENDENCY))
        try:
            kind = EdgeKind(raw_kind)
        except ValueError:
            kind = EdgeKind.DEPENDENCY
        raw_lineage = data.get("column_lineage") or []
        return cls(
            source=str(data["source"]),
            target=str(data["target"]),
            kind=kind,
            column_lineage=[ColumnMapping.from_dict(m) for m in raw_lineage if isinstance(m, dict)],
        )


@dataclass(slots=True)
class GraphStats:
    node_count: int = 0
    edge_count: int = 0
    databases: dict[str, int] = field(default_factory=dict)
    types: dict[str, int] = field(default_factory=dict)
    roots: list[str] = field(default_factory=list)
    leaves: list[str] = field(default_factory=list)
    orphans: list[str] = field(default_factory=list)
    cycles: list[list[str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_count": self.node_count,
            "edge_count": self.edge_count,
            "databases": dict(self.databases),
            "types": dict(self.types),
            "roots": list(self.roots),
            "leaves": list(self.leaves),
            "orphans": list(self.orphans),
            "cycles": [list(c) for c in self.cycles],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GraphStats:
        return cls(
            node_count=int(data.get("node_count", 0)),
            edge_count=int(data.get("edge_count", 0)),
            databases={str(k): int(v) for k, v in (data.get("databases") or {}).items()},
            types={str(k): int(v) for k, v in (data.get("types") or {}).items()},
            roots=[str(x) for x in data.get("roots") or []],
            leaves=[str(x) for x in data.get("leaves") or []],
            orphans=[str(x) for x in data.get("orphans") or []],
            cycles=[[str(n) for n in c] for c in data.get("cycles") or []],
        )


def _merge_node(existing: Node, incoming: Node) -> Node:
    existing_prio = NODE_TYPE_PRIORITY.get(existing.type, 0)
    incoming_prio = NODE_TYPE_PRIORITY.get(incoming.type, 0)

    if existing.type == NodeType.CTE:
        chosen_type = NodeType.CTE
    elif incoming_prio >= existing_prio:
        chosen_type = incoming.type
    else:
        chosen_type = existing.type

    definition = existing.definition
    if incoming.definition:
        if not definition:
            definition = incoming.definition
        elif incoming.definition not in definition:
            definition = f"{definition}\n\n{incoming.definition}"

    merged_tags = sorted(set(existing.tags) | set(incoming.tags))
    merged_cols = merge_columns(existing.columns, incoming.columns)
    merged_meta = dict(existing.metadata)
    for k, v in incoming.metadata.items():
        if v is None or (isinstance(v, str) and not v.strip()):
            if k not in merged_meta:
                merged_meta[k] = v
            continue
        merged_meta[k] = v

    return Node(
        id=existing.id,
        label=existing.label if len(existing.label) >= len(incoming.label) else incoming.label,
        full_name=(
            incoming.full_name
            if len(incoming.full_name) > len(existing.full_name)
            else existing.full_name
        ),
        type=chosen_type,
        database=existing.database or incoming.database,
        schema=existing.schema or incoming.schema,
        folder=existing.folder or incoming.folder,
        definition=definition,
        description=existing.description or incoming.description,
        tags=merged_tags,
        columns=merged_cols,
        metadata=merged_meta,
    )


def _merge_edge(existing: Edge, incoming: Edge) -> Edge:
    return Edge(
        source=existing.source,
        target=existing.target,
        kind=existing.kind,
        column_lineage=merge_column_mappings(existing.column_lineage, incoming.column_lineage),
    )


@dataclass(slots=True)
class DataFlowGraph:
    nodes: list[Node] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)
    dialect: Dialect = Dialect.ANSI
    source: str = ""
    warnings: list[str] = field(default_factory=list)
    stats: GraphStats = field(default_factory=GraphStats)
    version: str = "2.1"

    def node_map(self) -> dict[str, Node]:
        return {node.id: node for node in self.nodes}

    def merge(self, other: DataFlowGraph) -> DataFlowGraph:
        from .graph import compute_stats

        merged_nodes: dict[str, Node] = {n.id: n for n in self.nodes}
        for node in other.nodes:
            if node.id in merged_nodes:
                merged_nodes[node.id] = _merge_node(merged_nodes[node.id], node)
            else:
                merged_nodes[node.id] = node

        edge_set: dict[tuple[str, str, EdgeKind], Edge] = {
            (e.source, e.target, e.kind): e for e in self.edges if e.source != e.target
        }
        for edge in other.edges:
            if edge.source == edge.target:
                continue
            key = (edge.source, edge.target, edge.kind)
            if key in edge_set:
                edge_set[key] = _merge_edge(edge_set[key], edge)
            else:
                edge_set[key] = edge

        warnings = list(dict.fromkeys([*self.warnings, *other.warnings]))
        combined = DataFlowGraph(
            nodes=sorted(merged_nodes.values(), key=lambda n: n.id),
            edges=sorted(edge_set.values(), key=lambda e: (e.source, e.target, str(e.kind))),
            dialect=self.dialect if self.dialect != Dialect.AUTO else other.dialect,
            source=self.source or other.source,
            warnings=warnings,
            version="2.1",
        )
        combined.stats = compute_stats(combined)
        return combined

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "source": self.source,
            "dialect": str(self.dialect),
            "nodes": [n.to_dict() for n in self.nodes],
            "edges": [e.to_dict() for e in self.edges],
            "warnings": list(self.warnings),
            "stats": self.stats.to_dict(),
        }

    def to_json(self, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DataFlowGraph:
        raw_dialect = str(data.get("dialect", Dialect.ANSI))
        try:
            dialect = Dialect(raw_dialect)
        except ValueError:
            dialect = Dialect.ANSI
        nodes = [Node.from_dict(n) for n in data.get("nodes") or []]
        edges = [Edge.from_dict(e) for e in data.get("edges") or []]
        stats = GraphStats.from_dict(data.get("stats") or {})
        raw_ver = str(data.get("version") or "2.1")
        version = raw_ver if raw_ver in {"2.0", "2.1"} else "2.1"
        graph = cls(
            version=version,
            source=str(data.get("source") or ""),
            dialect=dialect,
            nodes=nodes,
            edges=edges,
            warnings=[str(w) for w in data.get("warnings") or []],
            stats=stats,
        )
        if not data.get("stats"):
            from .graph import compute_stats

            graph.stats = compute_stats(graph)
        return graph
