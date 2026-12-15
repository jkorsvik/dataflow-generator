from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

from ..graph import compute_stats
from ..models import (
    ColumnInfo,
    ColumnMapping,
    DataFlowGraph,
    Dialect,
    Edge,
    EdgeKind,
    InvalidSQLError,
    Node,
    NodeType,
    merge_column_mappings,
    merge_columns,
)
from ..source_text import read_source

# Matches {{ ref('model') }}, {{ ref('pkg', 'model') }}, or {{ ref(name='model', package='pkg') }}
REF_RE = re.compile(
    r"\{\{\s*ref\s*\((.*?)\)\s*\}\}",
    re.IGNORECASE | re.DOTALL,
)
SOURCE_RE = re.compile(
    r"\{\{\s*source\s*\(\s*['\"]([a-zA-Z0-9_\-.]+)['\"]\s*,\s*['\"]([a-zA-Z0-9_\-.]+)['\"]\s*\)\s*\}\}",
    re.IGNORECASE,
)
SET_VAR_RE = re.compile(
    r"\{%-?\s*set\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*(ref\([^)]*\)|source\([^)]*\))\s*-?%\}",
    re.IGNORECASE | re.DOTALL,
)
QUOTED_STR_RE = re.compile(r"['\"]([a-zA-Z0-9_\-.]+)['\"]")
KW_ARG_RE = re.compile(r"([a-zA-Z_]+)\s*=\s*['\"]([a-zA-Z0-9_\-.]+)['\"]")
CONFIG_MAT_RE = re.compile(r"materialized\s*=\s*['\"]([a-zA-Z0-9_]+)['\"]", re.IGNORECASE)
CONFIG_SCHEMA_RE = re.compile(r"schema\s*=\s*['\"]([a-zA-Z0-9_]+)['\"]", re.IGNORECASE)
CONFIG_ALIAS_RE = re.compile(r"alias\s*=\s*['\"]([a-zA-Z0-9_]+)['\"]", re.IGNORECASE)
JINJA_COMMENT_RE = re.compile(r"\{#.*?#\}", re.DOTALL)
JINJA_STMT_RE = re.compile(r"\{%.*?%\}", re.DOTALL)
JINJA_EXPR_RE = re.compile(r"\{\{.*?\}\}", re.DOTALL)


def _parse_ref_args(args_str: str) -> tuple[str | None, str] | None:
    """Parse dbt ref() positional or keyword arguments -> (pkg, model_name)."""
    kw = {m.group(1).lower(): m.group(2) for m in KW_ARG_RE.finditer(args_str)}
    if "name" in kw:
        return kw.get("package"), kw["name"]
    pos = QUOTED_STR_RE.findall(args_str)
    if not pos:
        return None
    if len(pos) >= 2:
        return pos[0], pos[1]
    return None, pos[0]


def _extract_manifest_columns(raw_cols: Any) -> list[ColumnInfo]:
    if not isinstance(raw_cols, dict):
        return []
    cols: list[ColumnInfo] = []
    for col_key, col_val in raw_cols.items():
        if isinstance(col_val, dict):
            name = str(col_val.get("name") or col_key)
            dtype = str(col_val.get("data_type") or "")
            desc = str(col_val.get("description") or "")
            cols.append(ColumnInfo(name=name, data_type=dtype, description=desc))
        else:
            cols.append(ColumnInfo(name=str(col_key)))
    return cols


def _extract_yaml_columns(raw_cols: Any) -> list[ColumnInfo]:
    if not isinstance(raw_cols, list):
        return []
    cols: list[ColumnInfo] = []
    for item in raw_cols:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        if not name:
            continue
        dtype = str(item.get("data_type") or "")
        desc = str(item.get("description") or "")
        is_pk = any(
            (t == "unique" or (isinstance(t, dict) and "unique" in t))
            for t in (item.get("tests") or item.get("data_tests") or [])
        )
        cols.append(ColumnInfo(name=name, data_type=dtype, is_pk=is_pk, description=desc))
    return cols


def _expand_jinja_vars(sql: str) -> str:
    """Replace `{% set x = ref('m') %} ... {{ x }}` with inline `{{ ref('m') }}`."""
    bindings: dict[str, str] = {}
    for m in SET_VAR_RE.finditer(sql):
        bindings[m.group(1).lower()] = "{{ " + m.group(2).strip() + " }}"
    if not bindings:
        return sql

    def _sub_var(match: re.Match[str]) -> str:
        inner = match.group(1).strip().lower()
        return bindings.get(inner, match.group(0))

    expanded = SET_VAR_RE.sub("", sql)
    return re.sub(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}", _sub_var, expanded)


def _strip_jinja_preserving_refs(sql: str) -> str:
    """Replace dbt ref/source calls with synthetic table identifiers for SQL parsing."""
    cleaned = _expand_jinja_vars(sql)
    cleaned = JINJA_COMMENT_RE.sub("", cleaned)

    def _ref_sub(m: re.Match[str]) -> str:
        parsed = _parse_ref_args(m.group(1))
        if not parsed:
            return " "
        _pkg, model = parsed
        return f"__dbt_ref__{model}"

    cleaned = REF_RE.sub(_ref_sub, cleaned)
    cleaned = SOURCE_RE.sub(lambda m: f"__dbt_src__{m.group(1)}__{m.group(2)}", cleaned)
    cleaned = JINJA_STMT_RE.sub(" ", cleaned)
    cleaned = JINJA_EXPR_RE.sub(" ", cleaned)
    return cleaned


