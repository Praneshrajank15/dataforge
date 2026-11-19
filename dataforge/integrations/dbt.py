"""dbt artifact helpers for DataForge's local repair contract.

The external ``dataforge_07_dbt`` distribution can call these helpers without
duplicating dbt manifest parsing rules.  Only dbt generic tests that DataForge
can represent as local constraints are mapped; everything else is ignored
conservatively.

**Being represented is not the same as being enforced, and this docstring used to
conflate them.** Of the four tests mapped below, three (``not_null``, ``unique``,
``accepted_values``) are checked by both verifiers. The fourth, ``relationships``, is
dbt's built-in referential-integrity test -- and **no verifier can check it**, because
referential integrity requires the referenced relation and neither ``SMTVerifier`` nor
``DirectVerifier`` loads one.

Until 2026-09-14 that made this module the most realistic path into a soundness defect:
``authoritative_columns`` granted write authority to any column named in a constraint, so
importing a dbt manifest conferred ``proven`` on relationship columns that nothing checked.
``_model_columns`` only populates ``columns`` when the manifest node carries ``data_type``,
which is frequently absent, so such a column could arrive with no other constraint at all.
Measured consequence on the adversarial corpus: 11 writes and 10 of 14 corruptions from
adding one relationship field. See
``docs/trust/authority-enforcement-correspondence.md``.

The mapping is retained rather than dropped, because a declared relationship is genuine
information and drives detection and the constraint IR. What it no longer does is confer the
right to write: see ``dataforge.domain.vocabulary.UNENFORCEABLE_CONSTRAINT_KINDS``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from dataforge.domain.vocabulary import WEAK_AUTHORITY_CONSTRAINT_KINDS
from dataforge.verifier.schema import (
    AcceptedValues,
    RelationshipConstraint,
    Schema,
    resolve_schema_relationships,
)

DbtAuthorityMode = Literal["all_enforceable", "strong_only"]

_SQL_TYPE_PARAMS_RE = re.compile(r"\s*\([^)]*\)\s*$")
_DBT_REF_RE = re.compile(r"""ref\(\s*['"]([^'"]+)['"]\s*\)""")
_SQL_INT_ALIASES = frozenset(
    {
        "int",
        "int2",
        "int4",
        "int8",
        "integer",
        "bigint",
        "smallint",
        "tinyint",
        "mediumint",
        "signed",
        "byteint",
        "short",
        "long",
    }
)
_SQL_FLOAT_ALIASES = frozenset(
    {
        "float",
        "float4",
        "float8",
        "double",
        "double precision",
        "real",
        "numeric",
        "decimal",
        "number",
    }
)
_SQL_STR_ALIASES = frozenset(
    {
        "str",
        "string",
        "text",
        "varchar",
        "nvarchar",
        "char",
        "nchar",
        "character varying",
        "character",
        "clob",
    }
)


_NATIVE_ENCODABLE_TYPES = frozenset({"int", "integer", "float", "decimal", "real", "str", "string"})


def _normalize_sql_type(raw_type: str) -> str:
    """Normalize warehouse SQL column type spellings while preserving native DataForge types."""
    stripped = raw_type.strip().lower()
    if stripped in _NATIVE_ENCODABLE_TYPES:
        return stripped
    cleaned = _SQL_TYPE_PARAMS_RE.sub("", stripped).strip()
    if cleaned in _SQL_INT_ALIASES:
        return "int"
    if cleaned in _SQL_FLOAT_ALIASES:
        return "float"
    if cleaned in _SQL_STR_ALIASES:
        return "str"
    return raw_type.strip()


def schema_from_dbt_artifacts(
    manifest_path: Path,
    *,
    model_name: str | None = None,
    model_unique_id: str | None = None,
    authority_mode: DbtAuthorityMode = "all_enforceable",
    reference_tables: Mapping[str, Any] | None = None,
) -> Schema:
    """Load a dbt manifest and map supported generic tests into a ``Schema``."""
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("dbt manifest must be a JSON object.")
    return schema_from_dbt_manifest(
        payload,
        model_name=model_name,
        model_unique_id=model_unique_id,
        authority_mode=authority_mode,
        reference_tables=reference_tables,
    )


def authoritative_schema_from_dbt_artifacts(
    manifest_path: Path,
    *,
    model_name: str | None = None,
    model_unique_id: str | None = None,
    reference_tables: Mapping[str, Any] | None = None,
) -> Schema:
    """Load a dbt manifest with weak authority kinds (``not_null``, ``unique``) withheld.

    Per ``docs/trust/per-kind-authority.md`` and ``eval/preregistration/per_kind_authority.md``
    (K5), ``not_null`` and ``unique`` alone admit 9 and 10 of 14 discriminable attacks on the
    adversarial corpus while ``accepted_values`` alone admits 0. Use this helper to derive the
    ``repair_schema`` that grants write authority while passing the full
    :func:`schema_from_dbt_artifacts` result for detection and verification.
    """
    return schema_from_dbt_artifacts(
        manifest_path,
        model_name=model_name,
        model_unique_id=model_unique_id,
        authority_mode="strong_only",
        reference_tables=reference_tables,
    )


def authoritative_schema_from_dbt_manifest(
    manifest: Mapping[str, Any],
    *,
    model_name: str | None = None,
    model_unique_id: str | None = None,
    reference_tables: Mapping[str, Any] | None = None,
) -> Schema:
    """Map a dbt manifest into an authority-safe ``Schema`` (``authority_mode='strong_only'``)."""
    return schema_from_dbt_manifest(
        manifest,
        model_name=model_name,
        model_unique_id=model_unique_id,
        authority_mode="strong_only",
        reference_tables=reference_tables,
    )


def schema_from_dbt_manifest(
    manifest: Mapping[str, Any],
    *,
    model_name: str | None = None,
    model_unique_id: str | None = None,
    authority_mode: DbtAuthorityMode = "all_enforceable",
    reference_tables: Mapping[str, Any] | None = None,
) -> Schema:
    """Map supported dbt generic tests from a manifest into DataForge constraints.

    Supported dbt tests, and whether a verifier can reject on the result:

    - ``not_null`` -> ``Schema.not_null_columns``   -- enforced
    - ``unique`` -> ``Schema.unique_columns``       -- enforced
    - ``accepted_values`` -> ``Schema.accepted_values`` -- enforced
    - ``relationships`` -> ``Schema.relationships`` -- **mapped but NOT enforceable**, and
      therefore conferring no write authority. See the module docstring.
    """
    target_model = _resolve_target_model(manifest, model_name, model_unique_id)
    nodes = _mapping(manifest.get("nodes"))
    columns = _model_columns(target_model)
    not_null_columns: set[str] = set()
    unique_columns: set[str] = set()
    accepted_values: list[AcceptedValues] = []
    relationships: list[RelationshipConstraint] = []

    for raw_node in nodes.values():
        node = _mapping(raw_node)
        if node.get("resource_type") != "test":
            continue
        if target_model is not None and not _test_depends_on_model(node, target_model):
            continue
        metadata = _mapping(node.get("test_metadata"))
        test_name = str(metadata.get("name", node.get("name", ""))).strip()
        kwargs = _mapping(metadata.get("kwargs"))
        column = _column_name(kwargs, node)
        if not column:
            continue

        if test_name == "not_null":
            not_null_columns.add(column)
        elif test_name == "unique":
            unique_columns.add(column)
        elif test_name == "accepted_values":
            values = _accepted_values(kwargs)
            if values:
                accepted_values.append(AcceptedValues(column=column, values=values))
        elif test_name == "relationships":
            reference = str(kwargs.get("to", "")).strip()
            reference_column = str(kwargs.get("field", "")).strip()
            if reference and reference_column:
                relationships.append(
                    RelationshipConstraint(
                        column=column,
                        reference=reference,
                        reference_column=reference_column,
                    )
                )

    if authority_mode not in {"all_enforceable", "strong_only"}:
        raise ValueError(f"Unsupported authority_mode: {authority_mode!r}")
    include_weak = authority_mode == "all_enforceable"
    schema = Schema(
        columns=columns,
        not_null_columns=(
            frozenset(not_null_columns)
            if include_weak or "not_null_columns" not in WEAK_AUTHORITY_CONSTRAINT_KINDS
            else frozenset()
        ),
        unique_columns=(
            frozenset(unique_columns)
            if include_weak or "unique_columns" not in WEAK_AUTHORITY_CONSTRAINT_KINDS
            else frozenset()
        ),
        accepted_values=tuple(accepted_values),
        relationships=tuple(relationships),
    )
    return resolve_schema_relationships(schema, reference_tables)


def _mapping(value: object) -> Mapping[str, Any]:
    """Return a mapping view for JSON objects, or an empty mapping."""
    return value if isinstance(value, Mapping) else {}


def _resolve_target_model(
    manifest: Mapping[str, Any],
    model_name: str | None,
    model_unique_id: str | None,
) -> Mapping[str, Any] | None:
    """Resolve the optional target model node from a dbt manifest."""
    if model_name is None and model_unique_id is None:
        return None
    nodes = _mapping(manifest.get("nodes"))
    for unique_id, raw_node in nodes.items():
        node = _mapping(raw_node)
        if node.get("resource_type") != "model":
            continue
        if model_unique_id is not None and str(unique_id) == model_unique_id:
            return {**node, "unique_id": str(unique_id)}
        if model_name is not None and str(node.get("name", "")) == model_name:
            return {**node, "unique_id": str(unique_id)}
    raise ValueError("Requested dbt model was not found in manifest.")


def _model_columns(model_node: Mapping[str, Any] | None) -> dict[str, str]:
    """Extract declared column types from a dbt model node when available."""
    if model_node is None:
        return {}
    columns: dict[str, str] = {}
    for column_name, raw_column in _mapping(model_node.get("columns")).items():
        column = _mapping(raw_column)
        raw_type = column.get("data_type") or column.get("type")
        if raw_type:
            columns[str(column_name)] = _normalize_sql_type(str(raw_type))
    return columns


def _test_depends_on_model(
    test_node: Mapping[str, Any],
    model_node: Mapping[str, Any],
) -> bool:
    """Return whether a dbt test node is attached to the target model (not merely a FK parent)."""
    target_unique_id = str(model_node.get("unique_id", ""))
    target_name = str(model_node.get("name", ""))
    if not target_unique_id:
        target_unique_id = target_name

    # Real dbt manifests populate ``attached_node`` with the exact tested model unique_id,
    # while ``depends_on.nodes`` also includes any parent model referenced by ``relationships``.
    attached_node = test_node.get("attached_node")
    if isinstance(attached_node, str) and attached_node.strip():
        return attached_node.strip() == target_unique_id

    depends_on = _mapping(test_node.get("depends_on"))
    raw_nodes = depends_on.get("nodes", [])
    if not isinstance(raw_nodes, list):
        return False
    dep_ids = {str(node) for node in raw_nodes}
    if target_unique_id not in dep_ids:
        return False

    # Fallback for minimal manifests lacking ``attached_node``: do not leak a child model's
    # ``relationships`` test onto the parent model named in ``kwargs.to``.
    metadata = _mapping(test_node.get("test_metadata"))
    if str(metadata.get("name", "")).strip() == "relationships":
        kwargs = _mapping(metadata.get("kwargs"))
        raw_model_expr = str(kwargs.get("model", ""))
        raw_to_expr = str(kwargs.get("to", ""))
        model_match = _DBT_REF_RE.search(raw_model_expr)
        if model_match is not None:
            return model_match.group(1) == target_name
        to_match = _DBT_REF_RE.search(raw_to_expr)
        if to_match is not None and to_match.group(1) == target_name and len(dep_ids) > 1:
            return False
    return True


def _column_name(kwargs: Mapping[str, Any], test_node: Mapping[str, Any]) -> str:
    """Extract the tested column name from dbt metadata variants.

    Prefer ``kwargs.column_name`` and ``test_node.column_name`` BEFORE ``kwargs.field``,
    because dbt's ``relationships`` test stores the *parent* column in ``kwargs.field``
    and the *tested child* column in ``column_name``.
    """
    raw_column = kwargs.get("column_name") or test_node.get("column_name") or kwargs.get("field")
    return str(raw_column or "").strip()


def _accepted_values(kwargs: Mapping[str, Any]) -> tuple[str, ...]:
    """Extract dbt accepted_values values as a stable tuple of strings."""
    raw_values = kwargs.get("values", [])
    if not isinstance(raw_values, list):
        return ()
    return tuple(str(value) for value in raw_values)
