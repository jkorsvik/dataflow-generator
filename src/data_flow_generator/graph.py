from __future__ import annotations

from collections import defaultdict, deque
from heapq import heapify, heappop, heappush
from typing import Any

from .models import DataFlowGraph, Edge, GraphStats, Node, NodeType

NON_DROPPABLE_DEFAULT_TYPES = frozenset(
    {
        NodeType.CTE,
        NodeType.DBT_EXPOSURE,
        NodeType.DBT_METRIC,
        NodeType.DBT_SEMANTIC_MODEL,
        NodeType.DBT_ANALYSIS,
        NodeType.DBT_SAVED_QUERY,
        NodeType.DATASOURCE,
    }
)


def _adjacency(graph: DataFlowGraph) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Return (downstream_adj, upstream_adj) restricted to nodes present in graph."""
    node_ids = {n.id for n in graph.nodes}
    downstream: dict[str, set[str]] = {nid: set() for nid in node_ids}
    upstream: dict[str, set[str]] = {nid: set() for nid in node_ids}
    for edge in graph.edges:
        if edge.source in node_ids and edge.target in node_ids and edge.source != edge.target:
            downstream[edge.source].add(edge.target)
            upstream[edge.target].add(edge.source)
    return downstream, upstream


def find_cycles(graph: DataFlowGraph) -> list[list[str]]:
    """Return sorted, non-trivial strongly connected components."""
    return _cycle_groups(*_adjacency(graph))


def _cycle_groups(
    downstream: dict[str, set[str]], upstream: dict[str, set[str]]
) -> list[list[str]]:
    """Iterative Kosaraju traversal using the graph's two existing directions.

    Each frame retains its remaining neighbors so a long chain never consumes
    the Python call stack. Only the final components need sorting.
    """
    seen: set[str] = set()
    finished: list[str] = []
    for start in downstream:
        if start in seen:
            continue
        seen.add(start)
        frames = [(start, iter(downstream[start]))]
        while frames:
            node, neighbors = frames[-1]
            neighbor = next(neighbors, None)
            if neighbor is None:
                finished.append(node)
                frames.pop()
            elif neighbor not in seen:
                seen.add(neighbor)
                frames.append((neighbor, iter(downstream[neighbor])))

    seen.clear()
    cycles: list[list[str]] = []
    for start in reversed(finished):
        if start in seen:
            continue
        seen.add(start)
        pending = [start]
        component: list[str] = []
        while pending:
            node = pending.pop()
            component.append(node)
            for source in upstream[node]:
                if source not in seen:
                    seen.add(source)
                    pending.append(source)
        if len(component) > 1:
            cycles.append(sorted(component))

    return sorted(cycles)


def compute_stats(graph: DataFlowGraph) -> GraphStats:
    """Compute structural statistics for a DataFlowGraph."""
    downstream, upstream = _adjacency(graph)
    databases: dict[str, int] = {}
    types: dict[str, int] = {}
    roots: list[str] = []
    leaves: list[str] = []
    orphans: list[str] = []

    for node in sorted(graph.nodes, key=lambda n: n.id):
        type_key = str(node.type)
        types[type_key] = types.get(type_key, 0) + 1
        if node.database and node.type != NodeType.CTE:
            databases[node.database] = databases.get(node.database, 0) + 1

        in_deg = len(upstream.get(node.id, ()))
        out_deg = len(downstream.get(node.id, ()))
        if in_deg == 0 and out_deg == 0:
            orphans.append(node.id)
        elif in_deg == 0:
            roots.append(node.id)
        elif out_deg == 0:
            leaves.append(node.id)

    valid_ids = {n.id for n in graph.nodes}
    valid_edge_count = sum(
        1
        for e in graph.edges
        if e.source in valid_ids and e.target in valid_ids and e.source != e.target
    )

    return GraphStats(
        node_count=len(graph.nodes),
        edge_count=valid_edge_count,
        databases=dict(sorted(databases.items())),
        types=dict(sorted(types.items())),
        roots=roots,
        leaves=leaves,
        orphans=orphans,
        cycles=_cycle_groups(downstream, upstream),
    )


def resolve_node_ids(graph: DataFlowGraph, queries: list[str]) -> tuple[list[str], list[str]]:
    """Resolve user-provided node identifiers against id, full_name, or label.

    Returns (resolved_ids, unresolved_queries).
    """
    nodes = graph.nodes
    by_id = {n.id: n.id for n in nodes}
    by_id_ci = {n.id.lower(): n.id for n in nodes}
    by_full = defaultdict(list)
    by_full_ci = defaultdict(list)
    by_label = defaultdict(list)
    by_label_ci = defaultdict(list)

    for n in nodes:
        by_full[n.full_name].append(n.id)
        by_full_ci[n.full_name.lower()].append(n.id)
        by_label[n.label].append(n.id)
        by_label_ci[n.label.lower()].append(n.id)

    resolved: list[str] = []
    seen: set[str] = set()
    missing: list[str] = []

    for q in queries:
        matches: list[str] = []
        if q in by_id:
            matches = [by_id[q]]
        elif q.lower() in by_id_ci:
            matches = [by_id_ci[q.lower()]]
        elif q in by_full:
            matches = by_full[q]
        elif q.lower() in by_full_ci:
            matches = by_full_ci[q.lower()]
        elif q in by_label:
            matches = by_label[q]
        elif q.lower() in by_label_ci:
            matches = by_label_ci[q.lower()]

        if not matches:
            missing.append(q)
        else:
            for m in matches:
                if m not in seen:
                    seen.add(m)
                    resolved.append(m)

    return resolved, missing


def _bfs(adj: dict[str, set[str]], start: str, max_depth: int | None) -> set[str]:
    visited: set[str] = set()
    queue: deque[tuple[str, int]] = deque([(start, 0)])
    while queue:
        current, depth = queue.popleft()
        if max_depth is not None and depth >= max_depth:
            continue
        for nxt in adj.get(current, ()):
            if nxt not in visited and nxt != start:
                visited.add(nxt)
                queue.append((nxt, depth + 1))
    return visited


def ancestors(graph: DataFlowGraph, node_id: str, max_depth: int | None = None) -> set[str]:
    """Return upstream ancestor node IDs of `node_id`."""
    _, upstream = _adjacency(graph)
    if node_id not in upstream:
        return set()
    return _bfs(upstream, node_id, max_depth)


def descendants(graph: DataFlowGraph, node_id: str, max_depth: int | None = None) -> set[str]:
    """Return downstream dependent node IDs of `node_id`."""
    downstream, _ = _adjacency(graph)
    if node_id not in downstream:
        return set()
    return _bfs(downstream, node_id, max_depth)


def paths_between(graph: DataFlowGraph, start_id: str, end_id: str) -> tuple[set[str], list[Edge]]:
    """Return (node_ids, edges) lying on any directed path from `start_id` to `end_id`."""
    node_ids = {n.id for n in graph.nodes}
    if start_id not in node_ids or end_id not in node_ids:
        return set(), []
    if start_id == end_id:
        return {start_id}, []
    forward = {start_id} | descendants(graph, start_id)
    if end_id not in forward:
        return set(), []
    backward = {end_id} | ancestors(graph, end_id)
    on_path = forward & backward
    edges = [
        e
        for e in graph.edges
        if e.source in on_path and e.target in on_path and e.source != e.target
    ]
    return on_path, edges


def trace_column_lineage(graph: DataFlowGraph, node_id: str, column_name: str) -> dict[str, Any]:
    """Trace upstream and downstream column-level lineage starting from (node_id, column_name)."""
    resolved, missing = resolve_node_ids(graph, [node_id])
    if missing or not resolved or not column_name.strip():
        return {"origin": [node_id, column_name], "nodes": [], "edges": []}

    root_id = resolved[0]
    node_map = graph.node_map()
    root_node = node_map.get(root_id)
    col_lower = column_name.strip().lower()
    canonical_col = column_name.strip()
    if root_node:
        for col in root_node.columns:
            if col.name.lower() == col_lower:
                canonical_col = col.name
                break

    def _canonical_node_col(nid: str, cname: str) -> str:
        nd = node_map.get(nid)
        if nd:
            low = cname.lower()
            for col in nd.columns:
                if col.name.lower() == low:
                    return col.name
        return cname

    # Index column-level edges cleanly
    down_adj: dict[tuple[str, str], list[tuple[str, str, str, str]]] = defaultdict(list)
    up_adj: dict[tuple[str, str], list[tuple[str, str, str, str]]] = defaultdict(list)
    for edge in graph.edges:
        for mapping in edge.column_lineage:
            src_col = _canonical_node_col(edge.source, mapping.source_column)
            tgt_col = _canonical_node_col(edge.target, mapping.target_column)
            down_adj[(edge.source, src_col.lower())].append(
                (edge.target, tgt_col, src_col, mapping.transform)
            )
            up_adj[(edge.target, tgt_col.lower())].append(
                (edge.source, src_col, tgt_col, mapping.transform)
            )

    visited_nodes: dict[tuple[str, str], tuple[str, str]] = {
        (root_id, col_lower): (root_id, canonical_col)
    }
    traced_edges: dict[tuple[str, str, str, str, str], dict[str, str]] = {}

    # Upstream BFS
    up_q: deque[tuple[str, str]] = deque([(root_id, canonical_col)])
    seen_up: set[tuple[str, str]] = {(root_id, col_lower)}
    while up_q:
        cur_id, cur_col = up_q.popleft()
        for src_id, src_col, tgt_col, tx in up_adj.get((cur_id, cur_col.lower()), ()):
            ek = (src_id, src_col.lower(), cur_id, tgt_col.lower(), tx)
            traced_edges[ek] = {
                "source": src_id,
                "source_column": src_col,
                "target": cur_id,
                "target_column": tgt_col,
                "transform": tx,
            }
            nk = (src_id, src_col.lower())
            visited_nodes[nk] = (src_id, src_col)
            if nk not in seen_up:
                seen_up.add(nk)
                up_q.append((src_id, src_col))

    # Downstream BFS
    down_q: deque[tuple[str, str]] = deque([(root_id, canonical_col)])
    seen_down: set[tuple[str, str]] = {(root_id, col_lower)}
    while down_q:
        cur_id, cur_col = down_q.popleft()
        for tgt_id, tgt_col, src_col, tx in down_adj.get((cur_id, cur_col.lower()), ()):
            ek = (cur_id, src_col.lower(), tgt_id, tgt_col.lower(), tx)
            traced_edges[ek] = {
                "source": cur_id,
                "source_column": src_col,
                "target": tgt_id,
                "target_column": tgt_col,
                "transform": tx,
            }
            nk = (tgt_id, tgt_col.lower())
            visited_nodes[nk] = (tgt_id, tgt_col)
            if nk not in seen_down:
                seen_down.add(nk)
                down_q.append((tgt_id, tgt_col))

    sorted_nodes = sorted(visited_nodes.values(), key=lambda x: (x[0], x[1]))
    sorted_edges = sorted(
        traced_edges.values(),
        key=lambda e: (e["source"], e["source_column"], e["target"], e["target_column"]),
    )
    return {
        "origin": [root_id, canonical_col],
        "nodes": [[nid, cname] for nid, cname in sorted_nodes],
        "edges": sorted_edges,
    }


def focused_subgraph(
    graph: DataFlowGraph,
    focus_nodes: list[str],
    *,
    include_ancestors: bool = True,
    include_descendants: bool = True,
    max_depth: int | None = None,
) -> DataFlowGraph:
    """Extract a subgraph containing resolved focus nodes and optional upstream/downstream lineage."""
    resolved, missing = resolve_node_ids(graph, focus_nodes)
    warnings = list(graph.warnings)
    if missing:
        warnings.append(f"Focus nodes not found: {', '.join(missing)}")

    if not resolved:
        empty = DataFlowGraph(
            nodes=[],
            edges=[],
            dialect=graph.dialect,
            source=graph.source,
            warnings=warnings,
            version=graph.version,
        )
        empty.stats = compute_stats(empty)
        return empty

    keep_ids: set[str] = set(resolved)
    for nid in resolved:
        if include_ancestors:
            keep_ids.update(ancestors(graph, nid, max_depth=max_depth))
        if include_descendants:
            keep_ids.update(descendants(graph, nid, max_depth=max_depth))

    nodes = [n for n in graph.nodes if n.id in keep_ids]
    edges = [e for e in graph.edges if e.source in keep_ids and e.target in keep_ids]
    result = DataFlowGraph(
        nodes=nodes,
        edges=edges,
        dialect=graph.dialect,
        source=graph.source,
        warnings=warnings,
        version=graph.version,
    )
    result.stats = compute_stats(result)
    return result


def without_orphans(graph: DataFlowGraph) -> DataFlowGraph:
    """Return a copy of the graph with edgeless (orphan) nodes removed."""
    connected: set[str] = set()
    for edge in graph.edges:
        if edge.source != edge.target:
            connected.add(edge.source)
            connected.add(edge.target)
    nodes = [n for n in graph.nodes if n.id in connected]
    edges = [e for e in graph.edges if e.source in connected and e.target in connected]
    result = DataFlowGraph(
        nodes=nodes,
        edges=edges,
        dialect=graph.dialect,
        source=graph.source,
        warnings=list(graph.warnings),
        version=graph.version,
    )
    result.stats = compute_stats(result)
    return result


def apply_main_db(graph: DataFlowGraph, main_db: str) -> DataFlowGraph:
    """Annotate database scope in node metadata and normalize display labels relative to `main_db`."""
    main_lower = main_db.strip().lower()
    updated_nodes: list[Node] = []
    for node in graph.nodes:
        meta = dict(node.metadata)
        db_lower = node.database.lower()
        label = node.label
        if node.type == NodeType.CTE:
            scope = "cte"
        elif db_lower == "data_market":
            scope = "datamarket"
            label = f"datamarket.{node.label}" if "." not in node.label else node.label
        elif db_lower and main_lower and db_lower != main_lower:
            scope = "external"
            if "." not in label and node.database:
                label = f"{node.database}.{label}"
        else:
            scope = "main"
        meta["db_scope"] = scope
        updated_nodes.append(
            Node(
                id=node.id,
                label=label,
                full_name=node.full_name,
                type=node.type,
                database=node.database,
                schema=node.schema,
                folder=node.folder,
                definition=node.definition,
                description=node.description,
                tags=list(node.tags),
                columns=list(node.columns),
                metadata=meta,
            )
        )

    result = DataFlowGraph(
        nodes=updated_nodes,
        edges=list(graph.edges),
        dialect=graph.dialect,
        source=graph.source,
        warnings=list(graph.warnings),
        version=graph.version,
    )
    result.stats = compute_stats(result)
    return result


def topological_order(
    graph: DataFlowGraph, subset: set[str] | None = None
) -> tuple[list[str], list[list[str]]]:
    """Compute upstream-to-downstream topological order using Kahn's algorithm.

    Returns (ordered_ids, cycle_groups). Nodes inside cycles are appended deterministically
    after acyclic nodes, and their SCCs are returned in `cycle_groups`.
    """
    node_ids = (
        {n.id for n in graph.nodes} if subset is None else (subset & {n.id for n in graph.nodes})
    )
    downstream: dict[str, set[str]] = {nid: set() for nid in node_ids}
    in_degree: dict[str, int] = {nid: 0 for nid in node_ids}

    for edge in graph.edges:
        if (
            edge.source in node_ids
            and edge.target in node_ids
            and edge.source != edge.target
            and edge.target not in downstream[edge.source]
        ):
            downstream[edge.source].add(edge.target)
            in_degree[edge.target] += 1

    queue = [nid for nid, deg in in_degree.items() if deg == 0]
    heapify(queue)
    order: list[str] = []

    while queue:
        current = heappop(queue)
        order.append(current)
        for nxt in downstream[current]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                heappush(queue, nxt)

    remaining = node_ids.difference(order)
    cycle_groups: list[list[str]] = []
    if remaining:
        sub = DataFlowGraph(
            nodes=[n for n in graph.nodes if n.id in remaining],
            edges=[e for e in graph.edges if e.source in remaining and e.target in remaining],
            dialect=graph.dialect,
        )
        cycle_groups = find_cycles(sub)
        order.extend(sorted(remaining))

    return order, cycle_groups


def resolve_drop_targets(graph: DataFlowGraph, targets: list[str]) -> tuple[list[str], list[str]]:
    """Never expand a shorthand target into multiple schemas by accident."""
    ids = set(graph.node_map())
    by_name: dict[str, set[str]] = defaultdict(set)
    labels: dict[str, set[str]] = defaultdict(set)
    for node in graph.nodes:
        by_name[node.id.lower()].add(node.id)
        by_name[node.full_name.lower()].add(node.id)
        labels[node.label.lower()].add(node.id)
    resolved = []
    missing = []
    for name in targets:
        if name in ids:
            resolved.append(name)
            continue
        matches = by_name[name.lower()] or labels[name.lower()]
        if not matches:
            missing.append(name)
        elif len(matches) > 1:
            raise ValueError(f"Ambiguous target {name}. Use an exact object ID.")
        else:
            resolved.extend(matches)
    return list(dict.fromkeys(resolved)), missing


def drop_order(
    graph: DataFlowGraph,
    targets: list[str],
    *,
    include_dependents: bool = True,
) -> tuple[list[Node], list[list[str]]]:
    """Return nodes ordered safely for DROP (downstream dependents BEFORE upstream targets)."""
    resolved, _ = resolve_drop_targets(graph, targets)
    if not resolved:
        return [], []

    # Keep CTEs and intermediate views in the ordering graph. Removing them
    # before sorting can put a table ahead of a view that depends on it.
    def reachable(adj: dict[str, set[str]]) -> set[str]:
        found = set(resolved)
        pending = list(resolved)
        while pending:
            for neighbor in adj[pending.pop()]:
                if neighbor not in found:
                    pending.append(neighbor)
                    found.add(neighbor)
        return found

    down, up = _adjacency(graph)
    path_ids = reachable(down)
    explicit_set = set(resolved)
    if not include_dependents:
        path_ids.intersection_update(reachable(up))
    node_map = graph.node_map()
    topo, cycle_groups = topological_order(graph, subset=path_ids)
    ordered_nodes = [
        node_map[nid]
        for nid in reversed(topo)
        if nid in explicit_set
        or (include_dependents and node_map[nid].type not in NON_DROPPABLE_DEFAULT_TYPES)
    ]
    return ordered_nodes, cycle_groups
