"""Connect declared YAML metrics without evaluating Jinja or inferring SQL from filters."""

from __future__ import annotations

from typing import Any

from ..models import ColumnInfo, ColumnMapping, EdgeKind, Node, NodeType

type Definition = dict[str, Any]


def _name(value: object) -> str:
    if isinstance(value, dict):
        value = value.get("name")
    return value.strip() if isinstance(value, str) else ""


def _inputs(doc: Definition) -> list[str]:
    keys = ("input_metric", "numerator", "denominator", "base_metric", "conversion_metric")
    names = [_name(doc.get(key)) for key in keys]
    items = doc.get("input_metrics", doc.get("metrics"))
    if isinstance(items, list):
        names.extend(_name(item) for item in items)
    return sorted({name for name in names if name})


def annotate_metric(node: Node, doc: Definition) -> None:
    """Retain the roles and aliases that explain the expression in the viewer."""
    params = doc.get("type_params")
    if isinstance(params, dict):
        doc = {**params, **doc}
    for key in ("type", "agg", "filter", "window", "grain_to_date"):
        value = doc.get(key)
        if isinstance(value, str) and value.strip():
            node.metadata["metric_type" if key == "type" else key] = value.strip()
    for key in (
        "input_metric",
        "numerator",
        "denominator",
        "base_metric",
        "conversion_metric",
        "measure",
    ):
        if value := _name(doc.get(key)):
            node.metadata[key] = value
    inputs = doc.get("input_metrics", doc.get("metrics"))
    if isinstance(inputs, list):
        labels = []
        for item in inputs:
            if label := _name(item):
                if isinstance(item, dict):
                    if alias := _name(item.get("alias")):
                        label += f" as {alias}"
                    if offset := _name(item.get("offset_window")):
                        label += f" (offset {offset})"
                labels.append(label)
        if labels:
            node.metadata["input_metrics"] = ", ".join(labels)
    expr = doc.get("expr")
    if isinstance(expr, str | int | float) and not isinstance(expr, bool):
        node.definition = str(expr).strip()


def connect_metrics(
    project: str,
    definitions: list[tuple[str | None, Definition]],
    nodes: dict[str, Node],
    edges: dict[tuple[str, str, EdgeKind], list[ColumnMapping]],
    warnings: list[str],
) -> None:
    """Read model-level simple metrics and project-level derived metrics in two passes."""
    declared: dict[str, tuple[str | None, Definition]] = {}
    for model_id, doc in definitions:
        name = _name(doc)
        if not name:
            continue
        uid = f"metric.{project}.{name}"
        if uid in declared:
            warnings.append(f"Duplicate metric {name}. Keeping the first declaration.")
            continue
        params = doc.get("type_params")
        if isinstance(params, dict):
            doc = {**params, **doc}
        declared[uid] = (model_id, doc)
        nodes[uid] = Node(
            id=uid,
            label=name,
            full_name=name,
            type=NodeType.DBT_METRIC,
            description=str(doc.get("description") or "").strip(),
            tags=[str(t) for t in doc.get("tags") or []],
            columns=[ColumnInfo(name=name)],
            metadata={"layer": "metric"},
        )
        annotate_metric(nodes[uid], doc)

    for uid, (model_id, doc) in declared.items():
        metric = nodes[uid]
        name = metric.label
        if model_id:
            if model_id not in nodes:
                warnings.append(f"Metric {name} references an unavailable model {model_id}.")
                continue
            # Only claim field lineage when a named input is actually known.
            source = metric.definition or name
            columns = {c.name for c in nodes[model_id].columns}
            mapping = [ColumnMapping(source, name, "aggregation")] if source in columns else []
            if mapping:
                metric.metadata["input_field"] = source
            edges[model_id, uid, EdgeKind.DBT_REF] = mapping
        measure = _name(doc.get("measure"))
        if measure:
            owners = [
                n
                for n in nodes.values()
                if n.type == NodeType.DBT_SEMANTIC_MODEL
                and any(c.name == measure for c in n.columns)
            ]
            if len(owners) == 1:
                edges[owners[0].id, uid, EdgeKind.DBT_REF] = [ColumnMapping(measure, name)]
            else:
                warnings.append(f"Metric {name} has an unresolved measure {measure}.")
        for dependency in _inputs(doc):
            origin = f"metric.{project}.{dependency}"
            if origin == uid or origin not in declared:
                warnings.append(f"Metric {name} has an unresolved input {dependency}.")
                continue
            transform = "aggregation" if doc.get("type") == "cumulative" else "expression"
            edges[origin, uid, EdgeKind.DBT_REF] = [ColumnMapping(dependency, name, transform)]
