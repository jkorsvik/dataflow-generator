from __future__ import annotations

from data_flow_generator.graph import (
    ancestors,
    apply_main_db,
    compute_stats,
    descendants,
    drop_order,
    find_cycles,
    focused_subgraph,
    resolve_node_ids,
    topological_order,
    without_orphans,
)
from data_flow_generator.models import DataFlowGraph, Dialect, Edge, Node, NodeType


def _sample_graph() -> DataFlowGraph:
    nodes = [
        Node(
            id="raw.orders",
            label="orders",
            full_name="raw.orders",
            type=NodeType.TABLE,
            database="raw",
        ),
        Node(
            id="stg.v_orders",
            label="v_orders",
            full_name="stg.v_orders",
            type=NodeType.VIEW,
            database="stg",
            definition="CREATE VIEW stg.v_orders AS SELECT * FROM raw.orders",
        ),
        Node(
            id="mart.mv_rev",
            label="mv_rev",
            full_name="mart.mv_rev",
            type=NodeType.MATERIALIZED_VIEW,
            database="mart",
        ),
        Node(
            id="mart.orphan",
            label="orphan",
            full_name="mart.orphan",
            type=NodeType.TABLE,
            database="mart",
        ),
    ]
    edges = [
        Edge(source="raw.orders", target="stg.v_orders"),
        Edge(source="stg.v_orders", target="mart.mv_rev"),
    ]
    g = DataFlowGraph(nodes=nodes, edges=edges, dialect=Dialect.POSTGRES)
    g.stats = compute_stats(g)
    return g


def test_lineage_depth_and_focused_subgraph() -> None:
    g = _sample_graph()
    assert ancestors(g, "mart.mv_rev") == {"stg.v_orders", "raw.orders"}
    assert ancestors(g, "mart.mv_rev", max_depth=1) == {"stg.v_orders"}
    assert descendants(g, "raw.orders") == {"stg.v_orders", "mart.mv_rev"}
    assert descendants(g, "raw.orders", max_depth=1) == {"stg.v_orders"}

    sub = focused_subgraph(g, ["v_orders"], include_ancestors=True, include_descendants=False)
    sub_ids = {n.id for n in sub.nodes}
    assert sub_ids == {"raw.orders", "stg.v_orders"}
    # Definition must be preserved in focused subgraph
    assert sub.node_map()["stg.v_orders"].definition is not None


def test_drop_order_and_cycle_detection() -> None:
    g = _sample_graph()
    ordered, cycles = drop_order(g, ["raw.orders"])
    assert cycles == []
    # Downstream view/matview MUST be dropped before upstream table
    assert [n.id for n in ordered] == ["mart.mv_rev", "stg.v_orders", "raw.orders"]

    # Graph with a cycle
    cyclic = DataFlowGraph(
        nodes=[
            Node(id="a", label="a", full_name="a", type=NodeType.VIEW),
            Node(id="b", label="b", full_name="b", type=NodeType.VIEW),
            Node(id="c", label="c", full_name="c", type=NodeType.TABLE),
        ],
        edges=[
            Edge(source="c", target="a"),
            Edge(source="a", target="b"),
            Edge(source="b", target="a"),
        ],
    )
    assert find_cycles(cyclic) == [["a", "b"]]
    topo, topo_cycles = topological_order(cyclic)
    assert topo[0] == "c"
    assert topo_cycles == [["a", "b"]]


def test_without_orphans_apply_main_db_and_resolve() -> None:
    g = _sample_graph()
    assert g.stats.orphans == ["mart.orphan"]
    assert g.stats.roots == ["raw.orders"]
    assert g.stats.leaves == ["mart.mv_rev"]

    clean = without_orphans(g)
    assert "mart.orphan" not in clean.node_map()

    scoped = apply_main_db(g, "mart")
    s_map = scoped.node_map()
    assert s_map["mart.mv_rev"].metadata["db_scope"] == "main"
    assert s_map["raw.orders"].metadata["db_scope"] == "external"
    assert s_map["raw.orders"].label == "raw.orders"

    resolved, missing = resolve_node_ids(g, ["V_ORDERS", "nonexistent"])
    assert resolved == ["stg.v_orders"]
    assert missing == ["nonexistent"]


def test_deep_chain_and_disjoint_cycle_groups() -> None:
    ids = [f"n{i:05d}" for i in range(12_500)]
    graph = DataFlowGraph(
        nodes=[Node(n, n, n, NodeType.TABLE) for n in ids],
        edges=[Edge(a, b) for a, b in zip(ids, ids[1:], strict=False)],
    )
    assert compute_stats(graph).cycles == []
    graph.edges += [
        Edge(ids[3], ids[1]),
        Edge(ids[-1], ids[-2]),
        Edge(ids[1], ids[-1]),
        Edge(ids[0], ids[0]),
        Edge(ids[-1], "absent"),
    ]
    expected = [ids[1:4], ids[-2:]]
    assert find_cycles(graph) == compute_stats(graph).cycles == expected
