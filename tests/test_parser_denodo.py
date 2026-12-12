from __future__ import annotations

import pytest

from data_flow_generator.models import Dialect, EdgeKind, InvalidSQLError, NodeType
from data_flow_generator.parsers import parse_denodo


def _edge_pairs(graph) -> set[tuple[str, str]]:
    return {(e.source, e.target) for e in graph.edges}


def test_denodo_simple_view_and_data_load_query() -> None:
    vql = """
    CREATE OR REPLACE VIEW db1.simple_view AS
    SELECT * FROM db2.source_table;

    CREATE OR REPLACE TABLE db1.target_table
    DATA_LOAD_QUERY = '
        SELECT * FROM db2.source_table
        JOIN db3.another_table ON source_table.id = another_table.id;
    ';
    """
    graph = parse_denodo(vql)
    assert graph.dialect == Dialect.DENODO
    nodes = graph.node_map()
    assert nodes["db1.simple_view"].type == NodeType.VIEW
    assert nodes["db1.simple_view"].database == "db1"
    assert nodes["db2.source_table"].type == NodeType.TABLE
    assert nodes["db1.target_table"].type == NodeType.TABLE
    pairs = _edge_pairs(graph)
    assert ("db2.source_table", "db1.simple_view") in pairs
    assert ("db2.source_table", "db1.target_table") in pairs
    assert ("db3.another_table", "db1.target_table") in pairs
    assert graph.stats.databases == {"db1": 2, "db2": 1, "db3": 1}


def test_denodo_ctes_and_nested_ctes_no_shortcut_edges() -> None:
    vql = """
    CREATE OR REPLACE VIEW db1.complex_view AS
    WITH base AS (
        SELECT * FROM db2.table1
        JOIN db3.table2 ON table1.id = table2.id
    ),
    derived AS (
        SELECT * FROM base
        WHERE EXISTS (SELECT 1 FROM db4.table3)
    )
    SELECT * FROM derived
    JOIN db1.table4 ON derived.id = table4.id;
    """
    graph = parse_denodo(vql)
    nodes = graph.node_map()
    base_id = "db1.complex_view::cte::base"
    derived_id = "db1.complex_view::cte::derived"
    assert nodes[base_id].type == NodeType.CTE
    assert nodes[derived_id].type == NodeType.CTE

    pairs = _edge_pairs(graph)
    assert ("db2.table1", base_id) in pairs
    assert ("db3.table2", base_id) in pairs
    assert (base_id, derived_id) in pairs
    assert ("db4.table3", derived_id) in pairs
    assert (derived_id, "db1.complex_view") in pairs
    assert ("db1.table4", "db1.complex_view") in pairs
    # Base tables inside CTEs must NOT connect directly to the final view
    assert ("db2.table1", "db1.complex_view") not in pairs
    assert ("db3.table2", "db1.complex_view") not in pairs
    assert ("db4.table3", "db1.complex_view") not in pairs


def test_denodo_nested_with_inside_cte() -> None:
    vql = """
    CREATE OR REPLACE VIEW db1.nested_cte_view AS
    WITH outer_cte AS (
        WITH inner_cte AS (
            SELECT * FROM db2.source_table
        )
        SELECT * FROM inner_cte
    )
    SELECT * FROM outer_cte;
    """
    graph = parse_denodo(vql)
    nodes = graph.node_map()
    outer_id = "db1.nested_cte_view::cte::outer_cte"
    inner_id = f"{outer_id}::cte::inner_cte"
    assert nodes[outer_id].type == NodeType.CTE
    assert nodes[inner_id].type == NodeType.CTE
    pairs = _edge_pairs(graph)
    assert ("db2.source_table", inner_id) in pairs
    assert (inner_id, outer_id) in pairs
    assert (outer_id, "db1.nested_cte_view") in pairs


