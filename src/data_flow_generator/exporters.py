from __future__ import annotations

import html
import json
import re
from dataclasses import replace
from importlib import resources

from .graph import compute_stats, drop_order
from .models import ColumnInfo, DataFlowGraph, Dialect, Edge, EdgeKind, Node, NodeType


def structure_only_graph(graph: DataFlowGraph) -> DataFlowGraph:
    """Keep named objects, typed columns and links without SQL or descriptive metadata.

    Identifiers and type names remain visible. This does not anonymize the graph.
    """
    # An unaliased heading can contain a whole calculation. Redact both ends
    # of each mapping without changing a same-named field on an unrelated table.
    renamed: dict[tuple[str, str], str] = {}
    for node in graph.nodes:
        reserved = {c.name.lower() for c in node.columns}
        number = 0
        for col in node.columns:
            if col.is_expression_name:
                number += 1
                while f"expression_{number}" in reserved:
                    number += 1
                renamed[node.id, col.name.lower()] = f"expression_{number}"

    def heading(node_id: str, name: str) -> str:
        return renamed.get((node_id, name.lower()), name)

    result = DataFlowGraph(
        source="DataFlow (structure only)",
        version=graph.version,
        dialect=graph.dialect,
        warnings=["Parser warnings were omitted. Some dependencies may be missing."]
        if graph.warnings
        else [],
        nodes=[
            Node(
                id=n.id,
                label=n.label,
                full_name=n.full_name,
                type=n.type,
                database=n.database,
                schema=n.schema,
                columns=[
                    ColumnInfo(heading(n.id, c.name), c.data_type, c.is_pk, c.is_fk)
                    for c in n.columns
                ],
            )
            for n in graph.nodes
        ],
        edges=[
            Edge(
                e.source,
                e.target,
                e.kind,
                [
                    replace(
                        m,
                        source_column=heading(e.source, m.source_column),
                        target_column=heading(e.target, m.target_column),
                    )
                    for m in e.column_lineage
                ],
            )
            for e in graph.edges
        ],
    )
    result.stats = compute_stats(result)
    return result


def _safe_json_for_script(payload: str) -> str:
    """Escape '<' as \\u003c so embedded JSON cannot prematurely close <script> tags."""
    return payload.replace("<", "\\u003c")


def render_html(
    graph: DataFlowGraph,
    *,
    title: str | None = None,
    theme: str = "auto",
    focus: list[str] | None = None,
) -> str:
    """Render a completely self-contained offline HTML viewer for `graph`."""
    template_text = (
        resources.files("data_flow_generator")
        .joinpath("templates/viewer.html")
        .read_text(encoding="utf-8")
    )
    resolved_title = (title or "").strip() or re.split(r"[/\\]", graph.source)[-1] or "DataFlow"
    resolved_theme = theme if theme in {"auto", "light", "dark"} else "auto"
    graph_dict = graph.to_dict()
    payload_json = _safe_json_for_script(
        json.dumps(
            {
                "title": resolved_title,
                "theme": resolved_theme,
                "focus": focus or [],
                "graph": graph_dict,
            }
        )
    )

    # SQL and titles can contain marker names. Only substitute in the original template.
    markers = {"__TITLE__": html.escape(resolved_title), "__DATAFLOW_PAYLOAD__": payload_json}
    return re.sub(r"__TITLE__|__DATAFLOW_PAYLOAD__", lambda m: markers[m[0]], template_text)


def _mermaid_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]", "_", raw)
    return f"n_{cleaned}"


