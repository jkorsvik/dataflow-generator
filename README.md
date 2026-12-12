# DataFlow Generator

[![CI](https://img.shields.io/github/actions/workflow/status/jkorsvik/dataflow-generator/ci.yml?branch=main&label=CI)](https://github.com/jkorsvik/dataflow-generator/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-blue.svg)](https://www.python.org/)

A fast, zero-bloat table and column-level data lineage parser, CLI, and offline interactive HTML viewer (**Schema v2.1**) for **15 SQL dialects**, **Denodo VQL**, and **dbt** projects.

## Supported Inputs

- **SQL Dialects** (via `sqlglot[rs]` AST): PostgreSQL (including `pg_dump`), Snowflake, Redshift, BigQuery, DuckDB, Spark/Databricks, ClickHouse, Trino/Presto, MySQL, T-SQL / SQL Server, Oracle, SQLite, and ANSI SQL. Extracts tables, views, materialized views, CTEs, CTAS, `UPDATE`/`DELETE`/`MERGE`/`COPY INTO`, session `USE`/`SET search_path`, PK/FK constraints, column comments, and column-level lineage mappings (`direct`, `expression`, `aggregation`, `join_key`).
- **Denodo VQL**: Tokenizing recursive-descent VQL parser extracting 4-layer architectures (`DATASOURCE`, `WRAPPER`, `BASE VIEW`, `VIEW`, `INTERFACE VIEW`, `ASSOCIATION`), `DATA_LOAD_QUERY`, `SET IMPLEMENTATION`, `SQL UNION`, `FROM FLATTEN`, nested CTEs, comma-joins, `FOLDER`, `DESCRIPTION` `source>>...<<source` links, and column lineage.
- **dbt**: `target/manifest.json` (including Semantic Models & Metrics plus compiled SQL column lineage), full dbt project directories (`dbt_project.yml`, `models/`, CSV `seeds/` headers, `snapshots/`, YAML column schemas & exposures), and standalone `.sql` files with `{% set %}`, positional/keyword `{{ ref(...) }}`, `{{ source(...) }}`, `{{ config(...) }}`, and CTEs.

## Interactive Offline HTML Viewer

Every generated HTML diagram embeds `<script id="dataflow-payload" type="application/json">` inside the **100% self-contained, zero-CDN** single-file HiDPI Canvas 2D + Compound Sugiyama viewer (`data_flow_generator/templates/viewer.html`) featuring:

- Deterministic Compound Sugiyama layout with collapsible schema swimlane containers, `LR`/`TB` toggle, 3-tier semantic zoom, and minimap navigation
- Interactive inline column expansion with live column-to-column Bézier trace curves (`direct`, `expression`, `aggregation`, `join_key`) and `Shift+Click` directed path tracing
- Case-insensitive fuzzy search (`Ctrl+K`), isolated Focus Mode (`F`), fit view (`0`), and Zen mode (`Ctrl+\`)
- 3-tab Inspector (`Overview`, searchable `Columns` with `PK`/`FK` pills, syntax-highlighted `SQL`)
- `DROP` simulation with downstream blast-radius counts, reverse-topological `DROP` script generation, and client-side SVG, 2× HiDPI PNG, Mermaid, and Schema v2.1 JSON exports

## Installation

Requires Python 3.12+.

```sh
uv tool install data-flow-generator
# or in a project
uv add data-flow-generator
```

## CLI Usage

```sh
# Generate interactive offline HTML (auto-detects SQL, VQL, or dbt)
dataflow build path/to/schema.sql -o lineage.html --open

# Shorthand
dataflow path/to/dbt_project --focus fct_orders --depth 2

# Focus only on connected objects & emit Schema v2.1 JSON
dataflow build dump.vql --no-orphans --format json -o graph.json

# Export Mermaid flowchart
dataflow build schema.sql --format mermaid --direction TB -o diagram.mmd

# Inspect schema summary, roots, leaves, and dependency cycles
dataflow inspect path/to/manifest.json

# Query upstream/downstream table or column-level lineage
dataflow lineage schema.sql mart_revenue --upstream --depth 2
dataflow columns schema.sql mart_revenue revenue

# Generate a safe reverse-topological DROP script
dataflow drop-script schema.sql raw_orders --cascade -o drop.sql
```

## Python API

```python
from data_flow_generator import (
    parse,
    focused_subgraph,
    trace_column_lineage,
    generate_drop_script,
    render_html,
)

graph = parse("path/to/schema.sql")
sub = focused_subgraph(graph, ["mart_orders"], max_depth=2)
col_trace = trace_column_lineage(graph, "mart_orders", "revenue")
html = render_html(sub, title="Orders Lineage", theme="dark")
drop_sql = generate_drop_script(graph, ["raw_orders"], cascade=True)
```

## Development

```sh
uv sync --dev
uv run ruff check .
uv run ruff format --check .
uv run mypy src/
uv run pytest
uv build
```
