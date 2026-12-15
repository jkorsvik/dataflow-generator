from __future__ import annotations

import argparse
import json
import sys
import webbrowser
from collections.abc import Sequence
from pathlib import Path

from . import __version__
from .exporters import generate_drop_script, render_html, render_mermaid, structure_only_graph
from .graph import (
    ancestors,
    apply_main_db,
    descendants,
    focused_subgraph,
    resolve_drop_targets,
    resolve_node_ids,
    trace_column_lineage,
    without_orphans,
)
from .models import DataFlowGraph, Dialect
from .parsers import parse

DIALECT_CHOICES = [d.value for d in Dialect]
SUBCOMMANDS = {"build", "inspect", "lineage", "columns", "drop-script"}


def _default_output_path(input_arg: str, fmt: str) -> Path:
    src = Path(input_arg)
    stem = src.stem if src.is_file() else (src.name or "dataflow")
    ext = {"html": ".html", "json": ".json", "mermaid": ".mmd"}[fmt]
    return Path.cwd() / f"{stem}_dataflow{ext}"


def _write_output(source: str, output: Path, content: str) -> None:
    if output.exists() and output.samefile(source):
        raise ValueError("Choose a different output file to keep your input intact.")
    output.write_text(content, encoding="utf-8")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dataflow",
        description="Analyze and visualize data lineage for SQL, Denodo VQL, and dbt.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # build
    p_build = sub.add_parser(
        "build", help="Generate lineage visualization (HTML, JSON, or Mermaid)."
    )
    p_build.add_argument(
        "input", nargs="?", help="SQL/VQL/dbt file, dbt project directory, or manifest.json."
    )
    p_build.add_argument(
        "-m", "--metadata", dest="legacy_metadata", help="Legacy alias for input path."
    )
    p_build.add_argument("-o", "--output", help="Output file or directory path.")
    p_build.add_argument(
        "--dialect", choices=DIALECT_CHOICES, default="auto", help="Force SQL/VQL/dbt dialect."
    )
    p_build.add_argument(
        "--format",
        choices=["html", "json", "mermaid"],
        default="html",
        help="Output format (default: html).",
    )
    p_build.add_argument(
        "--structure-only",
        action="store_true",
        help="Omit SQL, source paths and descriptive metadata. Names and links remain visible.",
    )
    p_build.add_argument(
        "--focus", nargs="+", dest="focus_nodes", help="Focus lineage on specified node(s)."
    )
    p_build.add_argument("--depth", type=int, default=None, help="Max traversal depth for --focus.")
    p_build.add_argument(
        "--no-ancestors", action="store_true", help="Exclude upstream ancestors when focusing."
    )
    p_build.add_argument(
        "--no-descendants", action="store_true", help="Exclude downstream dependents when focusing."
    )
    p_build.add_argument(
        "--no-orphans", action="store_true", help="Exclude disconnected orphan nodes."
    )
    p_build.add_argument(
        "--main-db", help="Highlight external databases relative to main database."
    )
    p_build.add_argument(
        "--theme", choices=["auto", "light", "dark"], default="auto", help="HTML viewer theme."
    )
    p_build.add_argument(
        "--direction",
        choices=["LR", "TB", "RL", "BT"],
        default="LR",
        help="Mermaid graph direction.",
    )
    p_build.add_argument(
        "--open", dest="auto_open", action="store_true", help="Open generated HTML in browser."
    )

    # inspect
    p_inspect = sub.add_parser(
        "inspect", help="Print schema/dialect summary, roots, leaves, and cycles."
    )
    p_inspect.add_argument("input", help="SQL/VQL/dbt file or directory.")
    p_inspect.add_argument("--dialect", choices=DIALECT_CHOICES, default="auto")
    p_inspect.add_argument(
        "--json", dest="as_json", action="store_true", help="Emit DataFlowGraph JSON."
    )

    # lineage
    p_lin = sub.add_parser("lineage", help="Show upstream/downstream lineage for a node.")
    p_lin.add_argument("input", help="SQL/VQL/dbt file or directory.")
    p_lin.add_argument("node", help="Target node ID, full_name, or label.")
    p_lin.add_argument("--dialect", choices=DIALECT_CHOICES, default="auto")
    p_lin.add_argument("--upstream", action="store_true", help="Show only upstream ancestors.")
    p_lin.add_argument("--downstream", action="store_true", help="Show only downstream dependents.")
    p_lin.add_argument("--depth", type=int, default=None, help="Max traversal depth.")
    p_lin.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output.")

    # columns
    p_cols = sub.add_parser(
        "columns", help="List node columns or trace column-level lineage upstream and downstream."
    )
    p_cols.add_argument("input", help="SQL/VQL/dbt file or directory.")
    p_cols.add_argument("node", help="Target node ID, full_name, or label.")
    p_cols.add_argument("column", nargs="?", help="Optional column name to trace lineage for.")
    p_cols.add_argument("--dialect", choices=DIALECT_CHOICES, default="auto")
    p_cols.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output.")

    # drop-script
    p_drop = sub.add_parser("drop-script", help="Generate safe reverse-topological DROP script.")
    p_drop.add_argument("input", help="SQL/VQL/dbt file or directory.")
    p_drop.add_argument("nodes", nargs="+", help="Target node(s) to drop.")
    p_drop.add_argument("--dialect", choices=DIALECT_CHOICES, default="auto")
    p_drop.add_argument("--cascade", action="store_true", help="Append CASCADE where supported.")
    scope = p_drop.add_mutually_exclusive_group()
    scope.add_argument(
        "--include-dependents",
        action="store_true",
        help="Also emit statements for downstream objects.",
    )
    scope.add_argument(
        "--no-dependents",
        action="store_false",
        dest="include_dependents",
        help="Drop only the named target(s) without dependents.",
    )
    p_drop.set_defaults(include_dependents=False)
    p_drop.add_argument("-o", "--output", help="Write DROP script to file instead of stdout.")

    return parser


