"""DirectVerifier: an independently-written constraint checker (N-version diversity).

This is a second, deliberately-diverse implementation of the authoritative
schema-verification specification that the z3-backed
:class:`~dataforge.verifier.smt.SMTVerifier` implements. Where the primary
verifier compiles constraints into an SMT problem and asks a solver, this one
evaluates every constraint by DIRECT table inspection -- set membership,
comparison, and enumeration in plain Python.

The two share only the *specification* (:class:`~dataforge.verifier.schema.Schema`),
the *output contract* (:class:`~dataforge.verifier.result.VerificationResult`), and
the table *accessors* (data I/O). They share NONE of their checking logic and this
module imports NO z3. Cross-checking the two (fail-closed on disagreement) turns
"trust the verifier" into "two independent verifiers agree", so a bug in either
implementation is caught rather than silently trusted.

Scope: this twins the crisp AUTHORITATIVE path (a declared/reviewed schema). The
advisory inferred guard (heuristic, and only ever gating non-auto-applying
plausibility fixes) is intentionally not re-implemented here.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from dataforge.domain.vocabulary import (
    ENCODABLE_FLOAT_TYPES,
    ENCODABLE_INT_TYPES,
    ENCODABLE_STR_TYPES,
)
from dataforge.repairers.base import ProposedFix
from dataforge.table import (
    TableLike,
    cell_value,
    column_names,
    column_values,
    copy_table,
    row_count,
    set_cell_value,
)
from dataforge.verifier.result import VerificationResult, VerificationVerdict
from dataforge.verifier.schema import Schema

_INT_TYPES = ENCODABLE_INT_TYPES
_FLOAT_TYPES = ENCODABLE_FLOAT_TYPES
_STR_TYPES = ENCODABLE_STR_TYPES


def _accept(reason: str) -> VerificationResult:
    return VerificationResult(verdict=VerificationVerdict.ACCEPT, reason=reason)


def _reject(reason: str, unsat_core: tuple[str, ...] = ()) -> VerificationResult:
    return VerificationResult(
        verdict=VerificationVerdict.REJECT, reason=reason, unsat_core=unsat_core
    )


def _unknown(reason: str) -> VerificationResult:
    return VerificationResult(verdict=VerificationVerdict.UNKNOWN, reason=reason)


def _normalize_type(column_type: str | None) -> str:
    return (column_type or "str").strip().lower()


_MAX_DECIMAL_EXPONENT = 1000


def _finite_decimal(value: str | float | int) -> Decimal:
    """Coerce a numeric literal to an exact finite Decimal, rejecting NaN/Inf."""
    text = str(value).strip()
    if not text:
        raise ValueError("empty numeric literal")
    try:
        parsed = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"invalid decimal literal: {value!r}") from exc
    if not parsed.is_finite():
        raise ValueError(f"non-finite decimal literal: {value!r}")
    if abs(parsed.adjusted()) > _MAX_DECIMAL_EXPONENT:
        raise ValueError(f"decimal exponent out of range: {value!r}")
    return parsed


def _typed(value: str, column_type: str) -> int | Decimal | str:
    """Coerce a raw value to its declared type, raising ValueError if it cannot.

    Mirrors the primary verifier's z3 value factories: int columns require an
    integer literal, float/decimal columns an exact finite real, string columns pass through.
    """
    if column_type in _INT_TYPES:
        return int(value)
    if column_type in _FLOAT_TYPES:
        return _finite_decimal(value)
    return str(value)


class DirectVerifier:
    """Independent, z3-free constraint checker (an N-version twin of SMTVerifier)."""

    def __init__(self) -> None:
        self._table_id: int | None = None
        self._str_buckets: dict[
            tuple[str, ...],
            tuple[tuple[int, ...], dict[tuple[str, ...], list[int]]],
        ] = {}
        self._coercion_bad_rows: dict[tuple[str, str, int], tuple[int, ...]] = {}

    def _sync_table(self, df: TableLike) -> None:
        tid = id(df)
        if self._table_id != tid:
            self._str_buckets.clear()
            self._coercion_bad_rows.clear()
            self._table_id = tid

    def _rows_matching_str_det(
        self,
        df: TableLike,
        determinant: tuple[str, ...],
        target: tuple[str, ...],
    ) -> list[int]:
        if hasattr(df, "column_revision"):
            try:
                revs = tuple(int(df.column_revision(col)) for col in determinant)
            except KeyError:
                revs = None
            if revs is not None:
                self._sync_table(df)
                cached = self._str_buckets.get(determinant)
                if cached is not None and cached[0] == revs:
                    return cached[1].get(target, [])
                det_cols = [column_values(df, col) for col in determinant]
                buckets: dict[tuple[str, ...], list[int]] = {}
                if len(det_cols) == 1:
                    col0 = det_cols[0]
                    for r_idx, v0 in enumerate(col0):
                        k: tuple[str, ...] = (v0 if isinstance(v0, str) else str(v0),)
                        b = buckets.get(k)
                        if b is None:
                            buckets[k] = [r_idx]
                        else:
                            b.append(r_idx)
                else:
                    for r_idx in range(row_count(df)):
                        k = tuple(
                            vals[r_idx] if isinstance(vals[r_idx], str) else str(vals[r_idx])
                            for vals in det_cols
                        )
                        b = buckets.get(k)
                        if b is None:
                            buckets[k] = [r_idx]
                        else:
                            b.append(r_idx)
                self._str_buckets[determinant] = (revs, buckets)
                return buckets.get(target, [])
        det_cols = [column_values(df, col) for col in determinant]
        return [
            r_idx
            for r_idx in range(row_count(df))
            if all(
                (vals[r_idx] if isinstance(vals[r_idx], str) else str(vals[r_idx])) == exp
                for vals, exp in zip(det_cols, target, strict=True)
            )
        ]

    def verify(
        self,
        df: TableLike,
        fixes: list[ProposedFix],
        schema: Schema | None = None,
        *,
        verification_schema: Schema | None = None,
    ) -> VerificationResult:
        """Verify one or more fixes against the working dataframe by direct evaluation.

        Dispatch mirrors ``SMTVerifier.verify``: with no authoritative ``schema``
        only structural checks run (the advisory inferred guard is out of scope
        for this diverse checker); with a schema, fixes are verified sequentially
        against a working copy.
        """
        if schema is None:
            total_rows = row_count(df)
            columns = set(column_names(df))
            for proposed in fixes:
                if proposed.fix.row < 0 or proposed.fix.row >= total_rows:
                    return _reject(f"Row {proposed.fix.row} is out of bounds for the input file.")
                if proposed.fix.column not in columns:
                    return _reject(
                        f"Column '{proposed.fix.column}' does not exist in the input file."
                    )
            return _accept("All proposed fixes passed structural verification (direct).")

        total_rows = row_count(df)
        columns = set(column_names(df))
        staged_targets: dict[tuple[int, str], str] = {}
        for proposed in fixes:
            fix = proposed.fix
            if fix.operation != "update":
                return _reject("Only cell updates are supported by the verifier.")
            if fix.row < 0 or fix.row >= total_rows:
                return _reject(f"Row {fix.row} is out of bounds for the input file.")
            if fix.column not in columns:
                return _reject(f"Column '{fix.column}' does not exist in the input file.")
            target = (fix.row, fix.column)
            if target in staged_targets and staged_targets[target] != fix.new_value:
                return _reject(
                    f"Conflicting candidate updates for row {fix.row}, column '{fix.column}'."
                )
            staged_targets[target] = fix.new_value

        if len(fixes) <= 1:
            for proposed in fixes:
                result = self._verify_fix(df, schema, proposed)
                if result.verdict != VerificationVerdict.ACCEPT:
                    return result
            return _accept("All proposed fixes passed the direct verifier.")

        working_df = copy_table(df)
        for (fix_row, fix_col), new_val in staged_targets.items():
            set_cell_value(working_df, fix_row, fix_col, new_val)

        if any(f.provenance != "deterministic" for f in fixes):
            for proposed in fixes:
                if proposed.provenance == "deterministic":
                    continue
                for fd in schema.functional_dependencies:
                    is_dependent = proposed.fix.column == fd.dependent
                    is_determinant = proposed.fix.column in fd.determinant
                    if not (is_dependent or is_determinant):
                        continue
                    if not all(col in columns for col in (*fd.determinant, fd.dependent)):
                        continue
                    try:
                        key_source_df = working_df if is_dependent else df
                        det_types = tuple(
                            _normalize_type(schema.column_type(col)) for col in fd.determinant
                        )
                        if all(dtype in _STR_TYPES for dtype in det_types):
                            str_key = tuple(
                                cell_value(key_source_df, proposed.fix.row, col)
                                for col in fd.determinant
                            )
                            pre_group_rows = self._rows_matching_str_det(
                                df, tuple(fd.determinant), str_key
                            )
                        else:
                            target_key = tuple(
                                _typed(
                                    cell_value(key_source_df, proposed.fix.row, col),
                                    dtype,
                                )
                                for col, dtype in zip(fd.determinant, det_types, strict=True)
                            )
                            pre_group_rows = [
                                r
                                for r in range(total_rows)
                                if tuple(
                                    _typed(
                                        cell_value(df, r, col),
                                        dtype,
                                    )
                                    for col, dtype in zip(fd.determinant, det_types, strict=True)
                                )
                                == target_key
                            ]
                    except (TypeError, ValueError):
                        continue
                    min_group_size = 1 if is_dependent else 2
                    touched_in_group = {
                        r
                        for r in pre_group_rows
                        if any(
                            (r, col) in staged_targets for col in (*fd.determinant, fd.dependent)
                        )
                    }
                    if len(pre_group_rows) >= min_group_size and len(touched_in_group) == len(
                        pre_group_rows
                    ):
                        det_label = "+".join(fd.determinant)
                        return _reject(
                            f"Untrusted batch overwrites all rows in functional dependency "
                            f"{list(fd.determinant)} -> '{fd.dependent}' without an unmodified witness row.",
                            (f"fd::{det_label}::{fd.dependent}::row::{proposed.fix.row}",),
                        )

        for proposed in fixes:
            result = self._verify_fix(working_df, schema, proposed)
            if result.verdict != VerificationVerdict.ACCEPT:
                return result
        return _accept("All proposed fixes passed the direct verifier.")

    def _verify_fix(
        self, df: TableLike, schema: Schema, proposed: ProposedFix
    ) -> VerificationResult:
        fix = proposed.fix
        if fix.operation != "update":
            return _reject("Only cell updates are supported by the verifier.")
        total_rows = row_count(df)
        if fix.row < 0 or fix.row >= total_rows:
            return _reject(f"Row {fix.row} is out of bounds for the input file.")
        columns = set(column_names(df))
        if fix.column not in columns:
            return _reject(f"Column '{fix.column}' does not exist in the input file.")

        column = fix.column
        new_value = fix.new_value

        relevant_fds = tuple(
            fd
            for fd in schema.functional_dependencies
            if (column == fd.dependent or column in fd.determinant)
            and all(col in columns for col in (*fd.determinant, fd.dependent))
        )
        relevant_columns = {column}
        for fd in relevant_fds:
            relevant_columns.update(fd.determinant)
            relevant_columns.add(fd.dependent)

        # Type-encoding parity: an unsupported declared type, or any value in a
        # relevant column that cannot be coerced to it, is UNKNOWN (the primary
        # verifier likewise cannot encode it). ``new_value`` substitutes its cell.
        def read(index: int, col: str) -> str:
            if index == fix.row and col == column:
                return new_value
            return cell_value(df, index, col)

        for col in sorted(relevant_columns):
            ctype = _normalize_type(schema.column_type(col))
            if ctype not in _INT_TYPES | _FLOAT_TYPES | _STR_TYPES:
                return _unknown(f"Unsupported schema type '{ctype}' for column '{col}'.")
            if ctype in _STR_TYPES:
                continue
            if col == column:
                try:
                    _typed(new_value, ctype)
                except (TypeError, ValueError):
                    return _unknown(f"Could not encode value for column '{col}' as type '{ctype}'.")
            if hasattr(df, "column_revision"):
                self._sync_table(df)
                rev = int(df.column_revision(col))
                ckey = (col, ctype, rev)
                bad_indices = self._coercion_bad_rows.get(ckey)
                if bad_indices is None:
                    found: list[int] = []
                    for index, raw_val in enumerate(column_values(df, col)):
                        try:
                            _typed(
                                raw_val if isinstance(raw_val, str) else str(raw_val),
                                ctype,
                            )
                        except (TypeError, ValueError):
                            found.append(index)
                            if len(found) >= 2:
                                break
                    bad_indices = tuple(found)
                    self._coercion_bad_rows[ckey] = bad_indices
                for bad_idx in bad_indices:
                    if col == column and bad_idx == fix.row:
                        continue
                    return _unknown(f"Could not encode value for column '{col}' as type '{ctype}'.")
            else:
                col_vals = column_values(df, col)
                for index in range(total_rows):
                    val_to_check = (
                        new_value
                        if (index == fix.row and col == column)
                        else (
                            col_vals[index]
                            if isinstance(col_vals[index], str)
                            else str(col_vals[index])
                        )
                    )
                    try:
                        _typed(val_to_check, ctype)
                    except (TypeError, ValueError):
                        return _unknown(
                            f"Could not encode value for column '{col}' as type '{ctype}'."
                        )

        ctype = _normalize_type(schema.column_type(column))
        if schema.domain_bounds_for(column):
            try:
                _finite_decimal(new_value)
                for bound in schema.domain_bounds_for(column):
                    if bound.min_value is not None:
                        _finite_decimal(bound.min_value)
                    if bound.max_value is not None:
                        _finite_decimal(bound.max_value)
            except (TypeError, ValueError):
                return _unknown(
                    f"Could not encode value '{new_value}' for column '{column}' as numeric for domain bound."
                )

        # NOT NULL / PRIMARY KEY not-null (string columns only, mirroring primary).
        if (column in schema.not_null_columns or column in schema.primary_key_columns) and (
            ctype in _STR_TYPES and new_value == ""
        ):
            return _reject(
                f"Value for column '{column}' must not be empty.",
                (f"not_null::{column}::row::{fix.row}",),
            )

        # UNIQUE / PRIMARY KEY uniqueness: candidate distinct from all other rows.
        if column in schema.unique_columns or column in schema.primary_key_columns:
            typed_new = _typed(new_value, ctype)
            col_vals = column_values(df, column)
            for index in range(total_rows):
                if index == fix.row:
                    continue
                raw_cell = (
                    col_vals[index] if isinstance(col_vals[index], str) else str(col_vals[index])
                )
                if _typed(raw_cell, ctype) == typed_new:
                    return _reject(
                        f"Value for column '{column}' must be unique.",
                        (f"unique::{column}::row::{fix.row}",),
                    )

        # ACCEPTED VALUES: candidate must belong to the closed set (per declared type).
        for accepted_rule in schema.accepted_values_for(column):
            if not accepted_rule.values:
                continue
            if ctype in _STR_TYPES:
                if new_value not in accepted_rule.values:
                    return _reject(
                        f"Value for column '{column}' is not in the accepted set.",
                        (f"accepted_values::{column}::row::{fix.row}",),
                    )
            else:
                try:
                    allowed = {_typed(value, ctype) for value in accepted_rule.values}
                except (TypeError, ValueError):
                    return _unknown(
                        f"Could not encode accepted values for column '{column}' as type '{ctype}'."
                    )
                if _typed(new_value, ctype) not in allowed:
                    return _reject(
                        f"Value for column '{column}' is not in the accepted set.",
                        (f"accepted_values::{column}::row::{fix.row}",),
                    )

        # REGEX: candidate string must fully match the declared pattern.
        for regex_rule in schema.regex_constraints_for(column):
            try:
                matches = re.fullmatch(regex_rule.pattern, new_value) is not None
            except re.error as exc:
                return _unknown(f"Invalid regex constraint for column '{column}': {exc}")
            if not matches:
                return _reject(
                    f"Value for column '{column}' does not match the required pattern.",
                    (f"regex::{column}::row::{fix.row}",),
                )

        # DOMAIN BOUNDS: numeric range with inclusive/exclusive endpoints.
        for bound in schema.domain_bounds_for(column):
            numeric = _finite_decimal(new_value)
            if bound.min_value is not None:
                min_dec = _finite_decimal(bound.min_value)
                below = numeric < min_dec if bound.inclusive_min else (numeric <= min_dec)
                if below:
                    return _reject(
                        f"Value {numeric} for column '{column}' is below the minimum.",
                        (f"domain::{column}::min::row::{fix.row}",),
                    )
            if bound.max_value is not None:
                max_dec = _finite_decimal(bound.max_value)
                above = numeric > max_dec if bound.inclusive_max else (numeric >= max_dec)
                if above:
                    return _reject(
                        f"Value {numeric} for column '{column}' is above the maximum.",
                        (f"domain::{column}::max::row::{fix.row}",),
                    )

        # FUNCTIONAL DEPENDENCIES: for the candidate row, any other row that agrees
        # on the determinant must agree on the dependent. When the FD carries an
        # external reference_mapping (governed gazetteer), the candidate row's
        # determinant tuple must also map to the exact reference dependent value.
        for fd in relevant_fds:
            dep_type = _normalize_type(schema.column_type(fd.dependent))
            det_types = {det: _normalize_type(schema.column_type(det)) for det in fd.determinant}
            candidate_det = {
                det: _typed(read(fix.row, det), det_types[det]) for det in fd.determinant
            }
            candidate_dep = _typed(read(fix.row, fd.dependent), dep_type)
            if fd.reference_mapping:
                ref_map = fd.reference_map()
                raw_det_tuple = tuple(read(fix.row, det).strip() for det in fd.determinant)
                if all(part != "" for part in raw_det_tuple):
                    expected_ref_raw = ref_map.get(raw_det_tuple)
                    label = "+".join(fd.determinant)
                    if expected_ref_raw is None:
                        return _reject(
                            f"Functional dependency {label} -> {fd.dependent} reference key not found.",
                            (f"fd::{label}::{fd.dependent}::row::{fix.row}",),
                        )
                    try:
                        expected_ref_typed = _typed(expected_ref_raw, dep_type)
                    except (TypeError, ValueError):
                        return _unknown(
                            f"Could not encode reference value for column '{fd.dependent}' as type '{dep_type}'."
                        )
                    if candidate_dep != expected_ref_typed:
                        return _reject(
                            f"Functional dependency {label} -> {fd.dependent} violated against reference mapping.",
                            (f"fd::{label}::{fd.dependent}::row::{fix.row}",),
                        )
            dep_col_vals = column_values(df, fd.dependent)
            if all(det_types[det] in _STR_TYPES for det in fd.determinant):
                target_str_tuple = tuple(str(candidate_det[det]) for det in fd.determinant)
                matching_rows = self._rows_matching_str_det(
                    df, tuple(fd.determinant), target_str_tuple
                )
                for index in matching_rows:
                    if index == fix.row:
                        continue
                    raw_dep = (
                        dep_col_vals[index]
                        if isinstance(dep_col_vals[index], str)
                        else str(dep_col_vals[index])
                    )
                    if _typed(raw_dep, dep_type) != candidate_dep:
                        label = "+".join(fd.determinant)
                        return _reject(
                            f"Functional dependency {label} -> {fd.dependent} violated.",
                            (f"fd::{label}::{fd.dependent}::row::{fix.row}",),
                        )
            else:
                for index in range(total_rows):
                    if index == fix.row:
                        continue
                    same_determinant = all(
                        _typed(read(index, det), det_types[det]) == candidate_det[det]
                        for det in fd.determinant
                    )
                    if (
                        same_determinant
                        and _typed(read(index, fd.dependent), dep_type) != candidate_dep
                    ):
                        label = "+".join(fd.determinant)
                        return _reject(
                            f"Functional dependency {label} -> {fd.dependent} violated.",
                            (f"fd::{label}::{fd.dependent}::row::{fix.row}",),
                        )

        return _accept("The candidate fix satisfied all tracked verifier constraints (direct).")