def _map_dbt_resource_type(resource_type: str) -> NodeType:
    mapping = {
        "model": NodeType.DBT_MODEL,
        "source": NodeType.DBT_SOURCE,
        "seed": NodeType.DBT_SEED,
        "snapshot": NodeType.DBT_SNAPSHOT,
        "exposure": NodeType.DBT_EXPOSURE,
        "metric": NodeType.DBT_METRIC,
        "semantic_model": NodeType.DBT_SEMANTIC_MODEL,
    }
    return mapping.get(resource_type.lower(), NodeType.UNKNOWN)


def _extract_sql_column_lineage_for_dbt(
    sql_body: str,
    target_id: str,
    nodes: dict[str, Node],
    synth_to_uid: dict[str, str],
) -> tuple[list[ColumnInfo], dict[str, list[ColumnMapping]]]:
    """Use sqlglot via Denodo/SQL tokens on preprocessed dbt SQL body to extract projection columns & lineage.

    Returns (inferred_output_columns, {upstream_uid: [ColumnMapping, ...]}).
    """
    from .denodo import DenodoParser, tokenize_vql

    helper = DenodoParser()
    # Pre-seed upstream node columns & lookup IDs into helper so `SELECT *` & unqualified cols resolve
    for synth_name, uid in synth_to_uid.items():
        if uid in nodes:
            nd = nodes[uid]
            helper.nodes[synth_name] = Node(
                id=synth_name,
                label=synth_name,
                full_name=synth_name,
                type=nd.type,
                columns=list(nd.columns),
            )
            helper.id_lookup[synth_name.lower()] = synth_name

    # Also register target alias
    target_alias = "__dbt_target_tmp__"
    helper.nodes[target_alias] = Node(
        id=target_alias,
        label=target_alias,
        full_name=target_alias,
        type=NodeType.DBT_MODEL,
    )
    toks = tokenize_vql(sql_body)
    out_cols, col_origins = helper._parse_query_tokens(toks, target_alias, "", {}, emit_edges=False)

    # Collapse CTE mappings transitively to upstream manifest nodes
    upstream_mappings: dict[str, list[ColumnMapping]] = {}

    def _trace_to_real(
        nid: str, cname: str, tx: str, visited: set[tuple[str, str]]
    ) -> list[tuple[str, str, str]]:
        if (nid, cname.lower()) in visited:
            return []
        visited.add((nid, cname.lower()))
        if nid in synth_to_uid:
            return [(synth_to_uid[nid], cname, tx)]
        if "::cte::" in nid:
            # Find edges targeting this CTE inside helper.edges
            acc: list[tuple[str, str, str]] = []
            for (esrc, etgt, _ekind), cmap_list in helper.edges.items():
                if etgt == nid:
                    for m in cmap_list:
                        if m.target_column.lower() == cname.lower():
                            next_tx = tx if tx != "direct" else m.transform
                            acc.extend(_trace_to_real(esrc, m.source_column, next_tx, visited))
            return acc
        return []

    for col in out_cols:
        for src_id, src_col, tx in col_origins.get(col.name.lower(), []):
            for real_uid, real_col, final_tx in _trace_to_real(src_id, src_col, tx, set()):
                upstream_mappings.setdefault(real_uid, []).append(
                    ColumnMapping(
                        source_column=real_col, target_column=col.name, transform=final_tx
                    )
                )

    deduped = {uid: merge_column_mappings([], maps) for uid, maps in upstream_mappings.items()}
    return out_cols, deduped


_DBT_LAYER_TOKEN_RULES: tuple[tuple[frozenset[str], str], ...] = (
    (frozenset({"raw_vault", "rawvault", "vault", "rv"}), "raw_vault"),
    (frozenset({"business_vault", "businessvault", "bv"}), "business_vault"),
    (frozenset({"staging", "stage", "bronze", "landing", "raw"}), "staging"),
    (frozenset({"intermediate", "int", "silver", "prep", "core"}), "intermediate"),
    (frozenset({"dimensions", "dimension", "dim"}), "dimension"),
    (frozenset({"facts", "fact", "fct"}), "fact"),
    (
        frozenset(
            {
                "marts",
                "mart",
                "reporting",
                "reports",
                "gold",
                "presentation",
                "consumption",
                "msmt",
                "analytics",
            }
        ),
        "mart",
    ),
)


def _classify_text_tokens(raw: str) -> str | None:
    low = raw.strip().lower()
    if not low:
        return None
    if "raw_vault" in low or "rawvault" in low:
        return "raw_vault"
    if "business_vault" in low or "businessvault" in low:
        return "business_vault"
    for tok in re.split(r"[/\\._\-\s]+", low):
        if not tok:
            continue
        for keywords, layer in _DBT_LAYER_TOKEN_RULES:
            if tok in keywords:
                return layer
    return None


