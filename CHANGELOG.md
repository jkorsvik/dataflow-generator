# Changelog

## [1.2.0](https://github.com/jkorsvik/dataflow-generator/releases/tag/v1.2.0) · 2026-12-17

**Upgrade note.** The CLI now limits `drop-script` to the selected targets by default. Use `--include-dependents` to include downstream objects. The Python function retains its previous default.

### Generation

- Track each projected value to its source through derived tables, CTE output lists and correlated scalar queries. Keep filters as table dependencies. Align UNION branches and write targets by position.
- Apply the same projection rules to SQL, Denodo VQL, dbt SQL and dbt manifests. Add regression tests across dialects and supported SQLGlot versions.
- Generate results for standalone queries. Recognize SELECT INTO targets and SQL Server temporary tables. Trace common UNNEST and FLATTEN expressions back to the input column.
- Resolve single-source wildcards across CTEs and files. Use downstream field references when a schema is missing. Bind compiled dbt SQL to declared physical relations and handle partial column documentation.
- Preserve unaliased aggregates, including COUNT(*), and disambiguate repeated column names. Remove calculated headings and update their mappings in structure-only exports.
- Add the revenue example and test its arithmetic and filter behavior in SQLite. Exercise its four column mappings on installed wheels and in the Windows kit.

### CLI and offline reports

- Add `dataflow --version` and test the wheel on Linux, Windows and macOS with both dependency options. Verify the source archive by rebuilding the wheel. The Windows kit includes an offline Python interpreter.
- Read UTF-8 and byte-order-marked UTF-16 files. Report skipped files and malformed graph links. Recompute counts and cycles when opening snapshots.
- Respect dbt project folders, keep scans inside the selected project and warn when falling back from a damaged manifest.
- The offline viewer adds column search, transformation evidence, impact reports, snapshot comparison and CSV exports. It works without a server.
- `dataflow build --structure-only` and `structure_only_graph` omit definitions, source paths and descriptive metadata. Identifiers and relationships remain visible.
- Preserve the source text of DDL statements when token positions are available. Handle both SQLGlot spellings of the FROM and WITH clauses and detect the Snowflake sample correctly.
- Support SQLGlot 26.16.3 through the 30.x series. The optional `fast` extra uses SQLGlot's C extension in place of its deprecated Rust extension.
- Compute dependency cycles without recursive calls, and preserve unsupported transformation types as unknown. Literal template markers in SQL now survive HTML generation.

### Distribution

- Sign the Windows ZIP, Python wheel and source archive with GitHub build provenance. Verify their digests, workflow, commit and ref.
- Use PyPI Trusted Publishing and request PEP 740 attestations for both Python distributions. Verify both signatures and publisher records after publication.

## [1.1.0](https://github.com/jkorsvik/dataflow-generator/releases/tag/v1.1.0) · 2026-12-14

- Introduce graph schema 2.1 with column lineage, the offline canvas viewer, and the `columns` command.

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