def render_mermaid(graph: DataFlowGraph, *, direction: str = "LR") -> str:
    """Render a DataFlowGraph as a Mermaid flowchart."""
    dir_norm = direction.upper()
    if dir_norm not in {"LR", "RL", "TB", "TD", "BT"}:
        dir_norm = "LR"

    lines: list[str] = [f"flowchart {dir_norm}"]
    for node in graph.nodes:
        safe_label = node.label.replace('"', "'")
        mid = _mermaid_id(node.id)
        if node.type in {
            NodeType.TABLE,
            NodeType.DBT_SEED,
            NodeType.BASE_VIEW,
            NodeType.DATASOURCE,
        }:
            lines.append(f'  {mid}[("{safe_label}")]')
        elif node.type in {NodeType.DYNAMIC_TABLE, NodeType.DBT_EXPOSURE, NodeType.DBT_METRIC}:
            lines.append(f'  {mid}(["{safe_label}"])')
        elif node.type in {
            NodeType.FUNCTION,
            NodeType.PROCEDURE,
            NodeType.TASK,
            NodeType.MATERIALIZED_VIEW,
            NodeType.DBT_SNAPSHOT,
            NodeType.DBT_SEMANTIC_MODEL,
        }:
            lines.append(f'  {mid}[["{safe_label}"]]')
        elif node.type in {NodeType.CTE, NodeType.WRAPPER, NodeType.STREAM, NodeType.STAGE}:
            lines.append(f'  {mid}{{{{"{safe_label}"}}}}')
        elif node.type in {NodeType.DBT_ANALYSIS, NodeType.DBT_SAVED_QUERY}:
            lines.append(f'  {mid}("{safe_label}")')
        else:
            lines.append(f'  {mid}["{safe_label}"]')

    for edge in graph.edges:
        src = _mermaid_id(edge.source)
        tgt = _mermaid_id(edge.target)
        if edge.kind == EdgeKind.FOREIGN_KEY:
            lines.append(f"  {src} -. fk .-> {tgt}")
        elif edge.kind == EdgeKind.IMPLEMENTATION:
            lines.append(f"  {src} -. impl .-> {tgt}")
        elif edge.kind == EdgeKind.WRAPPER_SOURCE:
            lines.append(f"  {src} -. wrapper .-> {tgt}")
        elif edge.kind == EdgeKind.ASSOCIATION:
            lines.append(f"  {src} <-- assoc --> {tgt}")
        elif edge.kind == EdgeKind.DBT_SOURCE:
            lines.append(f"  {src} -. source .-> {tgt}")
        else:
            lines.append(f"  {src} --> {tgt}")

    return "\n".join(lines)


_NON_DROPPABLE_NODE_TYPES = frozenset(
    {
        NodeType.CTE,
        NodeType.DBT_EXPOSURE,
        NodeType.DBT_METRIC,
        NodeType.DBT_SEMANTIC_MODEL,
        NodeType.DBT_ANALYSIS,
        NodeType.DBT_SAVED_QUERY,
        NodeType.DATASOURCE,
        NodeType.EXTERNAL,
        NodeType.UNKNOWN,
    }
)


def _drop_object_keyword(node_type: NodeType, mat: str, dialect: Dialect) -> str | None:
    if node_type in _NON_DROPPABLE_NODE_TYPES:
        return None
    if node_type == NodeType.DYNAMIC_TABLE or mat in {
        "dynamic_table",
        "streaming_table",
        "summary",
    }:
        if mat == "streaming_table":
            return "STREAMING TABLE"
        if dialect == Dialect.DENODO and mat == "summary":
            return "SUMMARY"
        return "DYNAMIC TABLE"
    if mat == "materialized_view" or node_type == NodeType.MATERIALIZED_VIEW:
        return "MATERIALIZED VIEW"
    if mat == "external_table":
        return "EXTERNAL TABLE"
    if mat == "foreign_table":
        return "FOREIGN TABLE"
    if dialect == Dialect.DENODO and mat == "interface_view":
        return "INTERFACE VIEW"
    if dialect == Dialect.DENODO and mat == "materialized_table":
        return "MATERIALIZED TABLE"
    if dialect == Dialect.DENODO and mat == "remote_table":
        return "REMOTE TABLE"
    if node_type == NodeType.FUNCTION:
        return "MACRO" if mat == "macro" else "FUNCTION"
    if node_type == NodeType.PROCEDURE:
        return "PROCEDURE"
    if node_type == NodeType.STREAM:
        return "STREAM"
    if node_type == NodeType.TASK:
        return "TASK"
    if node_type == NodeType.STAGE:
        return "STAGE"
    if node_type == NodeType.WRAPPER:
        return "WRAPPER"
    if node_type in {NodeType.VIEW, NodeType.BASE_VIEW} or mat in {
        "view",
        "temp_view",
        "secure_view",
    }:
        return "VIEW"
    if node_type == NodeType.DBT_MODEL:
        if mat in {"table", "incremental", "microbatch"}:
            return "TABLE"
        if mat == "materialized_view":
            return "MATERIALIZED VIEW"
        if mat == "dynamic_table":
            return "DYNAMIC TABLE"
        if mat == "streaming_table":
            return "STREAMING TABLE"
        return "VIEW"
    if node_type in {NodeType.TABLE, NodeType.DBT_SEED, NodeType.DBT_SNAPSHOT}:
        return "TABLE"
    return None


