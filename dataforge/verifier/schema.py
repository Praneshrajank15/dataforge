"""Canonical schema models shared by detectors, safety, and the verifier."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from pydantic import ConfigDict, Field
from pydantic.dataclasses import dataclass

AggregateLiteral = Literal["sum", "avg"]

_CONFIG = ConfigDict(frozen=True)


@dataclass(config=_CONFIG, kw_only=True)
class FunctionalDependency:
    """Declared functional dependency: determinant columns -> dependent column."""

    determinant: tuple[str, ...] = Field(min_length=1)
    dependent: str = Field(min_length=1)
    reference_mapping: tuple[tuple[tuple[str, ...], str], ...] = Field(default_factory=tuple)

    def __post_init__(self) -> None:
        if self.dependent in self.determinant:
            raise ValueError(
                f"Trivial functional dependency rejected: dependent {self.dependent!r} "
                f"cannot appear in determinant {list(self.determinant)!r}."
            )

    def reference_map(self) -> dict[tuple[str, ...], str]:
        """Return the external reference lookup map when present."""
        return dict(self.reference_mapping)


@dataclass(config=_CONFIG, kw_only=True)
class DomainBound:
    """Numeric min/max bounds for a column."""

    column: str = Field(min_length=1)
    min_value: float | None = None
    max_value: float | None = None
    inclusive_min: bool = True
    inclusive_max: bool = True


@dataclass(config=_CONFIG, kw_only=True)
class AcceptedValues:
    """Closed set of allowed values for one column."""

    column: str = Field(min_length=1)
    values: tuple[str, ...] = Field(min_length=1)


@dataclass(config=_CONFIG, kw_only=True)
class RegexConstraint:
    """Regex pattern a string column value must match."""

    column: str = Field(min_length=1)
    pattern: str = Field(min_length=1)


@dataclass(config=_CONFIG, kw_only=True)
class RelationshipConstraint:
    """Single-column referential constraint against another relation."""

    column: str = Field(min_length=1)
    reference: str = Field(min_length=1)
    reference_column: str = Field(min_length=1)


@dataclass(config=_CONFIG, kw_only=True)
class AggregateDependency:
    """Metadata describing a source column used in an aggregate elsewhere."""

    source_column: str = Field(min_length=1)
    target_column: str = Field(min_length=1)
    aggregate: AggregateLiteral
    group_by: tuple[str, ...] = Field(default_factory=tuple)


@dataclass(config=_CONFIG, kw_only=True)
class Schema:
    """Optional declared schema for a dataset."""

    columns: dict[str, str] = Field(default_factory=dict)
    functional_dependencies: tuple[FunctionalDependency, ...] = Field(default_factory=tuple)
    pii_columns: frozenset[str] = Field(default_factory=frozenset)
    primary_key_columns: frozenset[str] = Field(default_factory=frozenset)
    not_null_columns: frozenset[str] = Field(default_factory=frozenset)
    unique_columns: frozenset[str] = Field(default_factory=frozenset)
    accepted_values: tuple[AcceptedValues, ...] = Field(default_factory=tuple)
    regex_constraints: tuple[RegexConstraint, ...] = Field(default_factory=tuple)
    relationships: tuple[RelationshipConstraint, ...] = Field(default_factory=tuple)
    domain_bounds: tuple[DomainBound, ...] = Field(default_factory=tuple)
    aggregate_dependencies: tuple[AggregateDependency, ...] = Field(default_factory=tuple)

    def column_type(self, column: str) -> str | None:
        """Return the declared type for a column, if any."""
        return self.columns.get(column)

    def domain_bounds_for(self, column: str) -> tuple[DomainBound, ...]:
        """Return all domain bounds declared for the given column."""
        return tuple(bound for bound in self.domain_bounds if bound.column == column)

    def accepted_values_for(self, column: str) -> tuple[AcceptedValues, ...]:
        """Return accepted-values constraints declared for the given column."""
        return tuple(rule for rule in self.accepted_values if rule.column == column)

    def regex_constraints_for(self, column: str) -> tuple[RegexConstraint, ...]:
        """Return regex constraints declared for the given column."""
        return tuple(rule for rule in self.regex_constraints if rule.column == column)

    def relationships_for(self, column: str) -> tuple[RelationshipConstraint, ...]:
        """Return relationship constraints declared for the given column."""
        return tuple(rule for rule in self.relationships if rule.column == column)

    def aggregate_dependencies_for(self, column: str) -> tuple[AggregateDependency, ...]:
        """Return aggregate dependencies where the column is the source input."""
        return tuple(
            dependency
            for dependency in self.aggregate_dependencies
            if dependency.source_column == column
        )


_DBT_REF_PATTERN = re.compile(r"""^ref\(\s*['"]([^'"]+)['"]\s*\)$""")


def _lookup_reference_table(
    reference_name: str,
    reference_tables: Mapping[str, Any],
) -> Any | None:
    if reference_name in reference_tables:
        return reference_tables[reference_name]
    match = _DBT_REF_PATTERN.match(reference_name.strip())
    if match:
        inner = match.group(1)
        if inner in reference_tables:
            return reference_tables[inner]
    return None


def _is_non_empty_reference_value(raw: object) -> bool:
    if raw is None:
        return False
    if isinstance(raw, float) and math.isnan(raw):
        return False
    return str(raw).strip() != ""


def _extract_reference_column_domain(
    ref_source: Any,
    reference_column: str,
) -> tuple[str, ...]:
    from dataforge.table import column_names, column_values, read_csv

    table_obj = read_csv(Path(ref_source)) if isinstance(ref_source, (str, Path)) else ref_source
    if isinstance(table_obj, (list, tuple)):
        values = {
            str(row[reference_column]).strip()
            for row in table_obj
            if isinstance(row, Mapping)
            and reference_column in row
            and _is_non_empty_reference_value(row[reference_column])
        }
        return tuple(sorted(values))
    if reference_column not in set(column_names(table_obj)):
        raise ValueError(
            f"Reference column {reference_column!r} not found in reference table "
            f"(available columns: {list(column_names(table_obj))})."
        )
    values = {
        str(val).strip()
        for val in column_values(table_obj, reference_column)
        if _is_non_empty_reference_value(val)
    }
    return tuple(sorted(values))


def resolve_schema_relationships(
    schema: Schema,
    reference_tables: Mapping[str, Any] | None = None,
) -> Schema:
    """Compile resolved ``RelationshipConstraint`` rules into enforceable ``AcceptedValues``.

    Unresolved ``RelationshipConstraint`` declarations remain in
    ``UNENFORCEABLE_CONSTRAINT_KINDS`` and confer zero write authority. When the caller
    supplies ``reference_tables`` (mapping a relation name or ``ref('model')`` target to
    a ``TableLike``, file path, or sequence of row mappings), each resolved foreign-key
    relationship is compiled into an enforceable :class:`AcceptedValues` domain over the
    referenced column's distinct values, checked by both ``SMTVerifier`` and
    ``DirectVerifier`` and projected into ``dataforge.premise/v1``.
    """
    if not reference_tables or not schema.relationships:
        return schema
    accepted = list(schema.accepted_values)
    existing_pairs = {(rule.column, rule.values) for rule in accepted}
    for rel in schema.relationships:
        ref_source = _lookup_reference_table(rel.reference, reference_tables)
        if ref_source is None:
            continue
        allowed = _extract_reference_column_domain(ref_source, rel.reference_column)
        if not allowed:
            raise ValueError(
                f"Reference table {rel.reference!r} column {rel.reference_column!r} contains "
                f"zero non-empty values; refusing to silently drop foreign-key constraint on "
                f"{rel.column!r}."
            )
        if (rel.column, allowed) not in existing_pairs:
            accepted.append(AcceptedValues(column=rel.column, values=allowed))
            existing_pairs.add((rel.column, allowed))
    if len(accepted) == len(schema.accepted_values):
        return schema
    return replace(schema, accepted_values=tuple(accepted))
