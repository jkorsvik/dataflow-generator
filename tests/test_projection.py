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


@pytest.mark.parametrize("dialect", ["postgres", "denodo", "dbt", "manifest"])
def test_unexpanded_stars_forward_only_fields_named_by_consumer(dialect: str) -> None:
    query = (
        "WITH p AS (SELECT * FROM orders), t AS (SELECT * FROM p) SELECT amount - tax AS net FROM t"
    )
    if dialect == "dbt":
        model = query.replace("FROM orders", "FROM {{ ref('orders') }}")
        graph, target = parse_dbt_sql(model, "answer.sql"), "model.answer"
    elif dialect == "manifest":
        graph = parse_dbt_manifest(
            {
                "nodes": {
                    "model.shop.orders": {"resource_type": "model", "name": "orders"},
                    "model.shop.answer": {
                        "resource_type": "model",
                        "name": "answer",
                        "raw_code": query.replace("FROM orders", "FROM {{ ref('orders') }}"),
                        "depends_on": {"nodes": ["model.shop.orders"]},
                    },
                }
            }
        )
        target = "model.shop.answer"
    else:
        target = "answer"
        graph = parse_sql("CREATE VIEW answer AS " + query, dialect=dialect)
    _assert_output(graph, target, {"orders"}, {"net": "orders.amount orders.tax"})
    for node in graph.nodes:
        if "::cte::" in node.id:
            assert {c.name for c in node.columns} == {"amount", "tax"}


@pytest.mark.parametrize("dialect", ["postgres", "denodo"])
def test_wildcard_uses_later_declarations_across_files(tmp_path: Path, dialect: str) -> None:
    (tmp_path / "a.sql").write_text(
        "CREATE VIEW answer AS SELECT * FROM intermediate;", encoding="utf-8"
    )
    (tmp_path / "b.sql").write_text(
        "CREATE VIEW intermediate AS SELECT * FROM orders;", encoding="utf-8"
    )
    (tmp_path / "c.sql").write_text(
        "CREATE TABLE orders (id INT PRIMARY KEY, amount INT);", encoding="utf-8"
    )
    graph = parse_directory(tmp_path, dialect=dialect)
    assert not graph.warnings
    columns = graph.node_map()["answer"].columns
    assert [(c.name, c.data_type.lower(), c.is_pk) for c in columns] == [
        ("id", "int", False),
        ("amount", "int", False),
    ]
    assert set(map(tuple, trace_column_lineage(graph, "answer", "amount")["nodes"])) == {
        ("answer", "amount"),
        ("intermediate", "amount"),
        ("orders", "amount"),
    }


@pytest.mark.parametrize(
    ("dialect", "query"),
    [
        ("postgres", "SELECT * FROM orders JOIN backlog ON orders.id=backlog.key_id"),
        ("bigquery", "SELECT * EXCEPT (tax) FROM orders"),
        ("postgres", "SELECT * FROM orders UNION ALL SELECT * FROM backlog"),
    ],
)
def test_unknown_star_does_not_guess_sources_or_excluded_fields(dialect: str, query: str) -> None:
    graph = parse_sql(
        f"CREATE VIEW answer AS WITH p AS ({query}) SELECT tax FROM p", dialect=dialect
    )
    assert any("expand *" in w for w in graph.warnings)
    assert not any(e.column_lineage for e in graph.edges if e.source in {"orders", "backlog"})


def test_compiled_manifest_binds_source_identifier_and_model_alias() -> None:
    data = {
        "metadata": {"adapter_type": "duckdb", "project_name": "shop"},
        "sources": {
            "source.shop.store.orders": {
                "name": "orders",
                "identifier": "receipts",
                "source_name": "store",
                "database": "catalog",
                "schema": "main",
                "resource_type": "source",
                "columns": {k: {"name": k} for k in ("id", "gross_cents", "discount_cents")},
            }
        },
        "nodes": {
            "model.shop.stg_orders": {
                "name": "stg_orders",
                "alias": "sales_fact",
                "schema": "finance",
                "database": "catalog",
                "resource_type": "model",
                "depends_on": {"nodes": ["source.shop.store.orders"]},
                "raw_code": "select {{ net_value('gross_cents','discount_cents') }} as net_sales from {{ source('store','orders') }}",
                "compiled_code": 'with src as (select * from "catalog"."main"."receipts") '
                "select round((gross_cents - discount_cents) / 100.0, 2) as net_sales from src",
            },
            "model.shop.finance": {
                "name": "finance",
                "resource_type": "model",
                "depends_on": {"nodes": ["model.shop.stg_orders"]},
                "compiled_sql": 'select sum(net_sales) as total_sales from "catalog"."finance"."sales_fact"',
            },
        },
    }
    graph = parse_dbt_manifest(data)
    assert not graph.warnings
    trace = trace_column_lineage(graph, "model.shop.finance", "total_sales")
    assert set(map(tuple, trace["nodes"])) == {
        ("model.shop.finance", "total_sales"),
        ("model.shop.stg_orders", "net_sales"),
        ("source.shop.store.orders", "gross_cents"),
        ("source.shop.store.orders", "discount_cents"),
    }
    assert {edge["transform"] for edge in trace["edges"]} == {"expression", "aggregation"}


def test_compiled_manifest_does_not_guess_between_identically_named_relations() -> None:
    nodes = {
        f"model.shop.{schema}": {
            "resource_type": "model",
            "name": schema,
            "schema": schema,
            "alias": "orders",
        }
        for schema in ("west", "east")
    }
    target = "model.shop.answer"
    nodes[target] = {
        "resource_type": "model",
        "name": "answer",
        "depends_on": {"nodes": list(nodes)},
        "compiled_code": "SELECT tax FROM orders",
    }
    graph = parse_dbt_manifest({"nodes": nodes})
    assert len(graph.edges) == 2 and all(not e.column_lineage for e in graph.edges)
    assert any("uniquely bind" in w for w in graph.warnings)
    nodes[target]["compiled_code"] = "SELECT tax FROM east.orders"
    graph = parse_dbt_manifest({"nodes": nodes})
    assert not graph.warnings
    assert {e.source for e in graph.edges if e.column_lineage} == {"model.shop.east"}