def _drop_name(name: str, dialect: Dialect) -> str | None:
    """Only emit known identifier forms. Never treat imported names as SQL."""
    parts = []
    for part in name.split("."):
        if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", part):
            parts.append(part)
        elif not re.fullmatch(r"[\w@#$ -]+", part) or part != part.strip() or "--" in part:
            return None
        elif dialect in {Dialect.MYSQL, Dialect.SPARK, Dialect.BIGQUERY}:
            parts.append(f"`{part}`")
        elif dialect == Dialect.TSQL:
            parts.append(f"[{part}]")
        elif dialect in {Dialect.AUTO, Dialect.DBT}:
            return None
        else:
            parts.append(f'"{part}"')
    return ".".join(parts)


def _comment(text: str) -> str:
    return " ".join(text.split()).replace("\0", "")


def generate_drop_script(
    graph: DataFlowGraph,
    targets: list[str],
    *,
    cascade: bool = False,
    include_dependents: bool = True,
    dialect: Dialect | str | None = None,
) -> str:
    """Generate a safe reverse-topological SQL DROP script for `targets` and downstream dependents."""
    ordered_nodes, cycle_groups = drop_order(graph, targets, include_dependents=include_dependents)
    resolved_dialect = (
        Dialect(dialect.lower()) if isinstance(dialect, str) else (dialect or graph.dialect)
    )

    lines: list[str] = [
        f"-- DataFlow DROP script ({resolved_dialect}) — reverse topological order",
        f"-- Requested targets: {_comment(', '.join(targets))}",
    ]
    if cycle_groups:
        cycle_desc = "; ".join(" -> ".join(c) for c in cycle_groups)
        lines.append(
            f"-- WARNING: Dependency cycles detected ({_comment(cycle_desc)}). Review order manually."
        )

    if not ordered_nodes:
        lines.append("-- No matching droppable objects found.")
        return "\n".join(lines)

    cascade_suffix = (
        " CASCADE"
        if cascade and resolved_dialect in {Dialect.POSTGRES, Dialect.REDSHIFT, Dialect.DUCKDB}
        else ""
    )
    for node in ordered_nodes:
        mat = str(node.metadata.get("materialized") or "").strip().lower()
        if mat == "ephemeral":
            continue
        obj_kw = _drop_object_keyword(node.type, mat, resolved_dialect)
        if obj_kw is None:
            lines.append(
                f"-- Skipped non-physical or unresolved object: {_comment(node.full_name)}"
            )
            continue
        name = _drop_name(node.full_name, resolved_dialect)
        if name is None:
            lines.append(f"-- Skipped identifier requiring manual review: {_comment(node.id)}")
            continue
        lines.append(f"DROP {obj_kw} IF EXISTS {name}{cascade_suffix};")

    return "\n".join(lines)