def test_denodo_real_world_vql_sql_union_and_searchmethod() -> None:
    vql = r"""
    CREATE OR REPLACE TABLE iv_site_org_bax_pm I18N no (
        run_id:text (sourcetypeid = '12', sourcetypesize = '255')
    )
    FOLDER = '/02_integration/transaction_segmentation'
    ADD SEARCHMETHOD iv_site_org_bax_pm(
        I18N no
        CONSTRAINTS (ADD run_id (any) OPT ANY)
        OUTPUTLIST (run_id)
        WRAPPER (jdbc iv_site_org_bax_pm)
    )
    DATA_LOAD_QUERY = '
    SELECT bs.year_month
    FROM i_bv_business_site_bax_pm AS bs
    RIGHT JOIN i_bv_merchants_bax_pm_corrected mc ON bs.id = mc.id
    LEFT JOIN (SELECT org FROM v_organizations) org ON true
    LEFT JOIN (SELECT sub FROM v_suborganizations) suborg ON true
    WHERE bs.year_month = ''201901''
    ';

    CREATE OR REPLACE VIEW u_site_org_consolidated
    FOLDER = '/02_integration/transaction_segmentation'
    DESCRIPTION = 'A union view; source>>manual_ext<<source'
    AS
    SELECT run_id FROM iv_site_org_bax_pm
    SQL UNION
    SELECT run_id FROM iv_site_org_visa_no;

    CREATE OR REPLACE VIEW v_address_register_all FOLDER = '/01_base_layer/internal/address' AS
    WITH union_registers AS (
        SELECT * FROM i_bv_address_register_kartverket
        SQL UNION
        SELECT * FROM i_bv_address_register_no
    )
    SELECT * FROM union_registers
    USING PARAMETERS(year_month : text) CONTEXT ('formatted' = 'yes');
    """
    graph = parse_denodo(vql)
    nodes = graph.node_map()
    assert nodes["iv_site_org_bax_pm"].type == NodeType.TABLE
    assert nodes["iv_site_org_bax_pm"].folder == "/02_integration/transaction_segmentation"
    assert nodes["u_site_org_consolidated"].type == NodeType.VIEW
    assert "union view" in nodes["u_site_org_consolidated"].description

    pairs = _edge_pairs(graph)
    assert ("i_bv_business_site_bax_pm", "iv_site_org_bax_pm") in pairs
    assert ("i_bv_merchants_bax_pm_corrected", "iv_site_org_bax_pm") in pairs
    assert ("v_organizations", "iv_site_org_bax_pm") in pairs
    assert ("v_suborganizations", "iv_site_org_bax_pm") in pairs
    assert ("iv_site_org_bax_pm", "u_site_org_consolidated") in pairs
    assert ("iv_site_org_visa_no", "u_site_org_consolidated") in pairs
    assert (
        "i_bv_address_register_kartverket",
        "v_address_register_all::cte::union_registers",
    ) in pairs
    assert ("i_bv_address_register_no", "v_address_register_all::cte::union_registers") in pairs
    assert ("v_address_register_all::cte::union_registers", "v_address_register_all") in pairs
    assert any(
        e.source == "manual_ext"
        and e.target == "u_site_org_consolidated"
        and e.kind == EdgeKind.DESCRIPTION
        for e in graph.edges
    )


def test_denodo_interface_view_set_implementation_and_flatten() -> None:
    vql = """
    CREATE OR REPLACE INTERFACE VIEW db1.i_customer_view (id:long)
    SET IMPLEMENTATION db1.v_customer_impl;

    CREATE OR REPLACE VIEW db1.v_customer_impl AS
    SELECT * FROM FLATTEN db2.t_customer_json;
    """
    graph = parse_denodo(vql)
    assert any(
        e.source == "db1.v_customer_impl"
        and e.target == "db1.i_customer_view"
        and e.kind == EdgeKind.IMPLEMENTATION
        for e in graph.edges
    )
    assert ("db2.t_customer_json", "db1.v_customer_impl") in _edge_pairs(graph)


def test_denodo_invalid_sql_raises() -> None:
    with pytest.raises(InvalidSQLError):
        parse_denodo("")
    with pytest.raises(InvalidSQLError):
        parse_denodo("This is not SQL or VQL at all")
