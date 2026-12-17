# DataFlow Generator

[![CI](https://img.shields.io/github/actions/workflow/status/jkorsvik/dataflow-generator/ci.yml?branch=main&label=CI)](https://github.com/jkorsvik/dataflow-generator/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-blue.svg)](https://www.python.org/)

Generate a searchable, self-contained lineage report from SQL, Denodo VQL or a dbt project. Share the HTML with a reviewer, export a Schema 2.1 graph as JSON, or query the graph in Python. Parsing and reporting use local files. No database connection is required.

**DataFlow Generator 1.2.0** includes the [Windows x64 kit](#windows-x64) and a [Python package](https://pypi.org/project/data-flow-generator/). The generator and the embedded viewer have separate version numbers. This release includes the app’s 1.2.0-rc.1 viewer.

## Try a review

From this checkout, install [uv](https://docs.astral.sh/uv/) and run the bundled Snowflake example.

```sh
uv sync --locked --dev
uv run --locked dataflow --version
uv run --locked dataflow build examples/snowflake_medallion.sql -o lineage.html
```

Open `lineage.html` in a browser. Press `Ctrl+K` or `⌘K` and enter `gmv_usd`. Choose the field on `gold.mv_daily_gmv` and expand **Aggregation** to inspect the target SQL. Press `Esc`, select the view, then press `I` for upstream and downstream impact.

The [Denodo example](https://jkorsvik.github.io/dataflow-generator/) is another generated report. Open it online or save the HTML to run it locally. The viewer shares its interface with the [desktop and browser app](https://github.com/jkorsvik/dataflow-app). A report contains a graph and its viewer. Use the CLI or the app to parse a new source file.

### Check the calculation behind a field

The [revenue example](https://github.com/jkorsvik/dataflow-generator/blob/v1.2.0/examples/revenue_union.sql) combines two order histories. Run the following commands from the checkout.

```sh
uv run --locked dataflow columns examples/revenue_union.sql daily_revenue revenue
uv run --locked dataflow build examples/revenue_union.sql -o revenue.html
```

The trace has four steps. The current orders contribute gross amount minus discount. The archive contributes subtotal in the same position in the UNION. Both feed the sum. Refunds filter out rows, so the graph shows a dependency on refunds without drawing a value mapping from the refund ID to revenue.

## Windows x64

Download [DataFlow-Generator-Windows-x64.zip](https://github.com/jkorsvik/dataflow-generator/releases/download/v1.2.0/DataFlow-Generator-Windows-x64.zip) from the [GitHub release](https://github.com/jkorsvik/dataflow-generator/releases/tag/v1.2.0), extract the entire folder and double-click **Check sample.cmd**. It creates or replaces `sample-report.html` in the extracted folder. Open that file in a browser. For another source, use `.\dataflow.cmd build "C:\path to\schema.sql" -o review.html` in PowerShell. The kit bundles Python 3.13.17 from the Python Software Foundation's NuGet distribution, the locked PyYAML and SQLGlot wheels and the tested application package. Remove the extracted folder to remove the kit.

To verify the download before extracting, run this command in PowerShell with a current [GitHub CLI](https://cli.github.com/). GitHub build provenance identifies the workflow that produced the ZIP. Windows code signing is separate.

```powershell
gh attestation verify .\DataFlow-Generator-Windows-x64.zip --repo jkorsvik/dataflow-generator --signer-workflow jkorsvik/dataflow-generator/.github/workflows/publish.yml --source-ref refs/tags/v1.2.0 --deny-self-hosted-runners
```

To use an existing Python 3.12 or later installation, save the release wheel under `dist` and run these commands in PowerShell from the checkout.

```powershell
py -3.12 -m venv .venv-test
.\.venv-test\Scripts\python.exe -m pip install .\dist\data_flow_generator-1.2.0-py3-none-any.whl
.\.venv-test\Scripts\dataflow.exe --version
.\.venv-test\Scripts\dataflow.exe inspect examples\snowflake_medallion.sql
.\.venv-test\Scripts\dataflow.exe build examples\snowflake_medallion.sql -o review.html
```

Expect version `1.2.0`, 19 objects and 20 links. The graph schema remains 2.1. Normal package installation can fetch dependencies from PyPI.

## Supported inputs

Save text as UTF-8 or UTF-16 with a byte order mark. This includes SQL Server scripts saved as Unicode in Windows. In a folder scan, use `dataflow inspect` to review skipped files. The dbt scanner follows configured model, seed and snapshot paths inside the selected project. If a compiled manifest cannot be parsed it reports a warning and tries the source files.

- **SQL** uses SQLGlot for 13 dialect choices including ANSI SQL, PostgreSQL, Snowflake, Redshift, BigQuery, DuckDB, Spark / Databricks, ClickHouse, Trino / Presto, MySQL, T-SQL, Oracle and SQLite. Coverage includes tables, views, materialized views, CTEs, CTAS, several DML forms, session context, key constraints and column mappings. Use `--dialect` if automatic detection selects the wrong parser.
- **Denodo VQL** covers data sources, wrappers, base views, views, interfaces, associations and implementation links. Folders, descriptions and parsed expressions can provide additional evidence.
- **dbt** accepts a `target/manifest.json`, a directory containing `dbt_project.yml`, or a SQL model. A manifest can add compiled SQL, sources, exposures, metrics and semantic models. A project scan can use seeds, snapshots, YAML and common Jinja references. Arbitrary macros and dynamic SQL may be unresolved.
- **DataFlow graph JSON** can reload a previous export. The graph describes dependencies known to the parser when it ran.

Use the [orders project](https://github.com/jkorsvik/dataflow-generator/tree/v1.2.0/examples/dbt_orders) to trace a dbt metric. Run `dataflow columns examples/dbt_orders metric.shop.weekly_sales weekly_sales` in this checkout, or `.\dataflow.cmd columns dbt_orders metric.shop.weekly_sales weekly_sales` in the Windows kit. Expect 13 mappings through net sales to `amount` and `discount` on `sales.orders`. Scans read simple metrics under models, derived and cumulative inputs, ratios, conversion references and older semantic measures. A constant such as `expr: 1` produces a model link without assigning it to an arbitrary field. Check the warnings from `dataflow inspect` for macros and missing inputs.

Standalone SQL and VQL queries generate numbered results such as `query::1`. A query result has no physical table and the DROP exporter skips it. A SELECT INTO statement with an explicit table name links to the actual table. The parser reads SQL as text and never connects to the source database.

For macros, prefer a manifest produced by a trusted dbt build. The generator reads compiled SQL when the physical tables can be matched to declared dependencies. It understands source identifiers and model aliases. Ambiguous matches fall back to source SQL with a warning. It does not run dbt, evaluate Jinja or execute your SQL.

When a view passes through a single unchanged `SELECT *`, a later schema declaration in the same scan can supply its fields. Without a schema, a downstream reference such as `p.price` can establish that one field through a chain of such views. The full list remains unknown. An unqualified wildcard across several unknown tables is ambiguous.

Value mappings include inputs to expressions, aggregates and window definitions. Subqueries used only to filter rows retain their object dependencies. Ordinary UNION branches are aligned by position. Provide column definitions for reliable wildcard expansion. An ambiguous field or an unresolved wildcard can leave gaps. Nested struct and array values are tracked to the top-level input column.

Use explicit column aliases when names must match a specific database. A calculation without an alias gets a dialect-dependent heading or a numbered placeholder. A repeated heading gets a unique suffix so that its value inputs stay separate. A COUNT(*) result has a table dependency and no invented input column.

Support varies by construct and dialect. Check parser warnings and the **Lineage coverage** dialog. A mapped link has one or more recorded column relationships. It can still omit expressions. Join keys may change which rows qualify without contributing values.

## Installation

Requires Python 3.12 or later. From a checkout, use `uv run --locked dataflow` for this revision. To install a published release use `uv tool install data-flow-generator` or `uv add data-flow-generator` in a project.

This checkout supports SQLGlot 26.16.3 up to, but excluding, 31. The minimum version supplies token positions needed to retain original DDL. The optional `fast` extra enables SQLGlot's compiled accelerator on supported platforms. Use `uv run --locked --extra fast dataflow inspect examples/snowflake_medallion.sql` to exercise it.

## CLI usage

```sh
# Generate the report, or use the shorthand with an input path
dataflow build path/to/schema.sql -o lineage.html --open
dataflow path/to/dbt_project --focus fct_orders --depth 2

# Share a focused structural view from the bundled example
dataflow build examples/snowflake_medallion.sql --focus gold.mv_daily_gmv --depth 2 --structure-only -o review.html

# Capture a baseline, then compare it inside a newer HTML report
dataflow build schema.sql --format json -o baseline.json
dataflow build dump.vql --no-orphans --format json -o graph.json
dataflow build schema.sql --format mermaid --direction TB -o diagram.mmd

# Inspect objects, dependency cycles and individual fields
dataflow inspect path/to/manifest.json
dataflow lineage examples/snowflake_medallion.sql gold.mv_daily_gmv --upstream --depth 2
dataflow columns examples/snowflake_medallion.sql gold.mv_daily_gmv gmv_usd

# Write SQL for review, without executing it
dataflow drop-script schema.sql raw_orders -o selected.sql
dataflow drop-script schema.sql raw_orders --include-dependents -o with_dependents.sql
```

The CLI includes downstream dependents only with `--include-dependents`. Existing `--no-dependents` commands still work. For compatibility, the Python API defaults to `include_dependents=True`. Pass `False` for a selected-only script. Review identifiers, dependency cycles, ordering and dialect before use. Database-side `CASCADE` can affect objects outside the graph.

## Sharing and interpretation

HTML and JSON include the graph, source information, available SQL, object descriptions and metadata. Hiding an object in the viewer leaves it in the file. To restrict graph membership, use `--focus` with qualified IDs, `--depth`, `--no-ancestors` or `--no-descendants` when building. Check the resulting objects before sharing. A definition may refer to objects outside a focused graph.

**`--structure-only`** removes source paths, definitions, descriptions, tags, folders, custom metadata and detailed warning text. It replaces formula headings marked with the optional Graph JSON field `is_expression_name` and updates both ends of their links. Object IDs, explicit names, types, key flags and relationships remain visible. It does not anonymize the graph. Review exported images, CSV and Mermaid separately.

**Compare** reads a Graph JSON baseline and matches by object ID. Reports distinguish direct changes from possible object-level downstream effects. A renamed ID may appear as one removal and one addition. If either file is structure-only, the comparison uses structural fields on both sides. A comparison never checks row values or proves that a change is safe.

**Matrix** and **Coupling** summarize groups of objects and direct connections. Select a cell or pair to inspect the associated graph. SVG and PNG capture the diagram, including any temporary selection. The CSV buttons in the reports export the matching rows.

## Python API

```python
from pathlib import Path

from data_flow_generator import (
    focused_subgraph,
    generate_drop_script,
    parse,
    render_html,
    structure_only_graph,
    trace_column_lineage,
)

graph = parse("examples/snowflake_medallion.sql")
view = "gold.mv_daily_gmv"
subset = focused_subgraph(graph, [view], max_depth=2)
trace = trace_column_lineage(graph, view, "gmv_usd")
share = structure_only_graph(subset)
Path("review.html").write_text(render_html(share, title="Daily GMV"), encoding="utf-8")
sql = generate_drop_script(graph, [view], include_dependents=False)
```

## Development

```sh
uv sync --locked --dev
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked mypy src/
uv run --locked pytest
uv build --no-sources --build-constraints scripts/build-constraints.txt --require-build-hashes
uv run --locked python scripts/check_wheel.py
uv run --locked python scripts/check_wheel.py --fast
# Build the Windows x64 ZIP. The script also tests it when run on Windows.
uv run --locked python scripts/windows_kit.py
```

Pass `--dist dist` to test a distribution directory containing one wheel and its source archive. Pass `--tag v1.2.0` to check that the release matches the package version. CI rebuilds the wheel from the source archive and compares the bytes. It installs that wheel on Linux, Windows and both Apple silicon and Intel Macs across Python 3.12–3.15. The build constraints pin Hatchling and its dependencies for uv 0.13.9. To refresh them, run `printf 'hatchling>=1.25\n' | uv pip compile - --universal --python-version 3.12 --generate-hashes --no-header -o scripts/build-constraints.txt` and review the changes.

Manual runs never upload a package to PyPI. PyPI publication requires a published, stable GitHub release whose tag matches the package version and all platform checks to pass.

By default the wheel check builds in a temporary directory and installs with a fresh dependency resolution. It verifies the embedded viewer, Snowflake links and column mappings, a focused structure-only report and the two DROP scopes from outside the checkout. It requires network access to the configured package index or a populated cache.

The source of the viewer lives in the paired app. With the two checkouts side by side, refresh the template and verify both parsers from this directory.

```sh
(cd ../dataflow-app && bun install --frozen-lockfile && bun run build:wasm && bun run build:viewer)
cp ../dataflow-app/dist-viewer/viewer.html src/data_flow_generator/templates/viewer.html
cp ../dataflow-app/dist-viewer/viewer.html ../dataflow-app/src-tauri/templates/viewer.html
uv run --locked dataflow build examples/denodo_enterprise.vql -o example/index.html
(cd ../dataflow-app && bun scripts/check-parity.ts ../dataflow-generator)
```

Rebuild the Python distribution after updating the viewer. Its embedded font and icon notices travel with the HTML.

## Release provenance

The PyPI project owner must configure a [Trusted Publisher](https://docs.pypi.org/trusted-publishers/adding-a-publisher/) under [project publishing settings](https://pypi.org/manage/project/data-flow-generator/settings/publishing/). Use owner `jkorsvik`, repository `dataflow-generator`, workflow `publish.yml` and GitHub environment `production`. Keep the environment restricted to reviewed releases. The publish job requests a short-lived OpenID Connect identity. It has no stored PyPI token fallback.

A manual run of **Publish Python Package** builds and tests the distributions, accepts a signed reference wheel and rejects an altered copy. Run `uv run --no-project scripts/verify_provenance.py --self-test` for just the signature check.

Maintainers can opt into `preflight` on `main` or a stable tag. This signs GitHub build provenance for the wheel, source archive and Windows ZIP, verifies the three digests and runs `uv publish --trusted-publishing always --dry-run` in the production environment. It checks the PyPI identity without uploading distributions. Only a published stable GitHub release triggers the PyPI upload.

To stage GitHub downloads, run the preflight on the stable tag and create a draft for that tag with the full source commit as the target. Run **Stage verified release files** on `main` with the numeric draft ID and preflight run ID. It verifies the three files and attaches them with their checksums and signed bundle. It leaves matching assets in place and stops on a digest mismatch. Review the five assets before publishing the draft. Staging has no PyPI credentials and cannot trigger a PyPI upload.

To verify the wheel, source archive or Windows ZIP, use `gh attestation verify` as in the Windows example. The workflow saves `SHA256SUMS.txt` and `provenance.jsonl` in **DataFlow-Provenance**. A SHA-256 checksum alone cannot establish the publisher’s identity.

A stable GitHub release uses the same wheel and source archive tested in CI. PyPA’s publishing action requests [PEP 740 attestations](https://docs.pypi.org/attestations/) for both. A separate read-only job checks the PyPI publisher record and verifies the signatures, repository, workflow, tag, commit and file digests against the tested artifacts. To repeat that check, extract the corresponding **DataFlow-Python** artifact into a clean directory and use the tag and full source commit from the release run.

```sh
uv run --no-project scripts/verify_provenance.py --dist dist --tag "$RELEASE_TAG" --commit "$RELEASE_COMMIT"
```

A failed verification after upload needs investigation. Check both files on PyPI before any further release. A release without provenance stays that way. The signatures attest the publishing identity and bytes. They do not certify the accuracy of a generated graph.
