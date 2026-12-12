# Changelog

## [1.0.0] - 2026-12-12

### Breaking & Architectural Modernization
- Migrated package layout to `src/data_flow_generator/` with `hatchling` build backend.
- Replaced legacy interactive TUI + Pyvis/CDN injection with a stateless library, modern `dataflow` CLI (`build`, `inspect`, `lineage`, `drop-script`), and a 100% offline zero-CDN HTML viewer (`templates/viewer.html`).
- Reduced runtime dependencies from 18 packages (including `sqlfluff`, `pyvis`, `networkx`, `numpy`, and type stubs) to `sqlglot[rs]` + `pyyaml`.
- Unified output format around `DataFlowGraph` v2.0 JSON schema shared with `dataflow-app`.

### Added
- Multi-dialect SQL AST parsing via `sqlglot`: PostgreSQL (`pg_dump` support), Snowflake, MySQL, T-SQL, Oracle, SQLite, BigQuery, DuckDB, and ANSI SQL.
- Full dbt support: `manifest.json`, dbt project directories (`dbt_project.yml`, YAML sources/models, seeds, snapshots), and standalone dbt `.sql` files with `ref()`, `source()`, `config()`, and CTEs.
- Pure-Python graph engine: Tarjan cycle detection, bounded-depth upstream/downstream lineage traversal, focused subgraphs preserving definitions, orphan filtering, and reverse-topological `DROP` script generation.
- Self-contained offline HTML viewer with layered Sugiyama DAG layout (`LR`/`TB`), light/dark theme, fuzzy search (`_`, `-`, spaces, `@`, `.`) with pan-to-center, SQL/VQL/Jinja syntax highlighting, interactive node/edge edits, `DROP` script modal, and SVG/PNG/Mermaid/JSON export.

### Fixed
- Fixed `exp.Schema` unwrapping in `CREATE TABLE` statements and captured both inline and table-level/`ALTER TABLE` foreign keys.
- Scoped CTE node IDs to their parent object to avoid cross-view CTE collisions and fixed nested `WITH` subquery resolution.
- Eliminated CWD side-effect file writes (`cleaned_sql.sql`, `json_structure/*.json`) and global mutable parser state.