def _classify_dbt_layer(
    node_type: NodeType,
    label: str,
    folder: str,
    schema: str,
    tags: list[str],
    materialized: str,
) -> str:
    type_defaults = {
        NodeType.DBT_SOURCE: "source",
        NodeType.DBT_SEED: "seed",
        NodeType.DBT_SNAPSHOT: "snapshot",
        NodeType.DBT_SEMANTIC_MODEL: "semantic",
        NodeType.DBT_METRIC: "metric",
        NodeType.DBT_EXPOSURE: "exposure",
        NodeType.CTE: "cte",
    }
    if node_type in type_defaults:
        return type_defaults[node_type]
    if node_type != NodeType.DBT_MODEL:
        return "model"

    base = label.rsplit(".", 1)[-1].strip().lower()
    if base.startswith(("stg_", "stage_", "base_", "src_")):
        return "staging"
    if base.startswith(
        ("rv_", "hub_", "lnk_", "link_", "sat_", "h_", "l_", "s_", "eff_sat_", "ma_sat_", "tlink_")
    ):
        return "raw_vault"
    if base.startswith(("bv_", "pit_", "brg_", "bridge_")):
        return "business_vault"
    if base.startswith(("int_", "prep_", "wrk_", "tmp_")):
        return "intermediate"
    if base.startswith("dim_"):
        return "dimension"
    if base.startswith(("fct_", "fact_")):
        return "fact"
    if base.startswith(("mart_", "dm_", "rpt_", "rep_", "obt_", "kpi_", "aggr_", "agg_")):
        return "mart"

    if materialized.strip().lower() == "ephemeral":
        return "intermediate"

    for candidate in (folder, schema):
        hit = _classify_text_tokens(candidate)
        if hit:
            return hit
    for tag in tags:
        hit = _classify_text_tokens(tag)
        if hit:
            return hit
    return "model"


