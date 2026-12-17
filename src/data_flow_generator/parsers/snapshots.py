"""Validate uploaded graphs before using their links or deriving an impact report."""

from typing import Any

from ..models import DataFlowGraph, Dialect, EdgeKind, InvalidSQLError, NodeType


def _name(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def parse_snapshot(data: dict[str, Any]) -> DataFlowGraph:
    """Older 2.0 exports may omit optional metadata and column information."""
    if data.get("version") not in ("2.0", "2.1"):
        raise InvalidSQLError("Choose a DataFlow graph using schema 2.0 or 2.1.")
    if (
        not isinstance(data.get("nodes"), list)
        or not isinstance(data.get("edges"), list)
        or not isinstance(data.get("source", ""), str)
        or not _strings(data.get("warnings", []))
        or data.get("dialect", "ansi") not in tuple(Dialect)
    ):
        raise InvalidSQLError("Invalid DataFlow graph header or object lists.")

    ids: set[str] = set()
    for node in data["nodes"]:
        if (
            not isinstance(node, dict)
            or not _name(node.get("id"))
            or node.get("type") not in tuple(NodeType)
            or not all(
                isinstance(node.get(k, ""), str)
                for k in ("label", "full_name", "schema", "database", "description", "folder")
            )
            or (node.get("definition") is not None and not isinstance(node["definition"], str))
            or not _strings(node.get("tags", []))
            or not isinstance(node.get("metadata", {}), dict)
            or not isinstance(node.get("columns", []), list)
        ):
            raise InvalidSQLError("The graph contains an invalid object.")
        if node["id"] in ids:
            raise InvalidSQLError("The graph contains duplicate object IDs.")
        ids.add(node["id"])
        for column in node.get("columns", []):
            if (
                not isinstance(column, dict)
                or not _name(column.get("name"))
                or not isinstance(column.get("data_type", ""), str)
                or not isinstance(column.get("description", ""), str)
                or not isinstance(column.get("is_pk", False), bool)
                or not isinstance(column.get("is_fk", False), bool)
                or not isinstance(column.get("is_expression_name", False), bool)
            ):
                raise InvalidSQLError("The graph contains an invalid column.")

    for edge in data["edges"]:
        if (
            not isinstance(edge, dict)
            or not _name(edge.get("source"))
            or not _name(edge.get("target"))
            or edge["source"] not in ids
            or edge["target"] not in ids
            or edge.get("kind", "dependency") not in tuple(EdgeKind)
            or edge.get("bridged")
            or not isinstance(edge.get("column_lineage", []), list)
        ):
            raise InvalidSQLError("The graph contains an invalid link.")
        for mapping in edge.get("column_lineage", []):
            if (
                not isinstance(mapping, dict)
                or not _name(mapping.get("source_column"))
                or not _name(mapping.get("target_column"))
                or not _name(mapping.get("transform", "unknown"))
            ):
                raise InvalidSQLError("The graph contains an invalid column mapping.")

    # Recompute counts, paths and cycle groups from the validated objects.
    return DataFlowGraph.from_dict({**data, "stats": None})