def _normalize_argv(argv: Sequence[str]) -> list[str]:
    args = list(argv)
    if not args:
        return ["--help"]
    first = args[0]
    if first in {"-h", "--help", "--version"} or first in SUBCOMMANDS:
        return args
    if first.startswith("-"):
        # Support legacy `-m path ...`
        return ["build", *args]
    return ["build", *args]


def _run_build(ns: argparse.Namespace) -> int:
    input_path = ns.input or ns.legacy_metadata
    if not input_path:
        print("Error: input file or directory is required.", file=sys.stderr)
        return 2

    graph: DataFlowGraph = parse(input_path, dialect=ns.dialect)
    if ns.main_db:
        graph = apply_main_db(graph, ns.main_db)

    focus_ids: list[str] | None = None
    if ns.focus_nodes:
        resolved, _ = resolve_node_ids(graph, ns.focus_nodes)
        focus_ids = resolved
        graph = focused_subgraph(
            graph,
            ns.focus_nodes,
            include_ancestors=not ns.no_ancestors,
            include_descendants=not ns.no_descendants,
            max_depth=ns.depth,
        )

    if ns.no_orphans:
        graph = without_orphans(graph)

    if ns.structure_only:
        graph = structure_only_graph(graph)

    if ns.format == "json":
        content = graph.to_json(indent=2)
    elif ns.format == "mermaid":
        content = render_mermaid(graph, direction=ns.direction)
    else:
        content = render_html(graph, theme=ns.theme, focus=focus_ids)

    if ns.output == "-":
        print(content)
        return 0

    out_path = Path(ns.output) if ns.output else _default_output_path(input_path, ns.format)
    if out_path.is_dir() or (ns.output and str(ns.output).endswith(("/", "\\"))):
        out_path.mkdir(parents=True, exist_ok=True)
        out_path = out_path / _default_output_path(input_path, ns.format).name
    else:
        out_path.parent.mkdir(parents=True, exist_ok=True)

    _write_output(input_path, out_path, content)
    print(
        f"Generated {ns.format.upper()} ({graph.stats.node_count} nodes, {graph.stats.edge_count} edges) -> {out_path.resolve()}"
    )

    if ns.auto_open and ns.format == "html":
        webbrowser.open(out_path.resolve().as_uri())
    return 0


def _run_inspect(ns: argparse.Namespace) -> int:
    graph = parse(ns.input, dialect=ns.dialect)
    if ns.as_json:
        print(graph.to_json(indent=2))
        return 0

    print(f"Source:   {graph.source or ns.input}")
    print(f"Dialect:  {graph.dialect}")
    print(f"Nodes:    {graph.stats.node_count}")
    print(f"Edges:    {graph.stats.edge_count}")
    if graph.stats.databases:
        dbs = ", ".join(f"{k} ({v})" for k, v in graph.stats.databases.items())
        print(f"Databases:{' '}{dbs}")
    if graph.stats.types:
        types = ", ".join(f"{k} ({v})" for k, v in graph.stats.types.items())
        print(f"Types:    {types}")
    print(
        f"Roots:    {len(graph.stats.roots)} | Leaves: {len(graph.stats.leaves)} | Orphans: {len(graph.stats.orphans)}"
    )
    if graph.stats.cycles:
        print(f"Cycles:   {len(graph.stats.cycles)} -> {graph.stats.cycles}")
    if graph.warnings:
        print(f"Warnings: {len(graph.warnings)}")
        for w in graph.warnings:
            print(f"  - {w}")
    return 0


