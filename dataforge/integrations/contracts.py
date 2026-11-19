"""Zero-dependency importers from industry data contract standards into DataForge ``Schema``.

Supports:
* **ODCS v3 (Open Data Contract Standard, Linux Foundation Bitol)** YAML/JSON contracts:
  maps ``schema[].properties[]`` types, ``required``, ``unique``, ``primaryKey``,
  ``classification``/PII tags, ``logicalTypeOptions`` (``minimum``, ``maximum``,
  ``exclusiveMinimum``, ``exclusiveMaximum``, ``pattern``, ``enum``), and standard
  ``quality`` rules into enforceable DataForge constraints.
* **JSON Schema (Draft 2020-12 / Draft-07)** object or array-of-objects schemas:
  maps ``properties``, ``required``, nullable union types (``["integer", "null"]``),
  ``enum``, ``pattern``, numeric bounds, and ``x-dataforge-*`` extensions.
* **dbt ``manifest.json``** via :func:`dataforge.integrations.dbt.schema_from_dbt_manifest`.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

import yaml

from dataforge.integrations.dbt import _normalize_sql_type, schema_from_dbt_manifest
from dataforge.verifier.schema import (
    AcceptedValues,
    DomainBound,
    RegexConstraint,
    Schema,
)

ContractFormat = Literal["auto", "odcs", "json-schema", "dbt"]

_PII_CLASSIFICATIONS = frozenset({"pii", "restricted", "confidential", "sensitive", "personal"})


def _as_finite_float(raw: object) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    try:
        val = float(str(raw).strip())
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def _odcs_type_to_dataforge(prop: Mapping[str, Any]) -> str | None:
    raw = prop.get("logicalType") or prop.get("physicalType") or prop.get("type")
    if not isinstance(raw, str) or not raw.strip():
        return None
    lowered = raw.strip().lower()
    if lowered == "integer":
        return "int"
    if lowered == "string":
        return "str"
    if lowered == "number":
        return "float"
    return _normalize_sql_type(raw)


def _extract_bounds_from_options(column: str, opts: Mapping[str, Any]) -> DomainBound | None:
    min_val: float | None = None
    max_val: float | None = None
    inclusive_min = True
    inclusive_max = True

    if "minimum" in opts:
        min_val = _as_finite_float(opts.get("minimum"))
    if "exclusiveMinimum" in opts:
        exc_min = opts.get("exclusiveMinimum")
        if isinstance(exc_min, bool):
            if exc_min and min_val is not None:
                inclusive_min = False
        else:
            parsed = _as_finite_float(exc_min)
            if parsed is not None:
                min_val = parsed
                inclusive_min = False

    if "maximum" in opts:
        max_val = _as_finite_float(opts.get("maximum"))
    if "exclusiveMaximum" in opts:
        exc_max = opts.get("exclusiveMaximum")
        if isinstance(exc_max, bool):
            if exc_max and max_val is not None:
                inclusive_max = False
        else:
            parsed = _as_finite_float(exc_max)
            if parsed is not None:
                max_val = parsed
                inclusive_max = False

    if min_val is None and max_val is None:
        return None
    return DomainBound(
        column=column,
        min_value=min_val,
        max_value=max_val,
        inclusive_min=inclusive_min,
        inclusive_max=inclusive_max,
    )


def _extract_enum_values(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return ()
    values = [str(item) for item in raw if item is not None]
    return tuple(dict.fromkeys(values))


def schema_from_odcs(
    mapping: Mapping[str, Any],
    *,
    dataset_name: str | None = None,
) -> Schema:
    """Compile an ODCS v3 (or v2 ``dataset``) contract mapping into a DataForge ``Schema``."""
    raw_tables = mapping.get("schema")
    if not isinstance(raw_tables, list) or not raw_tables:
        raw_tables = mapping.get("dataset")
    if not isinstance(raw_tables, list) or not raw_tables:
        raise ValueError("ODCS contract must define a non-empty 'schema' (or 'dataset') list.")

    selected: Mapping[str, Any] | None = None
    if dataset_name is not None:
        for entry in raw_tables:
            if isinstance(entry, Mapping) and str(entry.get("name", "")) == dataset_name:
                selected = entry
                break
        if selected is None:
            names = [
                str(entry.get("name", ""))
                for entry in raw_tables
                if isinstance(entry, Mapping) and entry.get("name")
            ]
            raise ValueError(f"ODCS dataset/model {dataset_name!r} not found (available: {names}).")
    else:
        for entry in raw_tables:
            if isinstance(entry, Mapping):
                selected = entry
                break
    if selected is None:
        raise ValueError("ODCS contract contains no valid table schema entry.")

    raw_props = selected.get("properties")
    if not isinstance(raw_props, list):
        raw_props = selected.get("columns", [])
    if not isinstance(raw_props, list):
        raise ValueError("ODCS table entry must contain a 'properties' (or 'columns') list.")

    columns: dict[str, str] = {}
    not_null: set[str] = set()
    unique: set[str] = set()
    primary_key: set[str] = set()
    pii: set[str] = set()
    accepted_values: list[AcceptedValues] = []
    regex_constraints: list[RegexConstraint] = []
    domain_bounds: list[DomainBound] = []

    for raw_prop in raw_props:
        if not isinstance(raw_prop, Mapping):
            continue
        col_name = str(raw_prop.get("name", "")).strip()
        if not col_name:
            continue
        col_type = _odcs_type_to_dataforge(raw_prop)
        if col_type:
            columns[col_name] = col_type
        if raw_prop.get("required") is True:
            not_null.add(col_name)
        if raw_prop.get("unique") is True:
            unique.add(col_name)
        if raw_prop.get("primaryKey") is True:
            primary_key.add(col_name)
            not_null.add(col_name)

        classification = str(raw_prop.get("classification", "")).strip().lower()
        tags = raw_prop.get("tags")
        tag_set = (
            {str(tag).strip().lower() for tag in tags}
            if isinstance(tags, Sequence) and not isinstance(tags, (str, bytes))
            else set()
        )
        if classification in _PII_CLASSIFICATIONS or "pii" in tag_set:
            pii.add(col_name)

        opts = raw_prop.get("logicalTypeOptions")
        opt_map: Mapping[str, Any] = opts if isinstance(opts, Mapping) else {}
        bound = _extract_bounds_from_options(col_name, opt_map)
        if bound is not None:
            domain_bounds.append(bound)
        pattern = opt_map.get("pattern") or raw_prop.get("pattern")
        if isinstance(pattern, str) and pattern:
            regex_constraints.append(RegexConstraint(column=col_name, pattern=pattern))
        enum_vals = _extract_enum_values(
            opt_map.get("enum") or opt_map.get("acceptedValues") or raw_prop.get("enum")
        )
        if enum_vals:
            accepted_values.append(AcceptedValues(column=col_name, values=enum_vals))

        # Property-level quality rules (ODCS v3).
        raw_quality = raw_prop.get("quality")
        if isinstance(raw_quality, list):
            for rule in raw_quality:
                if not isinstance(rule, Mapping):
                    continue
                metric = str(rule.get("metric", "")).strip()
                must_be = rule.get("mustBe")
                args = rule.get("arguments")
                arg_map: Mapping[str, Any] = args if isinstance(args, Mapping) else {}
                if metric == "nullValues" and must_be == 0:
                    not_null.add(col_name)
                elif metric == "duplicateValues" and must_be == 0:
                    unique.add(col_name)
                elif metric == "invalidValues" and must_be == 0:
                    valid_vals = _extract_enum_values(arg_map.get("validValues"))
                    if valid_vals:
                        accepted_values.append(AcceptedValues(column=col_name, values=valid_vals))
                    rule_pattern = arg_map.get("pattern")
                    if isinstance(rule_pattern, str) and rule_pattern:
                        regex_constraints.append(
                            RegexConstraint(column=col_name, pattern=rule_pattern)
                        )

    return Schema(
        columns=columns,
        not_null_columns=frozenset(not_null),
        unique_columns=frozenset(unique),
        primary_key_columns=frozenset(primary_key),
        pii_columns=frozenset(pii),
        accepted_values=tuple(accepted_values),
        regex_constraints=tuple(regex_constraints),
        domain_bounds=tuple(domain_bounds),
    )


def _json_schema_type(raw_type: object) -> tuple[str | None, bool]:
    """Return ``(dataforge_type, allows_null)`` for a JSON Schema ``type`` field."""
    allows_null = False
    chosen: str | None = None
    if isinstance(raw_type, str):
        if raw_type == "null":
            allows_null = True
        else:
            chosen = raw_type
    elif isinstance(raw_type, list):
        non_null = [str(item) for item in raw_type if item != "null"]
        allows_null = "null" in raw_type
        if len(non_null) == 1:
            chosen = non_null[0]
    if chosen is None:
        return None, allows_null
    lowered = chosen.strip().lower()
    if lowered == "integer":
        return "int", allows_null
    if lowered == "number":
        return "float", allows_null
    if lowered == "string":
        return "str", allows_null
    return lowered, allows_null


def schema_from_json_schema(mapping: Mapping[str, Any]) -> Schema:
    """Compile a JSON Schema (Draft 2020-12 / Draft-07) mapping into a DataForge ``Schema``."""
    target: Mapping[str, Any] = mapping
    if target.get("type") == "array" and isinstance(target.get("items"), Mapping):
        target = target["items"]

    raw_props = target.get("properties")
    if not isinstance(raw_props, Mapping) or not raw_props:
        raise ValueError("JSON Schema must define a non-empty 'properties' object.")

    required_raw = target.get("required", [])
    required_set = (
        {str(name) for name in required_raw}
        if isinstance(required_raw, Sequence) and not isinstance(required_raw, (str, bytes))
        else set()
    )

    columns: dict[str, str] = {}
    not_null: set[str] = set()
    unique: set[str] = set()
    primary_key: set[str] = set()
    pii: set[str] = set()
    accepted_values: list[AcceptedValues] = []
    regex_constraints: list[RegexConstraint] = []
    domain_bounds: list[DomainBound] = []

    for raw_name, raw_prop in raw_props.items():
        if not isinstance(raw_prop, Mapping):
            continue
        col_name = str(raw_name)
        df_type, allows_null = _json_schema_type(raw_prop.get("type"))
        if df_type:
            columns[col_name] = df_type
        if col_name in required_set and not allows_null:
            not_null.add(col_name)
        if raw_prop.get("x-dataforge-unique") is True:
            unique.add(col_name)
        if raw_prop.get("x-dataforge-primary-key") is True:
            primary_key.add(col_name)
            not_null.add(col_name)
        if raw_prop.get("x-dataforge-pii") is True:
            pii.add(col_name)

        enum_vals = _extract_enum_values(raw_prop.get("enum"))
        if enum_vals:
            accepted_values.append(AcceptedValues(column=col_name, values=enum_vals))
        elif "const" in raw_prop and raw_prop["const"] is not None:
            accepted_values.append(
                AcceptedValues(column=col_name, values=(str(raw_prop["const"]),))
            )

        pattern = raw_prop.get("pattern")
        if isinstance(pattern, str) and pattern:
            regex_constraints.append(RegexConstraint(column=col_name, pattern=pattern))

        bound = _extract_bounds_from_options(col_name, raw_prop)
        if bound is not None:
            domain_bounds.append(bound)

    return Schema(
        columns=columns,
        not_null_columns=frozenset(not_null),
        unique_columns=frozenset(unique),
        primary_key_columns=frozenset(primary_key),
        pii_columns=frozenset(pii),
        accepted_values=tuple(accepted_values),
        regex_constraints=tuple(regex_constraints),
        domain_bounds=tuple(domain_bounds),
    )


def detect_contract_format(mapping: Mapping[str, Any]) -> Literal["odcs", "json-schema", "dbt"]:
    """Infer whether a parsed contract payload is ODCS, JSON Schema, or a dbt manifest."""
    if str(mapping.get("kind", "")).strip() == "DataContract" or (
        isinstance(mapping.get("apiVersion"), str)
        and str(mapping.get("apiVersion")).startswith("v")
        and (isinstance(mapping.get("schema"), list) or isinstance(mapping.get("dataset"), list))
    ):
        return "odcs"
    if isinstance(mapping.get("nodes"), Mapping) and any(
        isinstance(v, Mapping) and "resource_type" in v for v in mapping["nodes"].values()
    ):
        return "dbt"
    if (
        "$schema" in mapping
        or isinstance(mapping.get("properties"), Mapping)
        or (mapping.get("type") == "array" and isinstance(mapping.get("items"), Mapping))
    ):
        return "json-schema"
    raise ValueError(
        "Could not detect contract format. Pass --format odcs, --format json-schema, or --format dbt."
    )


def import_schema_file(
    path: Path,
    *,
    fmt: ContractFormat = "auto",
    model_name: str | None = None,
) -> tuple[Schema, Literal["odcs", "json-schema", "dbt"]]:
    """Load an ODCS v3 YAML/JSON, JSON Schema, or dbt manifest into a DataForge ``Schema``."""
    text = path.read_text(encoding="utf-8-sig")
    parsed = json.loads(text) if path.suffix.lower() == ".json" else yaml.safe_load(text)
    if not isinstance(parsed, Mapping):
        raise ValueError(f"Contract file '{path}' must decode to a JSON/YAML object.")

    resolved_fmt: Literal["odcs", "json-schema", "dbt"] = (
        detect_contract_format(parsed) if fmt == "auto" else fmt
    )
    if resolved_fmt == "odcs":
        return schema_from_odcs(parsed, dataset_name=model_name), "odcs"
    if resolved_fmt == "json-schema":
        return schema_from_json_schema(parsed), "json-schema"
    if resolved_fmt == "dbt":
        return schema_from_dbt_manifest(parsed, model_name=model_name), "dbt"
    raise ValueError(f"Unsupported contract format: {fmt!r}")
