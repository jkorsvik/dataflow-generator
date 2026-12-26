from __future__ import annotations

import pytest

from data_flow_generator.models import Dialect, EdgeKind, InvalidSQLError, NodeType
from data_flow_generator.parsers import parse_sql


def _pairs(graph) -> set[tuple[str, str]]:
    return {(e.source, e.target) for e in graph.edges}


def test_postgres_create_table_schema_unwrap_and_foreign_keys() -> None:
    sql = """
    -- PostgreSQL database dump
    SET search_path = public;
    CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

    CREATE TABLE public.users (
        id INT PRIMARY KEY,
        email TEXT NOT NULL
    );

    CREATE TABLE public.orgs (
        id INT PRIMARY KEY,
        name TEXT NOT NULL
    );

    CREATE TABLE public.orders (
        id INT PRIMARY KEY,
        user_id INT REFERENCES public.users(id),
        org_id INT,
        FOREIGN KEY (org_id) REFERENCES public.orgs(id)
    );

    ALTER TABLE ONLY public.orders
        ADD CONSTRAINT fk_orders_billing FOREIGN KEY (org_id) REFERENCES public.billing(id);

    COPY public.users (id, email) FROM stdin;
    1	alice@example.com
    \\.
    """
    graph = parse_sql(sql, dialect=Dialect.POSTGRES)
    nodes = graph.node_map()
    assert nodes["public.users"].type == NodeType.TABLE
    assert nodes["public.orders"].type == NodeType.TABLE
    assert "ALTER TABLE" in (nodes["public.orders"].definition or "")
    assert "FOREIGN KEY" in (nodes["public.orders"].definition or "")

    fk_edges = {(e.source, e.target) for e in graph.edges if e.kind == EdgeKind.FOREIGN_KEY}
    assert ("public.users", "public.orders") in fk_edges
    assert ("public.orgs", "public.orders") in fk_edges
    assert ("public.billing", "public.orders") in fk_edges


def test_postgres_materialized_view_ctes_and_nested_subquery_with() -> None:
    sql = """
    CREATE MATERIALIZED VIEW analytics.mv_sales AS
    WITH base AS (
        SELECT * FROM public.orders
    ),
    agg AS (
        SELECT * FROM base
    )
    SELECT * FROM agg
    JOIN (
        WITH inner_u AS (SELECT id FROM public.users)
        SELECT * FROM inner_u
    ) u ON true;
    """
    graph = parse_sql(sql, dialect=Dialect.POSTGRES)
    nodes = graph.node_map()
    assert nodes["analytics.mv_sales"].type == NodeType.MATERIALIZED_VIEW

    base_id = "analytics.mv_sales::cte::base"
    agg_id = "analytics.mv_sales::cte::agg"
    inner_id = "analytics.mv_sales::cte::inner_u"
    pairs = _pairs(graph)
    assert ("public.orders", base_id) in pairs
    assert (base_id, agg_id) in pairs
    assert (agg_id, "analytics.mv_sales") in pairs
    assert ("public.users", inner_id) in pairs
    assert (inner_id, "analytics.mv_sales") in pairs
    # No ghost table or shortcut edge
    assert "inner_u" not in nodes
    assert ("public.orders", "analytics.mv_sales") not in pairs


def test_snowflake_dynamic_table_and_secure_view() -> None:
    sql = """
    CREATE OR REPLACE DYNAMIC TABLE prod.mart.dt_revenue AS
    SELECT * FROM prod.raw.payments;

    CREATE OR REPLACE SECURE VIEW prod.mart.v_revenue AS
    SELECT * FROM prod.mart.dt_revenue;
    """
    graph = parse_sql(sql, dialect=Dialect.SNOWFLAKE)
    nodes = graph.node_map()
    assert nodes["prod.mart.dt_revenue"].type == NodeType.DYNAMIC_TABLE
    assert nodes["prod.mart.dt_revenue"].metadata.get("materialized") == "dynamic_table"
    assert nodes["prod.mart.v_revenue"].type == NodeType.VIEW
    assert nodes["prod.mart.v_revenue"].metadata.get("materialized") == "secure_view"
    assert ("prod.raw.payments", "prod.mart.dt_revenue") in _pairs(graph)
    assert ("prod.mart.dt_revenue", "prod.mart.v_revenue") in _pairs(graph)


