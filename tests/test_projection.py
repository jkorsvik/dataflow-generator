"""Check actual value provenance and reject invented fields, not just edge counts."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from data_flow_generator import ancestors, parse_directory, parse_sql, trace_column_lineage
from data_flow_generator.exporters import generate_drop_script
from data_flow_generator.models import DataFlowGraph
from data_flow_generator.parsers import parse_dbt_sql
from data_flow_generator.parsers.dbt import parse_dbt_manifest
from data_flow_generator.parsers.sql import SQLGLOT_DIALECT_MAP

SCHEMAS = {
    "orders": ("id", "amount", "tax"),
    "backlog": ("key_id", "balance", "tax"),
    "fees": ("order_id", "cost"),
}
DDL = "".join(
    f"CREATE TABLE {table} ({', '.join(col + ' INT' for col in columns)});\n"
    for table, columns in SCHEMAS.items()
)
TABLE = re.compile(r"\b(orders|fees|backlog)\b")


def _parse(dialect: str, query: str) -> tuple[DataFlowGraph, str]:
    if dialect not in ("dbt", "manifest"):
        return parse_sql(DDL + f"CREATE VIEW answer AS {query};", dialect=dialect), "answer"
    model = TABLE.sub(lambda match: "{{ ref('" + match[0] + "') }}", query)
    if dialect == "dbt":
        return parse_dbt_sql(model, "answer.sql"), "model.answer"

    target = "model.shop.answer"
    resources = {
        f"model.shop.{table}": {
            "name": table,
            "alias": table,
            "resource_type": "model",
            "columns": {col: {"name": col} for col in cols},
        }
        for table, cols in SCHEMAS.items()
    }
    resources[target] = {
        "name": "answer",
        "alias": "answer",
        "resource_type": "model",
        "raw_code": model,
        "compiled_code": query,
        "depends_on": {"nodes": [f"model.shop.{t}" for t in TABLE.findall(query)]},
    }
    return parse_dbt_manifest({"nodes": resources, "metadata": {"project_name": "shop"}}), target


def _assert_output(
    graph: DataFlowGraph, target: str, sources: set[str], expected: dict[str, str]
) -> None:
    """Compare every output and the full set of reachable base table columns."""

    def base(node: str) -> str:
        return node.split(".")[-1]

    assert [c.name for c in graph.node_map()[target].columns] == list(expected)
    upstream = {n for n in ancestors(graph, target) if "::cte::" not in n}
    assert {base(n) for n in upstream} == sources
    for edge in graph.edges:
        if edge.target == target:
            assert all(m.target_column in expected for m in edge.column_lineage)
    for name, origins in expected.items():
        trace = trace_column_lineage(graph, target, name)
        actual = {f"{base(node)}.{column}" for node, column in trace["nodes"] if node in upstream}
        assert actual == set(origins.split()), (name, graph.warnings)


@pytest.mark.parametrize(
    "dialect", [d.value for d in SQLGLOT_DIALECT_MAP] + ["denodo", "dbt", "manifest"]
)
@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (
            "SELECT p.total AS revenue FROM (SELECT id, amount + tax AS total FROM orders) p",
            {"revenue": "orders.amount orders.tax"},
        ),
        (
            "WITH p(a, b) AS (SELECT amount, tax FROM orders) SELECT a + b AS gross FROM p",
            {"gross": "orders.amount orders.tax"},
        ),
        (
            "SELECT id, amount FROM orders UNION ALL SELECT key_id AS amount, balance AS id FROM backlog",
            {"id": "orders.id backlog.key_id", "amount": "orders.amount backlog.balance"},
        ),
        (
            "SELECT t.revenue FROM (SELECT amount AS revenue FROM orders UNION ALL SELECT balance FROM backlog) t",
            {"revenue": "orders.amount backlog.balance"},
        ),
        (
            "SELECT amount FROM orders WHERE id IN (SELECT order_id FROM fees)",
            {"amount": "orders.amount"},
        ),
        (
            "SELECT o.id, (SELECT SUM(f.cost) FROM fees f WHERE f.order_id=o.id) AS total FROM orders o",
            {"id": "orders.id", "total": "fees.cost"},
        ),
        (
            "SELECT t.revenue AS twice FROM (SELECT amount AS revenue FROM orders) t WHERE EXISTS (SELECT order_id FROM fees)",
            {"twice": "orders.amount"},
        ),
        (
            "SELECT 0 AS flag, tax AS rate FROM orders UNION ALL SELECT 1, balance FROM backlog",
            {"flag": "", "rate": "orders.tax backlog.balance"},
        ),
        (
            "WITH prep AS (SELECT amount*2 AS doubled, tax FROM orders), ag AS (SELECT SUM(doubled+tax) AS gross FROM prep) SELECT gross AS total FROM ag",
            {"total": "orders.amount orders.tax"},
        ),
    ],
)
def test_projection_boundaries(dialect: str, query: str, expected: dict[str, str]) -> None:
    graph, target = _parse(dialect, query)
    _assert_output(graph, target, set(TABLE.findall(query)), expected)


@pytest.mark.parametrize(
    ("dialect", "query", "expected"),
    [
        (
            "bigquery",
            "SELECT * EXCEPT (tax) REPLACE (amount + tax AS amount) FROM orders",
            {"id": "orders.id", "amount": "orders.amount orders.tax"},
        ),
        (
            "snowflake",
            "SELECT * EXCLUDE (tax) RENAME (amount AS paid) FROM orders",
            {"id": "orders.id", "paid": "orders.amount"},
        ),
        (
            "duckdb",
            "SELECT id, amount FROM orders UNION ALL BY NAME SELECT balance AS amount, key_id AS id FROM backlog",
            {"id": "orders.id backlog.key_id", "amount": "orders.amount backlog.balance"},
        ),
        (
            "postgres",
            "SELECT amount FROM orders EXCEPT SELECT balance FROM backlog",
            {"amount": "orders.amount"},
        ),
        (
            "postgres",
            "SELECT amount FROM orders INTERSECT SELECT balance FROM backlog",
            {"amount": "orders.amount"},
        ),
        (
            "postgres",
            "SELECT t.paid FROM (SELECT 0, amount FROM orders) AS t(flag, paid)",
            {"paid": "orders.amount"},
        ),
        (
            "postgres",
            "SELECT o.id, x.total FROM orders o CROSS JOIN LATERAL (SELECT f.cost + o.tax AS total FROM fees f WHERE f.order_id=o.id) x",
            {"id": "orders.id", "total": "orders.tax fees.cost"},
        ),
        (
            "postgres",
            "SELECT tax FROM orders FULL JOIN backlog USING(tax)",
            {"tax": "orders.tax backlog.tax"},
        ),
        (
            "postgres",
            "SELECT o.id, SUM(o.amount) OVER (PARTITION BY o.tax ORDER BY o.id) AS total FROM orders o",
            {"id": "orders.id", "total": "orders.amount orders.tax orders.id"},
        ),
    ],
)
def test_dialect_syntax(dialect: str, query: str, expected: dict[str, str]) -> None:
    graph, target = _parse(dialect, query)
    _assert_output(graph, target, set(TABLE.findall(query)), expected)


@pytest.mark.parametrize(
    ("statement", "dialect", "expected"),
    [
        (
            "INSERT INTO answer(price, order_id) SELECT amount, id FROM orders",
            "postgres",
            {"order_id": "orders.id", "price": "orders.amount"},
        ),
        (
            "INSERT INTO answer SELECT id, amount - tax FROM orders",
            "postgres",
            {"order_id": "orders.id", "price": "orders.amount orders.tax"},
        ),
        (
            "WITH s AS (SELECT id, amount FROM orders) UPDATE answer SET price=s.amount FROM s WHERE answer.order_id=s.id",
            "postgres",
            {"order_id": "", "price": "orders.amount"},
        ),
        (
            "UPDATE answer SET price=(SELECT MAX(tax) FROM orders WHERE id=answer.order_id)",
            "postgres",
            {"order_id": "", "price": "orders.tax"},
        ),
        (
            "DELETE FROM answer USING orders WHERE answer.order_id=orders.id",
            "postgres",
            {"order_id": "", "price": ""},
        ),
        (
            "MERGE INTO answer t USING (SELECT id, amount+tax AS total FROM orders) s ON t.order_id=s.id "
            "WHEN MATCHED THEN UPDATE SET price=s.total WHEN NOT MATCHED THEN INSERT(order_id,price) VALUES(s.id,s.total)",
            "snowflake",
            {"order_id": "orders.id", "price": "orders.amount orders.tax"},
        ),
    ],
)
def test_write_targets(statement: str, dialect: str, expected: dict[str, str]) -> None:
    graph = parse_sql(
        DDL + "CREATE TABLE answer (order_id INT, price INT);" + statement + ";", dialect=dialect
    )
    _assert_output(graph, "answer", {"orders"}, expected)


@pytest.mark.parametrize("dialect", ["postgres", "denodo"])
def test_explicit_view_names_and_unnamed_expression(dialect: str) -> None:
    graph = parse_sql(
        DDL + "CREATE VIEW answer(flag, paid) AS SELECT 1, amount-tax FROM orders;", dialect=dialect
    )
    _assert_output(graph, "answer", {"orders"}, {"flag": "", "paid": "orders.amount orders.tax"})


@pytest.mark.parametrize("dialect", ["postgres", "denodo"])
def test_nested_cte_names_do_not_overwrite_each_other(dialect: str) -> None:
    query = (
        "WITH p AS (SELECT amount FROM orders) SELECT p.amount, q.fee FROM p CROSS JOIN "
        "(WITH p AS (SELECT cost AS fee FROM fees) SELECT fee FROM p) q"
    )
    graph, target = _parse(dialect, query)
    _assert_output(
        graph, target, {"orders", "fees"}, {"amount": "orders.amount", "fee": "fees.cost"}
    )
    assert len([n for n in graph.nodes if "::cte::p" in n.id]) == 2


def test_unsupported_or_ambiguous_mappings_warn() -> None:
    graph, target = _parse(
        "postgres", "SELECT tax FROM orders JOIN backlog ON orders.id=backlog.key_id"
    )
    _assert_output(graph, target, {"orders", "backlog"}, {"tax": ""})
    assert any("Ambiguous column tax" in w for w in graph.warnings)

    graph = parse_sql(
        DDL + "CREATE TABLE answer (price INT); INSERT INTO answer SELECT id,amount FROM orders;",
        dialect="postgres",
    )
    _assert_output(graph, "answer", {"orders"}, {"price": ""})
    assert any("width" in w for w in graph.warnings)

    graph = parse_sql("CREATE VIEW answer AS SELECT * FROM unknown_source;", dialect="postgres")
    _assert_output(graph, "answer", {"unknown_source"}, {})
    assert any("expand *" in w for w in graph.warnings)


@pytest.mark.parametrize(
    ("dialect", "schema", "query", "expected"),
    [
        (
            "bigquery",
            "events ARRAY<STRUCT<amount NUMERIC>>, address STRUCT<city STRING>",
            "SELECT ev.amount AS sales, t.address.city AS city FROM orders t CROSS JOIN UNNEST(t.events) AS ev",
            {"sales": "orders.events", "city": "orders.address"},
        ),
        (
            "snowflake",
            "items VARIANT",
            "SELECT i.value:sku AS product FROM orders t, LATERAL FLATTEN(input => t.items) AS i",
            {"product": "orders.items"},
        ),
        (
            "trino",
            "items ARRAY(INTEGER)",
            "SELECT i.value AS product FROM orders t CROSS JOIN UNNEST(t.items) AS i(value)",
            {"product": "orders.items"},
        ),
        (
            "postgres",
            "items INT[]",
            "SELECT i.sku AS product FROM orders t CROSS JOIN LATERAL UNNEST(t.items) AS i(sku)",
            {"product": "orders.items"},
        ),
    ],
)
def test_expanded_values(dialect: str, schema: str, query: str, expected: dict[str, str]) -> None:
    graph = parse_sql(
        f"CREATE TABLE orders ({schema}); CREATE VIEW answer AS {query};", dialect=dialect
    )
    _assert_output(graph, "answer", {"orders"}, expected)


def test_short_snowflake_star_preserves_original_sql() -> None:
    ddl = "CREATE VIEW answer AS SELECT * EXCLUDE tax RENAME amount AS paid FROM orders"
    graph = parse_sql(DDL + ddl + ";", dialect="snowflake")
    _assert_output(graph, "answer", {"orders"}, {"id": "orders.id", "paid": "orders.amount"})
    assert graph.node_map()["answer"].definition == ddl


@pytest.mark.parametrize("dialect", ["postgres", "snowflake", "denodo"])
def test_standalone_results_are_not_physical_objects(dialect: str) -> None:
    query = "WITH q AS (SELECT amount + tax AS total FROM orders) SELECT total FROM q"
    graph = parse_sql(query + "; SELECT cost AS price FROM fees;", dialect=dialect)
    _assert_output(graph, "query::1", {"orders"}, {"total": "orders.amount orders.tax"})
    _assert_output(graph, "query::2", {"fees"}, {"price": "fees.cost"})
    result = graph.node_map()["query::1"]
    assert result.metadata["query_result"] and result.label == "Query 1"
    assert result.definition and "SELECT" in result.definition
    script = generate_drop_script(graph, ["query::1", "query::2"])
    assert not any(line.startswith("DROP ") for line in script.splitlines())


def test_query_results_in_separate_files_have_distinct_ids(tmp_path: Path) -> None:
    for folder, sql in [("a", "SELECT amount FROM orders;"), ("b", "SELECT cost FROM fees;")]:
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "report.sql").write_text(sql, encoding="utf-8")
    graph = parse_directory(tmp_path, dialect="postgres")
    _assert_output(graph, "query::1", {"orders"}, {"amount": "orders.amount"})
    _assert_output(graph, "query::2", {"fees"}, {"cost": "fees.cost"})


def test_tsql_select_into_keeps_temp_and_persistent_table_separate() -> None:
    graph = parse_sql(
        "CREATE TABLE snapshot (other INT); SELECT id, amount AS net INTO #snapshot FROM orders;"
        "SELECT net FROM #snapshot;",
        dialect="tsql",
    )
    _assert_output(graph, "#snapshot", {"orders"}, {"id": "orders.id", "net": "orders.amount"})
    assert graph.node_map()["snapshot"].columns[0].name == "other"
    assert {e.source for e in graph.edges if e.target == "query::1"} == {"#snapshot"}
    script = generate_drop_script(graph, ["#snapshot"])
    assert "DROP TABLE IF EXISTS [#snapshot];" in script
    assert "DROP TABLE IF EXISTS snapshot;" not in script


def test_revenue_example_matches_sqlite() -> None:
    sample = Path(__file__).resolve().parents[1] / "examples" / "revenue_union.sql"
    sql = sample.read_text(encoding="utf-8")
    graph = parse_sql(sql, dialect="sqlite")
    # This example has a complete table dependency without projected columns.
    (refund_edge,) = (e for e in graph.edges if e.source == "refunds")
    assert refund_edge.target == "daily_revenue" and not refund_edge.column_lineage
    trace = trace_column_lineage(graph, "daily_revenue", "revenue")
    assert set(map(tuple, trace["nodes"])) == {
        ("current_orders", "gross_amount"),
        ("current_orders", "discount"),
        ("archived_orders", "subtotal"),
        ("all_sales", "net_amount"),
        ("daily_revenue", "revenue"),
    }
    # Execute only the bundled example and vary each real input independently.
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(sql)
        conn.executescript("""
          INSERT INTO current_orders VALUES (1, '2026-06-01', 120, 20);
          INSERT INTO archived_orders VALUES (2, '2026-06-01', 40);
        """)
        for change, total in [
            ("", 140),
            ("UPDATE current_orders SET gross_amount=125", 145),
            ("UPDATE current_orders SET discount=22", 143),
            ("UPDATE archived_orders SET subtotal=50", 153),
            ("INSERT INTO refunds VALUES (1, '2026-06-02')", 50),
        ]:
            if change:
                conn.execute(change)
            assert conn.execute("SELECT * FROM daily_revenue").fetchall() == [("2026-06-01", total)]
