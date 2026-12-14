from __future__ import annotations

import html
import json
import re
from importlib import resources

from .graph import drop_order
from .models import DataFlowGraph, Dialect, EdgeKind, NodeType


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
    resolved_title = title or (graph.source.split("/")[-1] if graph.source else "DataFlow")
    resolved_theme = theme if theme in {"auto", "light", "dark"} else "auto"
    graph_dict = graph.to_dict()
    graph_json = _safe_json_for_script(json.dumps(graph_dict))
    focus_json = _safe_json_for_script(json.dumps(focus or []))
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

    return (
        template_text.replace("__DATAFLOW_PAYLOAD__", payload_json)
        .replace("__TITLE__", html.escape(resolved_title))
        .replace("__THEME__", resolved_theme)
        .replace("__FOCUS_JSON__", focus_json)
        .replace("__GRAPH_JSON__", graph_json)
    )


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
        elif node.type in {NodeType.CTE, NodeType.WRAPPER}:
            lines.append(f'  {mid}{{{{"{safe_label}"}}}}')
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
        f"-- Requested targets: {', '.join(targets)}",
    ]
    if cycle_groups:
        cycle_desc = "; ".join(" -> ".join(c) for c in cycle_groups)
        lines.append(
            f"-- WARNING: Dependency cycles detected ({cycle_desc}). Review order manually."
        )

    if not ordered_nodes:
        lines.append("-- No matching droppable objects found.")
        return "\n".join(lines)

    cascade_suffix = (
        " CASCADE" if cascade and resolved_dialect not in {Dialect.MYSQL, Dialect.TSQL} else ""
    )
    for node in ordered_nodes:
        if node.type == NodeType.DBT_MODEL:
            mat = str(node.metadata.get("materialized") or "").strip().lower()
            if mat == "ephemeral":
                continue
            if mat in {"table", "incremental"}:
                obj_kw = "TABLE"
            elif mat == "materialized_view" and resolved_dialect != Dialect.SNOWFLAKE:
                obj_kw = "MATERIALIZED VIEW"
            elif mat == "dynamic_table":
                obj_kw = "DYNAMIC TABLE"
            else:
                obj_kw = "VIEW"
        elif node.type == NodeType.MATERIALIZED_VIEW and resolved_dialect != Dialect.SNOWFLAKE:
            obj_kw = "MATERIALIZED VIEW"
        elif node.type == NodeType.WRAPPER:
            obj_kw = "WRAPPER"
        elif node.type in {NodeType.VIEW, NodeType.BASE_VIEW}:
            obj_kw = "VIEW"
        else:
            obj_kw = "TABLE"
        lines.append(f"DROP {obj_kw} IF EXISTS {node.full_name}{cascade_suffix};")

    return "\n".join(lines)