def test_tsql_go_batches_mysql_oracle_sqlite_bigquery_duckdb() -> None:
    tsql = """
    CREATE TABLE [dbo].[customers] (id INT IDENTITY(1,1));
    GO
    CREATE VIEW [dbo].[v_customers] AS SELECT * FROM [dbo].[customers];
    GO
    """
    g_tsql = parse_sql(tsql, dialect=Dialect.TSQL)
    assert ("dbo.customers", "dbo.v_customers") in _pairs(g_tsql)

    mysql = """
    CREATE TABLE raw_events (id INT AUTO_INCREMENT PRIMARY KEY) ENGINE=InnoDB;
    CREATE VIEW v_events AS SELECT * FROM raw_events;
    """
    g_mysql = parse_sql(mysql, dialect=Dialect.MYSQL)
    assert ("raw_events", "v_events") in _pairs(g_mysql)

    oracle = """
    CREATE OR REPLACE FORCE VIEW hr.v_emp AS
    SELECT * FROM hr.employees;
    /
    """
    g_ora = parse_sql(oracle, dialect=Dialect.ORACLE)
    assert ("hr.employees", "hr.v_emp") in _pairs(g_ora)

    sqlite = (
        "CREATE TABLE items (id INTEGER PRIMARY KEY); CREATE VIEW v_items AS SELECT * FROM items;"
    )
    assert ("items", "v_items") in _pairs(parse_sql(sqlite, dialect=Dialect.SQLITE))

    bq = "CREATE OR REPLACE VIEW proj.ds.v_out AS SELECT * FROM proj.ds.src_tbl;"
    assert ("proj.ds.src_tbl", "proj.ds.v_out") in _pairs(parse_sql(bq, dialect=Dialect.BIGQUERY))

    duck = "CREATE OR REPLACE TABLE summary AS SELECT * FROM raw_tbl;"
    assert ("raw_tbl", "summary") in _pairs(parse_sql(duck, dialect=Dialect.DUCKDB))


def test_insert_merge_and_comment_statements() -> None:
    sql = """
    CREATE TABLE staging (id INT);
    CREATE TABLE target (id INT);
    COMMENT ON TABLE target IS 'Final curated table';
    INSERT INTO target SELECT * FROM staging;
    MERGE INTO target USING delta_src ON target.id = delta_src.id WHEN MATCHED THEN UPDATE SET id = delta_src.id;
    """
    graph = parse_sql(sql, dialect=Dialect.POSTGRES)
    nodes = graph.node_map()
    assert nodes["target"].description == "Final curated table"
    pairs = _pairs(graph)
    assert ("staging", "target") in pairs
    assert ("delta_src", "target") in pairs


def test_sql_invalid_raises() -> None:
    with pytest.raises(InvalidSQLError):
        parse_sql("   ", dialect=Dialect.POSTGRES)
    with pytest.raises(InvalidSQLError):
        parse_sql("hello world no sql", dialect=Dialect.POSTGRES)


def test_preserves_source_ddl_without_crossing_statement_boundaries() -> None:
    create = "create view sale as\nselect 'a;b' AS tag, amount from raw_orders o"
    later = "-- preserve this comment, too\nCREATE VIEW result AS select * from sale"
    sql = f";{create};;\n{later}; -- trailing comment"
    nodes = parse_sql(sql, dialect=Dialect.POSTGRES).node_map()
    assert nodes["sale"].definition == create
    assert nodes["result"].definition == later


def test_preserves_snowflake_source_types_inside_ddl() -> None:
    ddl = "CREATE TABLE raw.events (ts TIMESTAMP_NTZ, amount NUMBER(14,2))"
    nodes = parse_sql(ddl + ";", dialect=Dialect.SNOWFLAKE).node_map()
    assert nodes["raw.events"].definition == ddl


@pytest.mark.parametrize(
    "dialect", [Dialect.POSTGRES, Dialect.DUCKDB, Dialect.SQLITE, Dialect.BIGQUERY]
)
def test_preserves_declared_scalar_types_and_lengths(dialect: Dialect) -> None:
    ddl = (
        "CREATE TABLE other (name VARCHAR(8));"
        "CREATE TABLE orders (id INT PRIMARY KEY, amount NUMERIC(12, 2) DEFAULT 10,"
        " region VARCHAR(50) NOT NULL, units DECIMAL (14, 3));"
    )
    nodes = parse_sql(ddl, dialect=dialect).node_map()
    assert [c.data_type for c in nodes["orders"].columns] == [
        "INT",
        "NUMERIC(12,2)",
        "VARCHAR(50)",
        "DECIMAL(14,3)",
    ]
    assert nodes["other"].columns[0].data_type == "VARCHAR(8)"


def test_declared_types_exclude_comments_and_preserve_complex_type_modifiers() -> None:
    ddl = (
        'CREATE TABLE t ("beløp" NUMERIC(12, 2) /* private */ DEFAULT 0,'
        " ids INTEGER[], stamp TIMESTAMP WITH TIME ZONE, code TEXT DEFAULT 'private');"
    )
    cols = parse_sql(ddl, dialect=Dialect.POSTGRES).node_map()["t"].columns
    assert cols[0].name == "beløp"
    assert cols[0].data_type.replace(" ", "") in {"NUMERIC(12,2)", "DECIMAL(12,2)"}
    assert cols[1].data_type.endswith("[]")
    assert "TZ" in cols[2].data_type or "WITH TIME ZONE" in cols[2].data_type
    assert all("private" not in column.data_type for column in cols)