def _extract_manifest_governance_meta(item: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    raw_cfg = item.get("config")
    cfg: dict[str, Any] = raw_cfg if isinstance(raw_cfg, dict) else {}

    pkg = str(item.get("package_name") or "").strip()
    if pkg:
        out["package"] = pkg

    grp = str(item.get("group") or cfg.get("group") or "").strip()
    if grp:
        out["group"] = grp

    acc = str(item.get("access") or cfg.get("access") or "").strip().lower()
    if acc:
        out["access"] = acc

    raw_meta = item.get("meta")
    meta_obj: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    raw_cfg_meta = cfg.get("meta")
    cfg_meta: dict[str, Any] = raw_cfg_meta if isinstance(raw_cfg_meta, dict) else {}
    owner_raw = meta_obj.get("owner") or cfg_meta.get("owner") or item.get("owner")
    owner = ""
    if isinstance(owner_raw, str):
        owner = owner_raw.strip()
    elif isinstance(owner_raw, dict):
        for k in ("name", "email", "team"):
            val = owner_raw.get(k)
            if isinstance(val, str) and val.strip():
                owner = val.strip()
                break
    if owner:
        out["owner"] = owner

    return out


def parse_dbt_manifest(data: dict[str, Any], source: str = "") -> DataFlowGraph:
    """Parse a dbt manifest.json dictionary (v10–v12) into a DataFlowGraph."""
    nodes: dict[str, Node] = {}
    edges: dict[tuple[str, str, EdgeKind], list[ColumnMapping]] = {}
    warnings: list[str] = []

    for key in ("nodes", "sources", "exposures", "metrics", "semantic_models"):
        if key in data and not isinstance(data[key], dict):
            raise InvalidSQLError(f"Expected an object for {key} in the dbt manifest.")
    raw_sources = data.get("sources") or {}
    for uid, src in raw_sources.items():
        if not isinstance(src, dict):
            continue
        source_name = str(src.get("source_name") or "")
        table_name = str(src.get("name") or uid)
        db = str(src.get("database") or "")
        schema = str(src.get("schema") or "")
        full = ".".join(p for p in (db, schema, table_name) if p) or f"{source_name}.{table_name}"
        src_meta: dict[str, Any] = {"layer": "source"}
        if source_name:
            src_meta["source_name"] = source_name
        src_meta.update(_extract_manifest_governance_meta(src))
        nodes[uid] = Node(
            id=uid,
            label=f"{source_name}.{table_name}" if source_name else table_name,
            full_name=full,
            type=NodeType.DBT_SOURCE,
            database=db,
            schema=schema,
            folder=source_name,
            description=str(src.get("description") or ""),
            tags=[str(t) for t in src.get("tags") or []],
            columns=_extract_manifest_columns(src.get("columns")),
            metadata=src_meta,
        )

    raw_nodes = data.get("nodes") or {}
    included_resource_types = {"model", "seed", "snapshot"}
    for uid, item in raw_nodes.items():
        if not isinstance(item, dict):
            continue
        rtype = str(item.get("resource_type") or "").lower()
        if rtype not in included_resource_types:
            continue
        name = str(item.get("alias") or item.get("name") or uid)
        db = str(item.get("database") or "")
        schema = str(item.get("schema") or "")
        fqn = item.get("fqn") or []
        folder = (
            "/".join(str(x) for x in fqn[1:-1]) if isinstance(fqn, list) and len(fqn) > 2 else ""
        )
        full = ".".join(p for p in (db, schema, name) if p) or name
        code = item.get("raw_code") or item.get("compiled_code") or item.get("raw_sql")
        config = item.get("config") or {}
        mat = (
            str(config.get("materialized") or "").strip().lower()
            if isinstance(config, dict)
            else ""
        )
        label = str(item.get("name") or name)
        node_type = _map_dbt_resource_type(rtype)
        tags = [str(t) for t in item.get("tags") or []]
        layer = _classify_dbt_layer(node_type, label, folder, schema, tags, mat)
        meta: dict[str, Any] = {"layer": layer}
        if mat:
            meta["materialized"] = mat
        meta.update(_extract_manifest_governance_meta(item))
        nodes[uid] = Node(
            id=uid,
            label=label,
            full_name=full,
            type=node_type,
            database=db,
            schema=schema,
            folder=folder,
            definition=str(code) if code else None,
            description=str(item.get("description") or ""),
            tags=tags,
            columns=_extract_manifest_columns(item.get("columns")),
            metadata=meta,
        )

    raw_semantic = data.get("semantic_models") or {}
    for uid, sm in raw_semantic.items():
        if not isinstance(sm, dict):
            continue
        sm_name = str(sm.get("name") or uid)
        sm_cols: list[ColumnInfo] = []
        for ent in sm.get("entities") or []:
            if isinstance(ent, dict) and ent.get("name"):
                sm_cols.append(
                    ColumnInfo(
                        name=str(ent["name"]),
                        data_type=str(ent.get("type") or "entity"),
                        is_pk=ent.get("type") == "primary",
                    )
                )
        for dim in sm.get("dimensions") or []:
            if isinstance(dim, dict) and dim.get("name"):
                sm_cols.append(
                    ColumnInfo(name=str(dim["name"]), data_type=str(dim.get("type") or "dimension"))
                )
        for meas in sm.get("measures") or []:
            if isinstance(meas, dict) and meas.get("name"):
                sm_cols.append(
                    ColumnInfo(name=str(meas["name"]), data_type=str(meas.get("agg") or "measure"))
                )
        sm_meta: dict[str, Any] = {"layer": "semantic"}
        sm_meta.update(_extract_manifest_governance_meta(sm))
        nodes[uid] = Node(
            id=uid,
            label=sm_name,
            full_name=sm_name,
            type=NodeType.DBT_SEMANTIC_MODEL,
            description=str(sm.get("description") or ""),
            columns=sm_cols,
            metadata=sm_meta,
        )

    raw_metrics = data.get("metrics") or {}
    for uid, met in raw_metrics.items():
        if not isinstance(met, dict):
            continue
        m_name = str(met.get("name") or uid)
        m_meta: dict[str, Any] = {"metric_type": str(met.get("type") or ""), "layer": "metric"}
        m_meta.update(_extract_manifest_governance_meta(met))
        nodes[uid] = Node(
            id=uid,
            label=m_name,
            full_name=m_name,
            type=NodeType.DBT_METRIC,
            description=str(met.get("description") or ""),
            tags=[str(t) for t in met.get("tags") or []],
            metadata=m_meta,
        )

    raw_exposures = data.get("exposures") or {}
    for uid, exp_item in raw_exposures.items():
        if not isinstance(exp_item, dict):
            continue
        name = str(exp_item.get("name") or uid)
        e_meta: dict[str, Any] = {
            "exposure_type": str(exp_item.get("type") or ""),
            "layer": "exposure",
        }
        e_meta.update(_extract_manifest_governance_meta(exp_item))
        nodes[uid] = Node(
            id=uid,
            label=name,
            full_name=name,
            type=NodeType.DBT_EXPOSURE,
            description=str(exp_item.get("description") or ""),
            tags=[str(t) for t in exp_item.get("tags") or []],
            metadata=e_meta,
        )

    # Wire edges from depends_on across nodes, semantic_models, metrics, and exposures
    for uid, item in {**raw_nodes, **raw_semantic, **raw_metrics, **raw_exposures}.items():
        if uid not in nodes or not isinstance(item, dict):
            continue
        deps = (item.get("depends_on") or {}).get("nodes") or []
        for dep_uid in deps:
            if dep_uid not in nodes or dep_uid == uid:
                continue
            dep_node = nodes[dep_uid]
            target_node = nodes[uid]
            if target_node.type == NodeType.DBT_EXPOSURE:
                kind = EdgeKind.DBT_EXPOSURE
            elif dep_node.type == NodeType.DBT_SOURCE:
                kind = EdgeKind.DBT_SOURCE
            else:
                kind = EdgeKind.DBT_REF
            edges.setdefault((dep_uid, uid, kind), [])

    # Enrich manifest models with SQL-extracted column definitions & column lineage
    name_to_uid: dict[str, str] = {}
    source_pair_to_uid: dict[tuple[str, str], str] = {}
    for uid, item in raw_sources.items():
        if isinstance(item, dict) and uid in nodes:
            source_pair_to_uid[
                (str(item.get("source_name") or "").lower(), str(item.get("name") or "").lower())
            ] = uid
    for uid, item in raw_nodes.items():
        if isinstance(item, dict) and uid in nodes:
            name_to_uid[str(item.get("name") or uid).lower()] = uid

    for uid, item in raw_nodes.items():
        if uid not in nodes or not isinstance(item, dict):
            continue
        code = item.get("raw_code") or item.get("raw_sql") or item.get("compiled_code")
        if not code:
            continue
        stripped = _strip_jinja_preserving_refs(str(code))
        synth_to_uid: dict[str, str] = {}
        deps = (item.get("depends_on") or {}).get("nodes") or []
        for dep_uid in deps:
            if dep_uid in nodes:
                dep_nd = nodes[dep_uid]
                if dep_nd.type == NodeType.DBT_SOURCE:
                    sname = str(dep_nd.metadata.get("source_name") or dep_nd.folder or "")
                    tname = dep_nd.label.split(".", 1)[-1]
                    synth_to_uid[f"__dbt_src__{sname}__{tname}"] = dep_uid
                else:
                    synth_to_uid[f"__dbt_ref__{dep_nd.label}"] = dep_uid
        # Also resolve any ref/source patterns in code
        for m in REF_RE.finditer(str(code)):
            parsed = _parse_ref_args(m.group(1))
            if parsed and parsed[1].lower() in name_to_uid:
                synth_to_uid[f"__dbt_ref__{parsed[1]}"] = name_to_uid[parsed[1].lower()]
        for m in SOURCE_RE.finditer(str(code)):
            k = (m.group(1).lower(), m.group(2).lower())
            if k in source_pair_to_uid:
                synth_to_uid[f"__dbt_src__{m.group(1)}__{m.group(2)}"] = source_pair_to_uid[k]

        out_cols, col_map = _extract_sql_column_lineage_for_dbt(stripped, uid, nodes, synth_to_uid)
        if out_cols:
            nodes[uid].columns = merge_columns(nodes[uid].columns, out_cols)
        for dep_uid, cmap in col_map.items():
            kind = (
                EdgeKind.DBT_SOURCE
                if nodes[dep_uid].type == NodeType.DBT_SOURCE
                else EdgeKind.DBT_REF
            )
            ek = (dep_uid, uid, kind)
            if ek in edges:
                edges[ek] = merge_column_mappings(edges[ek], cmap)

    graph = DataFlowGraph(
        nodes=sorted(nodes.values(), key=lambda n: n.id),
        edges=sorted(
            (
                Edge(source=s, target=t, kind=k, column_lineage=cl)
                for (s, t, k), cl in edges.items()
            ),
            key=lambda e: (e.source, e.target, str(e.kind)),
        ),
        dialect=Dialect.DBT,
        source=source,
        warnings=warnings,
    )
    graph.stats = compute_stats(graph)
    return graph


def _wire_dbt_sql_dependencies(
    sql_content: str,
    model_id: str,
    nodes: dict[str, Node],
    edges: dict[tuple[str, str, EdgeKind], list[ColumnMapping]],
    ref_lookup: dict[str, str],
    source_lookup: dict[tuple[str, str], str],
    project_name: str,
) -> None:
    """Parse Jinja vars, ref()/source(), CTEs, and column lineage inside a dbt model SQL body."""
    from .denodo import DenodoParser, tokenize_vql

    expanded_sql = _expand_jinja_vars(sql_content)

    def ensure_ref_node(pkg: str | None, name: str) -> str:
        if name.lower() in ref_lookup:
            return ref_lookup[name.lower()]
        uid = f"model.{pkg or project_name}.{name}"
        if uid not in nodes:
            nodes[uid] = Node(
                id=uid,
                label=name,
                full_name=f"{pkg}.{name}" if pkg else name,
                type=NodeType.DBT_MODEL,
                metadata={
                    "layer": _classify_dbt_layer(NodeType.DBT_MODEL, name, "", "", [], ""),
                },
            )
        ref_lookup[name.lower()] = uid
        return uid

    def ensure_src_node(src_name: str, tbl_name: str) -> str:
        key = (src_name.lower(), tbl_name.lower())
        if key in source_lookup:
            return source_lookup[key]
        uid = f"source.{project_name}.{src_name}.{tbl_name}"
        if uid not in nodes:
            nodes[uid] = Node(
                id=uid,
                label=f"{src_name}.{tbl_name}",
                full_name=f"{src_name}.{tbl_name}",
                type=NodeType.DBT_SOURCE,
                folder=src_name,
                metadata={"source_name": src_name, "layer": "source"},
            )
        source_lookup[key] = uid
        return uid

    # Pre-register any refs/sources referenced in this model so column propagation has upstream metadata
    synth_to_uid: dict[str, str] = {}
    for match in REF_RE.finditer(expanded_sql):
        parsed = _parse_ref_args(match.group(1))
        if parsed:
            pkg, ref_name = parsed
            uid = ensure_ref_node(pkg, ref_name)
            synth_to_uid[f"__dbt_ref__{ref_name}"] = uid
    for match in SOURCE_RE.finditer(expanded_sql):
        uid = ensure_src_node(match.group(1), match.group(2))
        synth_to_uid[f"__dbt_src__{match.group(1)}__{match.group(2)}"] = uid

    stripped = _strip_jinja_preserving_refs(expanded_sql)
    # Remove leading comments for clean recursive query parsing
    no_comments = re.sub(r"--.*?$", "", stripped, flags=re.MULTILINE)
    no_comments = re.sub(r"/\*.*?\*/", " ", no_comments, flags=re.DOTALL)

    helper = DenodoParser()
    for synth_name, uid in synth_to_uid.items():
        if uid in nodes:
            nd = nodes[uid]
            helper.nodes[synth_name] = Node(
                id=synth_name,
                label=synth_name,
                full_name=synth_name,
                type=nd.type,
                columns=list(nd.columns),
            )
            helper.id_lookup[synth_name.lower()] = synth_name
    model_node = nodes[model_id]
    helper.nodes[model_id] = Node(
        id=model_id,
        label=model_node.label,
        full_name=model_node.full_name,
        type=model_node.type,
        columns=list(model_node.columns),
    )
    toks = tokenize_vql(no_comments)
    out_cols, _ = helper._parse_query_tokens(toks, model_id, "", {}, emit_edges=True)

    # Transfer newly created CTE nodes & edges into the dbt graph
    for hid, hnode in helper.nodes.items():
        if hid.startswith(f"{model_id}::cte::"):
            nodes[hid] = hnode
    if out_cols:
        nodes[model_id].columns = merge_columns(nodes[model_id].columns, out_cols)

    any_edge_from_helper = False
    for (esrc, etgt, _ekind), cmaps in helper.edges.items():
        real_src = synth_to_uid.get(esrc, esrc)
        real_tgt = synth_to_uid.get(etgt, etgt)
        if real_src not in nodes or real_tgt not in nodes or real_src == real_tgt:
            continue
        any_edge_from_helper = True
        if nodes[real_src].type == NodeType.DBT_SOURCE:
            kind = EdgeKind.DBT_SOURCE
        elif "::cte::" in real_src:
            kind = EdgeKind.DEPENDENCY
        else:
            kind = EdgeKind.DBT_REF
        key = (real_src, real_tgt, kind)
        edges[key] = merge_column_mappings(edges.get(key, []), cmaps)

    if not any_edge_from_helper:
        for uid in synth_to_uid.values():
            if uid != model_id:
                kind = (
                    EdgeKind.DBT_SOURCE
                    if nodes[uid].type == NodeType.DBT_SOURCE
                    else EdgeKind.DBT_REF
                )
                edges.setdefault((uid, model_id, kind), [])


def parse_dbt_project(root: Path) -> DataFlowGraph:
    """Parse a dbt project directory (dbt_project.yml + models/seeds/snapshots/YAML)."""
    warnings: list[str] = []
    root_path = root.resolve()
    manifest_candidate = root / "target" / "manifest.json"
    if manifest_candidate.is_file():
        try:
            if not manifest_candidate.resolve().is_relative_to(root_path):
                raise InvalidSQLError("Manifest is outside the selected project.")
            data = json.loads(read_source(manifest_candidate))
            if isinstance(data, dict) and "nodes" in data:
                return parse_dbt_manifest(data, source=str(root))
            raise InvalidSQLError("Missing dbt nodes.")
        except (OSError, ValueError) as exc:
            warnings.append(
                f"Could not load target/manifest.json. Scanning project files instead. {exc}"
            )

    project_cfg: dict[str, Any] = {}
    proj_file = root / "dbt_project.yml"
    if proj_file.is_file():
        if not proj_file.resolve().is_relative_to(root_path):
            raise InvalidSQLError("dbt_project.yml is outside the selected project.")
        try:
            loaded = yaml.safe_load(read_source(proj_file)) or {}
        except yaml.YAMLError as exc:
            raise InvalidSQLError(f"Could not read dbt_project.yml. {exc}") from exc
        if isinstance(loaded, dict):
            project_cfg = loaded

    project_name = str(project_cfg.get("name") or root.name or "dbt_project")

    def project_paths(key: str, default: str) -> list[Path]:
        paths = project_cfg.get(key, [default])
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            raise InvalidSQLError(f"Expected a list of folders for {key} in dbt_project.yml.")
        result = []
        for item in paths:
            resolved = (root / item).resolve()
            if not resolved.is_relative_to(root_path):
                warnings.append(f"Skipped {key} folder outside the selected project: {item}")
                continue
            candidate = root / resolved.relative_to(root_path)
            if candidate.is_dir() and candidate not in result:
                result.append(candidate)
        return result

    model_paths = project_paths("model-paths", "models")
    seed_paths = project_paths("seed-paths", "seeds")
    snapshot_paths = project_paths("snapshot-paths", "snapshots")

    def files(folders: list[Path], suffixes: set[str]) -> list[Path]:
        return sorted(
            {
                path
                for base in folders
                for path in base.rglob("*")
                if path.suffix.lower() in suffixes
                and not path.is_symlink()
                and path.is_file()
                and not {"target", "dbt_packages"}.intersection(path.relative_to(root).parts)
            }
        )

    def project_text(path: Path) -> str | None:
        try:
            return read_source(path)
        except (OSError, InvalidSQLError) as exc:
            warnings.append(f"{path.relative_to(root)}: {exc}")
            return None

    nodes: dict[str, Node] = {}
    edges: dict[tuple[str, str, EdgeKind], list[ColumnMapping]] = {}
    ref_lookup: dict[str, str] = {}
    source_lookup: dict[tuple[str, str], str] = {}
    model_docs: dict[str, tuple[str, list[str], list[ColumnInfo]]] = {}
    yaml_exposures: list[dict[str, Any]] = []
    yaml_metrics: list[dict[str, Any]] = []

    # 1) Parse YAML files for sources, models, columns, exposures, and metrics
    for yml_path in files([*model_paths, *seed_paths, *snapshot_paths], {".yml", ".yaml"}):
        raw = project_text(yml_path)
        if raw is None:
            continue
        try:
            doc = yaml.safe_load(raw)
        except yaml.YAMLError as exc:
            warnings.append(f"Failed to parse YAML {yml_path}: {exc}")
            continue
        if not isinstance(doc, dict):
            continue

        for src_group in doc.get("sources") or []:
            if not isinstance(src_group, dict):
                continue
            src_name = str(src_group.get("name") or "")
            src_db = str(src_group.get("database") or "")
            src_schema = str(src_group.get("schema") or src_name)
            for tbl in src_group.get("tables") or []:
                if not isinstance(tbl, dict):
                    continue
                tbl_name = str(tbl.get("name") or "")
                if not tbl_name:
                    continue
                uid = f"source.{project_name}.{src_name}.{tbl_name}"
                full = ".".join(p for p in (src_db, src_schema, tbl_name) if p)
                nodes[uid] = Node(
                    id=uid,
                    label=f"{src_name}.{tbl_name}",
                    full_name=full or f"{src_name}.{tbl_name}",
                    type=NodeType.DBT_SOURCE,
                    database=src_db,
                    schema=src_schema,
                    folder=src_name,
                    description=str(tbl.get("description") or src_group.get("description") or ""),
                    tags=[str(t) for t in (tbl.get("tags") or src_group.get("tags") or [])],
                    columns=_extract_yaml_columns(tbl.get("columns")),
                    metadata={"source_name": src_name, "layer": "source"},
                )
                source_lookup[(src_name.lower(), tbl_name.lower())] = uid

        for model_doc in doc.get("models") or []:
            if not isinstance(model_doc, dict):
                continue
            m_name = str(model_doc.get("name") or "")
            if m_name:
                model_docs[m_name.lower()] = (
                    str(model_doc.get("description") or ""),
                    [str(t) for t in model_doc.get("tags") or []],
                    _extract_yaml_columns(model_doc.get("columns")),
                )

        for exp_doc in doc.get("exposures") or []:
            if isinstance(exp_doc, dict) and exp_doc.get("name"):
                yaml_exposures.append(exp_doc)

        for met_doc in doc.get("metrics") or []:
            if isinstance(met_doc, dict) and met_doc.get("name"):
                yaml_metrics.append(met_doc)

    # 2) Register seeds
    for csv_path in files(seed_paths, {".csv"}):
        seed_name = csv_path.stem
        uid = f"seed.{project_name}.{seed_name}"
        first_line = (project_text(csv_path) or "").partition("\n")[0]
        seed_cols = (
            [ColumnInfo(name=c.strip()) for c in first_line.split(",") if c.strip()]
            if first_line
            else []
        )
        nodes[uid] = Node(
            id=uid,
            label=seed_name,
            full_name=seed_name,
            type=NodeType.DBT_SEED,
            folder=str(csv_path.parent.relative_to(root)).replace("\\", "/"),
            columns=seed_cols,
            metadata={"layer": "seed"},
        )
        ref_lookup[seed_name.lower()] = uid

    # 3) Register models & snapshots first so ref_lookup resolves accurately
    sql_entries: list[tuple[str, Path, NodeType, str]] = []
    for sql_path in files(model_paths, {".sql"}):
        name = sql_path.stem
        uid = f"model.{project_name}.{name}"
        sql_text = project_text(sql_path)
        if sql_text is None:
            continue
        mat_match = CONFIG_MAT_RE.search(sql_text)
        mat = mat_match.group(1).lower() if mat_match else ""
        schema_match = CONFIG_SCHEMA_RE.search(sql_text)
        alias_match = CONFIG_ALIAS_RE.search(sql_text)
        schema = schema_match.group(1) if schema_match else ""
        alias = alias_match.group(1) if alias_match else name
        folder = str(sql_path.parent.relative_to(root)).replace("\\", "/")
        desc, tags, yml_cols = model_docs.get(name.lower(), ("", [], []))
        meta: dict[str, Any] = {
            "layer": _classify_dbt_layer(NodeType.DBT_MODEL, name, folder, schema, tags, mat),
        }
        if mat:
            meta["materialized"] = mat
        nodes[uid] = Node(
            id=uid,
            label=name,
            full_name=f"{schema}.{alias}" if schema else alias,
            type=NodeType.DBT_MODEL,
            schema=schema,
            folder=folder,
            definition=sql_text.strip(),
            description=desc,
            tags=tags,
            columns=yml_cols,
            metadata=meta,
        )
        ref_lookup[name.lower()] = uid
        sql_entries.append((uid, sql_path, NodeType.DBT_MODEL, sql_text))

    for sql_path in files(snapshot_paths, {".sql"}):
        name = sql_path.stem
        uid = f"snapshot.{project_name}.{name}"
        sql_text = project_text(sql_path)
        if sql_text is None:
            continue
        nodes[uid] = Node(
            id=uid,
            label=name,
            full_name=name,
            type=NodeType.DBT_SNAPSHOT,
            folder=str(sql_path.parent.relative_to(root)).replace("\\", "/"),
            definition=sql_text.strip(),
            metadata={"layer": "snapshot"},
        )
        ref_lookup[name.lower()] = uid
        sql_entries.append((uid, sql_path, NodeType.DBT_SNAPSHOT, sql_text))

    # 4) Wire dependencies for all models and snapshots (topological order best-effort so SELECT * sees columns!)
    for uid, _path, _rtype, sql_text in sql_entries:
        _wire_dbt_sql_dependencies(
            sql_text, uid, nodes, edges, ref_lookup, source_lookup, project_name
        )

    # 5) Wire YAML exposures and metrics
    def _resolve_depends_on_str(raw: str) -> str | None:
        m_ref = re.match(r"ref\s*\(\s*['\"]([^'\"]+)['\"]", raw, re.IGNORECASE)
        if m_ref:
            return ref_lookup.get(m_ref.group(1).lower())
        m_src = re.match(
            r"source\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]", raw, re.IGNORECASE
        )
        if m_src:
            return source_lookup.get((m_src.group(1).lower(), m_src.group(2).lower()))
        return ref_lookup.get(raw.strip().lower())

    for exp_doc in yaml_exposures:
        ename = str(exp_doc["name"])
        euid = f"exposure.{project_name}.{ename}"
        nodes[euid] = Node(
            id=euid,
            label=ename,
            full_name=ename,
            type=NodeType.DBT_EXPOSURE,
            description=str(exp_doc.get("description") or ""),
            tags=[str(t) for t in exp_doc.get("tags") or []],
            metadata={"layer": "exposure"},
        )
        for dep_raw in exp_doc.get("depends_on") or []:
            dep_uid = _resolve_depends_on_str(str(dep_raw))
            if dep_uid and dep_uid != euid:
                edges.setdefault((dep_uid, euid, EdgeKind.DBT_EXPOSURE), [])

    for met_doc in yaml_metrics:
        mname = str(met_doc["name"])
        muid = f"metric.{project_name}.{mname}"
        nodes[muid] = Node(
            id=muid,
            label=mname,
            full_name=mname,
            type=NodeType.DBT_METRIC,
            description=str(met_doc.get("description") or ""),
            tags=[str(t) for t in met_doc.get("tags") or []],
            metadata={"layer": "metric"},
        )
        tp = met_doc.get("type_params") or {}
        if isinstance(tp, dict):
            meas = tp.get("measure")
            if isinstance(meas, str) and meas.lower() in ref_lookup:
                edges.setdefault((ref_lookup[meas.lower()], muid, EdgeKind.DBT_REF), [])

    if not nodes:
        hint = f". {warnings[0]}" if warnings else ""
        raise InvalidSQLError(f"No dbt models, sources, seeds, or snapshots found in {root}{hint}")

    graph = DataFlowGraph(
        nodes=sorted(nodes.values(), key=lambda n: n.id),
        edges=sorted(
            (
                Edge(source=s, target=t, kind=k, column_lineage=cl)
                for (s, t, k), cl in edges.items()
            ),
            key=lambda e: (e.source, e.target, str(e.kind)),
        ),
        dialect=Dialect.DBT,
        source=str(root),
        warnings=warnings,
    )
    graph.stats = compute_stats(graph)
    return graph


def parse_dbt_sql(content: str, source: str = "") -> DataFlowGraph:
    """Parse a standalone dbt SQL model file or string."""
    if not content or not content.strip():
        raise InvalidSQLError("dbt SQL content is empty.")
    model_name = Path(source).stem if source else "dbt_model"
    model_id = f"model.{model_name}"
    schema_match = CONFIG_SCHEMA_RE.search(content)
    mat_match = CONFIG_MAT_RE.search(content)
    mat = mat_match.group(1).lower() if mat_match else ""
    schema = schema_match.group(1) if schema_match else ""
    meta: dict[str, Any] = {
        "layer": _classify_dbt_layer(NodeType.DBT_MODEL, model_name, "", schema, [], mat),
    }
    if mat:
        meta["materialized"] = mat
    nodes: dict[str, Node] = {
        model_id: Node(
            id=model_id,
            label=model_name,
            full_name=f"{schema}.{model_name}" if schema else model_name,
            type=NodeType.DBT_MODEL,
            schema=schema,
            definition=content.strip(),
            metadata=meta,
        )
    }
    edges: dict[tuple[str, str, EdgeKind], list[ColumnMapping]] = {}
    ref_lookup: dict[str, str] = {model_name.lower(): model_id}
    source_lookup: dict[tuple[str, str], str] = {}

    _wire_dbt_sql_dependencies(content, model_id, nodes, edges, ref_lookup, source_lookup, "dbt")

    graph = DataFlowGraph(
        nodes=sorted(nodes.values(), key=lambda n: n.id),
        edges=sorted(
            (
                Edge(source=s, target=t, kind=k, column_lineage=cl)
                for (s, t, k), cl in edges.items()
            ),
            key=lambda e: (e.source, e.target, str(e.kind)),
        ),
        dialect=Dialect.DBT,
        source=source,
    )
    graph.stats = compute_stats(graph)
    return graph