@pytest.mark.parametrize("compiled", [False, True])
def test_dbt_manifest_handles_partial_docs_and_reverse_dependency_order(compiled: bool) -> None:
    first, second, last = ("model.shop." + k for k in ("orders", "clean", "report"))

    def model(name: str, dep: str, query: str) -> dict:
        return {
            "name": name,
            "resource_type": "model",
            "depends_on": {"nodes": [dep]},
            "raw_code": query + " FROM {{ ref('" + dep.split(".")[-1] + "') }}",
            "compiled_code": (query + " FROM " + dep.split(".")[-1]) if compiled else None,
        }

    graph = parse_dbt_manifest(
        {
            "nodes": {
                last: model("report", second, "SELECT *"),
                second: model("clean", first, "SELECT amount AS price"),
                first: {
                    "name": "orders",
                    "resource_type": "model",
                    "columns": {"id": {"name": "id"}},
                },
            }
        }
    )
    assert [c.name for c in graph.node_map()[last].columns] == ["price"]
    assert set(map(tuple, trace_column_lineage(graph, last, "price")["nodes"])) == {
        (last, "price"),
        (second, "price"),
        (first, "amount"),
    }


@pytest.mark.parametrize(
    "dialect", [d.value for d in SQLGLOT_DIALECT_MAP] + ["denodo", "dbt", "manifest"]
)
def test_anonymous_aggregates_occupy_distinct_output_slots(dialect: str) -> None:
    graph, target = _parse(
        dialect,
        "SELECT COUNT(*), SUM(o.amount), MIN(o.amount), MAX(o.amount), AVG(o.amount), "
        "COUNT(*) AS rows_seen FROM orders o",
    )
    columns = graph.node_map()[target].columns
    assert len(columns) == len({c.name.lower() for c in columns}) == 6
    assert all(c.is_expression_name for c in columns[:5])
    assert columns[5].name == "rows_seen" and not columns[5].is_expression_name
    # A row count depends on the table, without inventing an input column.
    _assert_output(
        graph,
        target,
        {"orders"},
        {c.name: "orders.amount" if 1 <= i <= 4 else "" for i, c in enumerate(columns)},
    )
    assert not graph.warnings


def test_duckdb_implicit_labels_keep_both_values_and_order() -> None:
    graph = parse_sql(
        DDL + "SELECT (amount), count(*), sum(amount), round(amount / tax, 2), "
        "cast(amount AS decimal(15,4))/cast(tax AS decimal(15,4))*100, "
        "substring(code,1,30) FROM orders CROSS JOIN (SELECT 'ABC' AS code) q GROUP BY ALL",
        dialect="duckdb",
    )
    _assert_output(
        graph,
        "query::1",
        {"orders"},
        {
            "amount": "orders.amount",
            "count_star()": "",
            "sum(amount)": "orders.amount",
            "round((amount / tax), 2)": "orders.amount orders.tax",
            "((CAST(amount AS DECIMAL(15, 4)) / CAST(tax AS DECIMAL(15, 4))) * 100)": "orders.amount orders.tax",
            '"substring"(code, 1, 30)': "",
        },
    )


def test_implicit_aggregate_name_can_be_read_in_a_later_statement() -> None:
    graph = parse_sql(
        DDL + "CREATE VIEW totals AS SELECT SUM(amount) FROM orders;"
        'SELECT "sum(amount)" AS paid FROM totals;',
        dialect="duckdb",
    )
    _assert_output(
        graph, "query::1", {"orders", "totals"}, {"paid": "orders.amount totals.sum(amount)"}
    )
    assert not graph.node_map()["query::1"].columns[0].is_expression_name


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "denodo"])
def test_duplicate_outputs_are_kept_separate_from_later_aliases(dialect: str) -> None:
    graph, target = _parse(
        dialect,
        "SELECT o.tax, b.tax, o.amount AS tax_1 FROM orders o JOIN backlog b ON o.id=b.key_id",
    )
    _assert_output(
        graph,
        target,
        {"orders", "backlog"},
        {"tax": "orders.tax", "tax_2": "backlog.tax", "tax_1": "orders.amount"},
    )
    assert any("Repeated output at position 2" in message for message in graph.warnings)


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "denodo"])
def test_label_fallback_keeps_sensitive_literals_out_of_names(dialect: str) -> None:
    graph, target = _parse(
        dialect, "SELECT 'private value', amount AS expression_1, 0 AS flag FROM orders"
    )
    _assert_output(
        graph,
        target,
        {"orders"},
        {"expression_1_1": "", "expression_1": "orders.amount", "flag": ""},
    )
    assert any("Unnamed output at position 1" in message for message in graph.warnings)


def test_explicit_output_names_override_formula_labels() -> None:
    graph = parse_sql(
        DDL
        + "CREATE VIEW totals (gross, net) AS SELECT SUM(amount), SUM(amount - tax) FROM orders;"
        "INSERT INTO totals (gross, net) SELECT amount, amount - tax FROM orders;",
        dialect="duckdb",
    )
    _assert_output(
        graph,
        "totals",
        {"orders"},
        {"gross": "orders.amount", "net": "orders.amount orders.tax"},
    )
    assert not any(c.is_expression_name for c in graph.node_map()["totals"].columns)