def _run_lineage(ns: argparse.Namespace) -> int:
    graph = parse(ns.input, dialect=ns.dialect)
    resolved, missing = resolve_node_ids(graph, [ns.node])
    if missing or not resolved:
        print(f"Error: node '{ns.node}' not found.", file=sys.stderr)
        return 1
    target_id = resolved[0]
    show_up = ns.upstream or not ns.downstream
    show_down = ns.downstream or not ns.upstream

    up_ids = sorted(ancestors(graph, target_id, max_depth=ns.depth)) if show_up else []
    down_ids = sorted(descendants(graph, target_id, max_depth=ns.depth)) if show_down else []

    if ns.as_json:
        print(json.dumps({"node": target_id, "upstream": up_ids, "downstream": down_ids}, indent=2))
        return 0

    print(f"Target: {target_id}")
    if show_up:
        print(f"Upstream ({len(up_ids)}): {', '.join(up_ids) if up_ids else '(none)'}")
    if show_down:
        print(f"Downstream ({len(down_ids)}): {', '.join(down_ids) if down_ids else '(none)'}")
    return 0


def _run_columns(ns: argparse.Namespace) -> int:
    graph = parse(ns.input, dialect=ns.dialect)
    resolved, missing = resolve_node_ids(graph, [ns.node])
    if missing or not resolved:
        print(f"Error: node '{ns.node}' not found.", file=sys.stderr)
        return 1
    target_id = resolved[0]
    node = graph.node_map()[target_id]

    if ns.column:
        trace = trace_column_lineage(graph, target_id, ns.column)
        if ns.as_json:
            print(json.dumps(trace, indent=2))
            return 0
        print(f"Column Lineage: {target_id}.{ns.column}")
        if not trace["edges"]:
            print("  (no column-level mappings recorded)")
        else:
            for e in trace["edges"]:
                print(
                    f"  {e['source']}.{e['source_column']} --[{e['transform']}]--> {e['target']}.{e['target_column']}"
                )
        return 0

    if ns.as_json:
        print(
            json.dumps(
                {"node": target_id, "columns": [c.to_dict() for c in node.columns]},
                indent=2,
            )
        )
        return 0

    print(f"Columns for {target_id} ({len(node.columns)}):")
    if not node.columns:
        print("  (none)")
    for c in node.columns:
        flags = "/".join(p for p, ok in (("PK", c.is_pk), ("FK", c.is_fk)) if ok)
        suffix = f" [{flags}]" if flags else ""
        dtype = f": {c.data_type}" if c.data_type else ""
        print(f"  - {c.name}{dtype}{suffix}")
    return 0


def _run_drop_script(ns: argparse.Namespace) -> int:
    graph = parse(ns.input, dialect=ns.dialect)
    resolved, missing = resolve_drop_targets(graph, ns.nodes)
    if missing:
        print(f"Warning: unresolved target(s): {', '.join(missing)}", file=sys.stderr)
    if not resolved:
        return 1
    out_dialect = None if ns.dialect == "auto" else ns.dialect
    script = generate_drop_script(
        graph,
        resolved,
        cascade=ns.cascade,
        include_dependents=ns.include_dependents,
        dialect=out_dialect,
    )
    if ns.output and ns.output != "-":
        out_path = Path(ns.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        _write_output(ns.input, out_path, script + "\n")
        print(f"Wrote DROP script -> {out_path.resolve()}")
    else:
        print(script)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    normalized = _normalize_argv(sys.argv[1:] if argv is None else argv)
    ns = parser.parse_args(normalized)
    try:
        if ns.command == "build":
            return _run_build(ns)
        if ns.command == "inspect":
            return _run_inspect(ns)
        if ns.command == "lineage":
            return _run_lineage(ns)
        if ns.command == "columns":
            return _run_columns(ns)
        if ns.command == "drop-script":
            return _run_drop_script(ns)
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
