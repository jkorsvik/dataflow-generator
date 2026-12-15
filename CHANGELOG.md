# Changelog

## 1.2.0rc1

- Add `dataflow --version` and test the built wheel with both dependency options on Linux and Windows. Manual CI runs produce downloadable packages. Stable publication uses the same tested files.

- The offline viewer adds column search, transformation evidence, impact reports, snapshot comparison and CSV exports. It works without a server.
- `dataflow build --structure-only` and `structure_only_graph` omit definitions, source paths and descriptive metadata. Identifiers and relationships remain visible.
- **CLI behavior change** · `drop-script` lists the requested targets by default. Use `--include-dependents` for downstream objects. The Python function retains its previous default.
- Preserve the source text of DDL statements when token positions are available. Handle both SQLGlot spellings of the FROM and WITH clauses and detect the Snowflake sample correctly.
- Support SQLGlot 26.16.3 through the 30.x series. The optional `fast` extra uses SQLGlot's C extension in place of its deprecated Rust extension.
- Compute dependency cycles without recursive calls, and preserve unsupported transformation types as unknown. Literal template markers in SQL now survive HTML generation.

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
