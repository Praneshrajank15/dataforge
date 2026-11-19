"""Z3-backed candidate verifier for Week 3 repairs."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from threading import local
from typing import Any, Final
from weakref import ref

from z3 import (  # type: ignore[import-untyped]
    And,
    Bool,
    Function,
    Implies,
    IntSort,
    IntVal,
    RealSort,
    RealVal,
    Solver,
    StringSort,
    StringVal,
    ToReal,
    sat,
    unknown,
    unsat,
)

from dataforge.domain.vocabulary import ENCODABLE_FLOAT_TYPES, ENCODABLE_INT_TYPES
from dataforge.fd_index import DeterminantGroupIndex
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
from dataforge.verifier.explain import explain_unsat_core
from dataforge.verifier.inferred import inferred_value_violation
from dataforge.verifier.result import VerificationResult, VerificationVerdict
from dataforge.verifier.schema import DomainBound, FunctionalDependency, Schema

Z3ExprFactory = Callable[[Any], Any]
Z3ValueFactory = Callable[[str], Any]

#: Solver budget in milliseconds. 200 ms was hard-coded and unreachable: no CLI flag, no
#: environment variable, no config key, and ``SMTVerifier.verify`` does not forward the
#: parameter. That made it a coverage knob no operator could turn -- on a 1,000-row table the
#: whole-table encoding exhausted it on every fix, and a budget-exhausted UNKNOWN is collapsed to
#: REJECT by ``differential_verify``, so repairs were being dropped by a timeout nobody could see
#: or raise. The encoding is now scoped, which is the real fix; this makes the budget adjustable
#: for the cases scoping does not reach.
_TIMEOUT_ENV_VAR: Final[str] = "DATAFORGE_SMT_TIMEOUT_MS"
_DEFAULT_TIMEOUT_MS: Final[int] = 200
_MAX_DECIMAL_EXPONENT: Final[int] = 1000

_INT_SORT: Final[Any] = IntSort()
_REAL_SORT: Final[Any] = RealSort()
_STRING_SORT: Final[Any] = StringSort()
_FUNC_DECL_CACHE: dict[tuple[str, str], Any] = {}


def _cached_column_function(function_name: str, column_type: str) -> Any:
    key = (function_name, column_type)
    func = _FUNC_DECL_CACHE.get(key)
    if func is None:
        if column_type in ENCODABLE_INT_TYPES:
            func = Function(function_name, _INT_SORT, _INT_SORT)
        elif column_type in ENCODABLE_FLOAT_TYPES:
            func = Function(function_name, _INT_SORT, _REAL_SORT)
        else:
            func = Function(function_name, _INT_SORT, _STRING_SORT)
        _FUNC_DECL_CACHE[key] = func
    return func


def _parse_finite_decimal(raw: str | float | int) -> Decimal:
    """Parse an exact finite Decimal, rejecting NaN/Infinity and extreme exponents."""
    text = str(raw).strip()
    if not text:
        raise ValueError("Empty numeric literal.")
    try:
        parsed = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid numeric literal: {raw!r}") from exc
    if not parsed.is_finite():
        raise ValueError(f"Non-finite numeric literal: {raw!r}")
    if abs(parsed.adjusted()) > _MAX_DECIMAL_EXPONENT:
        raise ValueError(f"Numeric exponent out of supported range: {raw!r}")
    return parsed


def _canonical_value_key(raw: str, column_type: str) -> object:
    """Return a type-aware equivalence key matching Z3 IntSort / RealSort / StringSort."""
    if column_type in ENCODABLE_INT_TYPES:
        return int(raw)
    if column_type in ENCODABLE_FLOAT_TYPES:
        dec = _parse_finite_decimal(raw)
        return Decimal(0) if dec == 0 else dec.normalize()
    return raw


def _default_timeout_ms() -> int:
    """Return the configured solver budget, falling back to the documented default.

    Read per instance rather than at import, so a test or an operator can change it without
    reloading the module. A malformed or non-positive value falls back rather than raising: a
    verifier that refuses to start because an environment variable is wrong would fail *open*
    relative to the operator's intent, and the safe reading of "unset or nonsense" is "default".
    """
    raw = os.environ.get(_TIMEOUT_ENV_VAR)
    if raw is None:
        return _DEFAULT_TIMEOUT_MS
    try:
        parsed = int(raw)
    except ValueError:
        return _DEFAULT_TIMEOUT_MS
    return parsed if parsed > 0 else _DEFAULT_TIMEOUT_MS


@contextmanager
def _fresh_solver(timeout_ms: int) -> Iterator[Solver]:
    solver = Solver()
    solver.set(timeout=timeout_ms, unsat_core=True)
    yield solver


@dataclass(frozen=True)
class _ColumnEncoding:
    """Z3 encoding helpers for one column."""

    name: str
    column_type: str
    function: Z3ExprFactory
    value_factory: Z3ValueFactory
    #: The pure-Python part of ``value_factory``: the coercion that can actually fail, with no z3
    #: involved. ``None`` means the column type cannot fail to coerce.
    #:
    #: This exists because the parity sweep below runs over EVERY row of every relevant column,
    #: and calling ``value_factory`` there built one z3 AST node per cell -- measured at 153,480
    #: ``StringVal`` calls over 15 fixes on hospital, 40% of verification cost, to answer a
    #: question no solver is needed for. For a ``str`` column it was worse than wasteful: every
    #: cell is already a string, so ``str(raw)`` cannot raise and the check was incapable of
    #: failing on all 20 of hospital's columns.
    python_coercion: Callable[[str], object] | None


class _SymbolicTerms:
    """Immutable Z3 terms that can be reused across updates to the same table."""

    def __init__(self) -> None:
        self.rows: dict[int, Any] = {}
        self.cells: dict[tuple[str, str, int], Any] = {}
        self.literals: dict[str, dict[str, Any]] = {}


class SchemaToSMT:
    """Compile candidate-local constraints from a schema and working dataframe.

    Only the rows a constraint's verdict can actually depend on are encoded. Until 2026-08-29
    every cell of every relevant column was asserted as a ground equality, which made one
    verification cost ``4 x relevant_columns x rows`` z3 AST nodes regardless of what the
    constraints looked at. Measured on ``hospital`` (1,000 rows, 53 oracle FDs): 10,000 ground
    assertions and roughly 40,000 AST nodes for a single fix, at **1,192 ms**, returning
    **UNKNOWN on 60 of 60** real proposals -- against ``DirectVerifier``'s 29.9 ms for a real
    verdict. Holding the fix constant and dropping the solver budget to 1 ms still cost 618 ms,
    so that part was never solving: it was Python-side AST construction, which no timeout can
    remove.

    The footprint of each constraint is small and knowable:

    * ``FD X -> Y``: only rows whose determinant tuple equals the candidate's **post-fix**
      tuple. Rows in other groups cannot change the verdict. When the fix targets a determinant
      column the row moves groups, so the post-fix tuple is the one that matters.
    * ``UNIQUE`` / ``PRIMARY KEY``: only rows already holding the candidate's new value. Rows
      holding anything else satisfy the disequality by construction, so asserting them adds
      ``rows``-many tautologies.
    * domain bounds, accepted values, NOT NULL, regex: the candidate row alone.

    Two further consequences, both deliberate:

    * The FD constraint was a ``ForAll`` over an unbounded integer, which leaves the decidable
      fragment -- z3's own guide warns that quantifier reasoning is undecidable and that it will
      "likely diverge" on satisfiable formulas with no finite model. Because the footprint is now
      an explicit finite row set, it is expanded into a conjunction of implications instead. That
      is the same transformation z3's documentation uses to argue decidability for bounded
      quantifiers, and it removes the UNKNOWN.
    * The tracked labels are unchanged, so ``explain_unsat_core`` and every unsat-core assertion
      in the suite keep working. This changes what is asserted, never what a verdict means.
    """

    def __init__(
        self,
        schema: Schema,
        df: TableLike,
        *,
        timeout_ms: int | None = None,
        group_index: DeterminantGroupIndex | None = None,
        coercion_cache: dict[tuple[int, str, str, int], tuple[tuple[int, str], ...]] | None = None,
        _terms: _SymbolicTerms | None = None,
        _solver_scope: Callable[[int], AbstractContextManager[Solver]] = _fresh_solver,
    ) -> None:
        self._schema = schema
        self._df = df
        self._timeout_ms = _default_timeout_ms() if timeout_ms is None else timeout_ms
        self._column_cache: dict[str, list[Any]] = {}
        self._coercion_cache = coercion_cache
        self._shared_terms = _terms
        self._solver_scope = _solver_scope
        if group_index is not None:
            self._group_index = group_index
        else:
            self._group_index = DeterminantGroupIndex(
                lambda _df, column: self._column(column),
                cache_groups=False,
            )

    def _column(self, column: str) -> list[Any]:
        """Return one column's values, materialised once per verifier instance."""
        cached = self._column_cache.get(column)
        if cached is None:
            cached = column_values(self._df, column)
            self._column_cache[column] = cached
        return cached

    def _post_fix_value(self, row: int, column: str, proposed_fix: ProposedFix) -> str:
        """Return a cell as it would read after the candidate fix is applied."""
        if row == proposed_fix.fix.row and column == proposed_fix.fix.column:
            return proposed_fix.fix.new_value
        return str(self._column(column)[row])

    def _fd_peer_rows(
        self,
        fd: FunctionalDependency,
        proposed_fix: ProposedFix,
    ) -> list[int]:
        """Return one representative row per distinct dependent value in the determinant group.

        These are the rows whose dependent value can witness a violation. A row in a different
        determinant group is unconstrained by this FD relative to the candidate, so encoding it can
        only add work.

        The grouping comes from ``DeterminantGroupIndex`` so it is one pass per determinant per
        pass, not one scan per fix. Note the post-fix substitution: when the fix targets a
        determinant column the row moves groups, so the tuple that matters is the one it will have
        *after* the write, not the one it has now.

        **Peers are then deduplicated by dependent value.** Every peer shares the determinant by
        construction, so the constraint each contributes reduces to
        ``dependent(candidate) == dependent(peer)``. Two peers holding the same dependent value
        therefore assert the identical fact, and z3's documentation states that in SMT 2.0 "the goal
        is the conjunction of all assertions" -- so dropping a duplicate conjunct is
        semantics-preserving by construction, not an approximation. On hospital's oracle premise
        some determinant groups run to hundreds of rows over a handful of distinct dependent values,
        and this is where that ratio is paid back. It shrinks the footprint as well as the
        constraint, because a peer that is not encoded needs no ground value either.
        """
        candidate_row = proposed_fix.fix.row
        determinant = tuple(fd.determinant)
        det_types = tuple(
            (self._schema.column_type(col) or "str").strip().lower() for col in determinant
        )
        dep_type = (self._schema.column_type(fd.dependent) or "str").strip().lower()
        if all(dtype in {"str", "string"} for dtype in det_types):
            target = tuple(
                self._post_fix_value(candidate_row, column, proposed_fix) for column in determinant
            )
            rows = self._group_index.rows_for_key(self._df, determinant, target)
        else:
            target_typed = tuple(
                _canonical_value_key(
                    self._post_fix_value(candidate_row, col, proposed_fix),
                    dtype,
                )
                for col, dtype in zip(determinant, det_types, strict=True)
            )
            rows = [
                index
                for index in range(row_count(self._df))
                if tuple(
                    _canonical_value_key(
                        self._post_fix_value(index, col, proposed_fix),
                        dtype,
                    )
                    for col, dtype in zip(determinant, det_types, strict=True)
                )
                == target_typed
            ]
        representatives: dict[object, int] = {}
        for index in rows:
            if index == candidate_row:
                continue
            value = _canonical_value_key(
                self._post_fix_value(index, fd.dependent, proposed_fix),
                dep_type,
            )
            representatives.setdefault(value, index)
        return sorted(representatives.values())

    def _unique_peer_rows(self, column: str, proposed_fix: ProposedFix) -> list[int]:
        """Return rows already holding the candidate's new value, excluding the candidate.

        Any other row satisfies the disequality under the ground assignment, so asserting it
        would be a tautology. Dropping tautologies cannot change satisfiability.
        """
        candidate_row = proposed_fix.fix.row
        new_value = proposed_fix.fix.new_value
        values = self._column(column)
        ctype = (self._schema.column_type(column) or "str").strip().lower()
        if ctype in {"str", "string"}:
            return [
                index
                for index in range(row_count(self._df))
                if index != candidate_row and str(values[index]) == new_value
            ]
        target_key = _canonical_value_key(new_value, ctype)
        return [
            index
            for index in range(row_count(self._df))
            if index != candidate_row
            and _canonical_value_key(str(values[index]), ctype) == target_key
        ]

    def verify_fix(self, proposed_fix: ProposedFix) -> VerificationResult:
        """Return whether a candidate fix satisfies schema constraints."""
        if proposed_fix.fix.operation != "update":
            return VerificationResult(
                verdict=VerificationVerdict.REJECT,
                reason="Only cell updates are supported by the verifier.",
            )

        row = proposed_fix.fix.row
        column = proposed_fix.fix.column
        if row < 0 or row >= row_count(self._df):
            return VerificationResult(
                verdict=VerificationVerdict.REJECT,
                reason=f"Row {row} is out of bounds for the input file.",
            )
        available_columns = set(column_names(self._df))
        if column not in available_columns:
            return VerificationResult(
                verdict=VerificationVerdict.REJECT,
                reason=f"Column '{column}' does not exist in the input file.",
            )

        relevant_columns = {column}
        relevant_fds = tuple(
            fd
            for fd in self._schema.functional_dependencies
            if (column == fd.dependent or column in fd.determinant)
            and all(col in available_columns for col in (*fd.determinant, fd.dependent))
        )
        for fd in relevant_fds:
            relevant_columns.update(fd.determinant)
            relevant_columns.add(fd.dependent)

        self._terms = self._shared_terms if self._shared_terms is not None else _SymbolicTerms()
        self._referenced_cells: set[tuple[str, int]] = {(column, row)}
        try:
            encodings = {
                name: self._build_column_encoding(name) for name in sorted(relevant_columns)
            }
        except ValueError as exc:
            return VerificationResult(
                verdict=VerificationVerdict.UNKNOWN,
                reason=str(exc),
            )

        # Type-encoding parity with DirectVerifier, which is NOT part of the footprint argument
        # and must not be scoped away. ``direct.py`` returns UNKNOWN when any value in a relevant
        # column cannot be coerced to its declared type, on the stated grounds that "the primary
        # verifier likewise cannot encode it". That was true while every cell was encoded. Scoping
        # the encoding made it false, and the two verifiers diverged: with an uncoercible value in
        # a row outside the footprint, SMT returned ACCEPT while Direct returned UNKNOWN. The
        # differential caught it and failed closed, so nothing unsound could be written -- but two
        # independently-written verifiers disagreeing on an input class is precisely what the
        # N-version design exists to prevent, and the equivalence property missed it because its
        # tables are 2-4 rows of well-typed values.
        #
        # So coercibility is checked over the WHOLE relevant column, deliberately, while only the
        # footprint is asserted into the solver.
        #
        # It is checked with ``python_coercion`` -- ``int`` or ``float`` -- and NOT with
        # ``value_factory``. Using the latter built a z3 AST node per cell: 153,480 ``StringVal``
        # calls over 15 fixes on hospital, 40% of verification cost, for a question that needs no
        # solver. A ``str`` column skips the loop entirely because ``str`` is total, so the check
        # could never have failed on any of hospital's 20 columns.
        #
        # Whether holding a provable repair because an unrelated row holds garbage is the RIGHT
        # semantics is a separate question. Arguably SMT's scoped ACCEPT was the better answer and
        # Direct is the over-conservative one. That is a deliberate coverage change and belongs in
        # its own pre-registered decision, not smuggled in as a side effect of a speedup.
        for name, encoding in encodings.items():
            coerce_value = encoding.python_coercion
            if coerce_value is None:
                continue
            if name == column:
                try:
                    coerce_value(proposed_fix.fix.new_value)
                except (TypeError, ValueError):
                    return VerificationResult(
                        verdict=VerificationVerdict.UNKNOWN,
                        reason=(
                            f"Could not encode value '{proposed_fix.fix.new_value}' for column "
                            f"'{name}' as type '{encoding.column_type}'."
                        ),
                    )
            if self._coercion_cache is not None and hasattr(self._df, "column_revision"):
                rev = int(self._df.column_revision(name))
                cache_key = (id(self._df), name, encoding.column_type, rev)
                bad_entries = self._coercion_cache.get(cache_key)
                if bad_entries is None:
                    found_bad: list[tuple[int, str]] = []
                    for index, val in enumerate(self._column(name)):
                        raw_cell = val if isinstance(val, str) else str(val)
                        try:
                            coerce_value(raw_cell)
                        except (TypeError, ValueError):
                            found_bad.append((index, raw_cell))
                            if len(found_bad) >= 2:
                                break
                    bad_entries = tuple(found_bad)
                    self._coercion_cache[cache_key] = bad_entries
                for bad_idx, bad_raw in bad_entries:
                    if name == column and bad_idx == row:
                        continue
                    return VerificationResult(
                        verdict=VerificationVerdict.UNKNOWN,
                        reason=(
                            f"Could not encode value '{bad_raw}' for column '{name}' "
                            f"as type '{encoding.column_type}'."
                        ),
                    )
            else:
                values = self._column(name)
                for index in range(len(values)):
                    raw = self._post_fix_value(index, name, proposed_fix)
                    try:
                        coerce_value(raw)
                    except (TypeError, ValueError):
                        return VerificationResult(
                            verdict=VerificationVerdict.UNKNOWN,
                            reason=(
                                f"Could not encode value '{raw}' for column '{name}' "
                                f"as type '{encoding.column_type}'."
                            ),
                        )

        if self._schema.domain_bounds_for(column):
            try:
                _parse_finite_decimal(proposed_fix.fix.new_value)
                for bound in self._schema.domain_bounds_for(column):
                    if bound.min_value is not None:
                        _parse_finite_decimal(bound.min_value)
                    if bound.max_value is not None:
                        _parse_finite_decimal(bound.max_value)
            except (TypeError, ValueError):
                return VerificationResult(
                    verdict=VerificationVerdict.UNKNOWN,
                    reason=(
                        f"Could not encode value '{proposed_fix.fix.new_value}' for column "
                        f"'{column}' as numeric for domain bound."
                    ),
                )

        # The footprint: the candidate row, plus each relevant FD's determinant group, plus any
        # row already holding the candidate value where uniqueness applies. Everything outside
        # this set is provably unable to change the verdict.
        fd_peers = {fd: self._fd_peer_rows(fd, proposed_fix) for fd in relevant_fds}
        uniqueness_applies = (
            column in self._schema.unique_columns or column in self._schema.primary_key_columns
        )
        unique_peers = self._unique_peer_rows(column, proposed_fix) if uniqueness_applies else []
        tracked: list[tuple[Any, Any]] = []

        for column_name in sorted(
            schema_column
            for schema_column in (
                set(self._schema.not_null_columns)
                | set(self._schema.primary_key_columns)
                | set(self._schema.unique_columns)
                | {rule.column for rule in self._schema.accepted_values}
                | {rule.column for rule in self._schema.regex_constraints}
            )
            if schema_column == column
        ):
            if column_name in self._schema.not_null_columns:
                self._track_not_null(tracked, encodings[column_name], proposed_fix)
            if column_name in self._schema.primary_key_columns:
                self._track_not_null(
                    tracked,
                    encodings[column_name],
                    proposed_fix,
                    label_prefix="primary_key_not_null",
                )
                self._track_unique(
                    tracked,
                    encodings[column_name],
                    proposed_fix,
                    unique_peers,
                    label_prefix="primary_key_unique",
                )
            if column_name in self._schema.unique_columns:
                self._track_unique(tracked, encodings[column_name], proposed_fix, unique_peers)
            for rule in self._schema.accepted_values_for(column_name):
                try:
                    self._track_accepted_values(
                        tracked,
                        encodings[column_name],
                        proposed_fix,
                        rule.values,
                    )
                except ValueError as exc:
                    return VerificationResult(
                        verdict=VerificationVerdict.UNKNOWN,
                        reason=str(exc),
                    )
            regex_result = self._check_regex_constraints(column_name, proposed_fix)
            if regex_result is not None:
                return regex_result

        for bound in self._schema.domain_bounds_for(column):
            self._track_domain_bound(tracked, encodings[column], proposed_fix, bound)

        for fd in relevant_fds:
            self._track_fd_constraint(tracked, encodings, proposed_fix, fd, fd_peers[fd])

        # Distinct column names such as "A B" and "A_B" can resolve to the same Z3
        # function. Keep the full footprint in that case, where even omitted cells
        # could impose contradictory assignments on a shared function application.
        if len({name.replace(" ", "_") for name in encodings}) < len(encodings):
            relevant_rows = {row, *unique_peers}
            for peers in fd_peers.values():
                relevant_rows.update(peers)
            ordered_rows = sorted(relevant_rows)
            cells = [(name, index) for name in encodings for index in ordered_rows]
        else:
            cells = sorted(self._referenced_cells)

        with self._solver_scope(self._timeout_ms) as solver:
            try:
                self._add_value_assignments(solver, encodings, proposed_fix, cells)
            except ValueError as exc:
                return VerificationResult(
                    verdict=VerificationVerdict.UNKNOWN,
                    reason=str(exc),
                )
            for formula, label in tracked:
                solver.assert_and_track(formula, label)
            return self._check_solver(solver)

    def _check_solver(self, solver: Solver) -> VerificationResult:
        started = time.perf_counter()
        result = solver.check()
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if result == sat:
            return VerificationResult(
                verdict=VerificationVerdict.ACCEPT,
                reason="The candidate fix satisfied all tracked verifier constraints.",
            )
        if result == unsat:
            unsat_core = tuple(str(label) for label in solver.unsat_core())
            return VerificationResult(
                verdict=VerificationVerdict.REJECT,
                reason=explain_unsat_core(unsat_core, self._schema),
                unsat_core=unsat_core,
            )
        if result == unknown:
            # Classify by our own wall clock rather than by parsing reason_unknown(). Upstream
            # z3 reports that string non-deterministically for the same cause -- see
            # Z3Prover/z3#445, where the reporter observed "sometimes I get `timeout` and
            # sometimes I get `unknown`" and only the separate default-value bug was fixed. There
            # is also no documented enumeration of the possible strings and no stability
            # guarantee, so branching on substrings would be building logic on undefined
            # behaviour. The budget is ours, so the measurement is ours.
            #
            # This distinction is not cosmetic: differential_verify collapses UNKNOWN into
            # REJECT, so a fix dropped because the solver ran out of budget is otherwise
            # indistinguishable from a fix that genuinely violates a constraint. One is fixable
            # by raising DATAFORGE_SMT_TIMEOUT_MS; the other means the repair was wrong.
            if elapsed_ms >= self._timeout_ms * 0.9:
                return VerificationResult(
                    verdict=VerificationVerdict.UNKNOWN,
                    reason=(
                        f"Solver budget exhausted after {self._timeout_ms} ms, so no verdict was "
                        f"reached. This is a timeout, NOT a constraint violation; the fix is held "
                        f"fail-closed. Raise {_TIMEOUT_ENV_VAR} to give the solver more time. "
                        f"(z3 reported: {solver.reason_unknown()})"
                    ),
                )
            return VerificationResult(
                verdict=VerificationVerdict.UNKNOWN,
                reason=(
                    f"Solver returned unknown in {elapsed_ms:.0f} ms, well inside its "
                    f"{self._timeout_ms} ms budget, so this is incompleteness rather than a "
                    f"timeout and more time will not help: {solver.reason_unknown()}"
                ),
            )
        return VerificationResult(
            verdict=VerificationVerdict.UNKNOWN,
            reason="Solver returned an unrecognized status.",
        )

    def _row_int(self, row: int) -> Any:
        cached = self._terms.rows.get(row)
        if cached is None:
            cached = IntVal(row)
            self._terms.rows[row] = cached
        return cached

    def _cell_term(self, encoding: _ColumnEncoding, row: int) -> Any:
        key = (encoding.name, encoding.column_type, row)
        cached = self._terms.cells.get(key)
        if cached is None:
            cached = encoding.function(self._row_int(row))
            self._terms.cells[key] = cached
        return cached

    def _cell_expr(self, encoding: _ColumnEncoding, row: int) -> Any:
        self._referenced_cells.add((encoding.name, row))
        return self._cell_term(encoding, row)

    def _literal_value(self, column_type: str, raw: str) -> Any:
        values = self._terms.literals.get(column_type)
        if values is None:
            values = self._terms.literals[column_type] = {}
        cached = values.get(raw)
        if cached is not None:
            return cached
        if column_type in ENCODABLE_INT_TYPES:
            cached = IntVal(int(raw))
        elif column_type in ENCODABLE_FLOAT_TYPES:
            cached = RealVal(str(_parse_finite_decimal(raw)))
        else:
            cached = StringVal(str(raw))
        values[raw] = cached
        return cached

    def _build_column_encoding(self, column: str) -> _ColumnEncoding:
        column_type = (self._schema.column_type(column) or "str").strip().lower()
        function_name = f"col_{column.replace(' ', '_')}"
        if column_type in ENCODABLE_INT_TYPES:
            return _ColumnEncoding(
                name=column,
                column_type=column_type,
                function=_cached_column_function(function_name, column_type),
                value_factory=lambda raw: self._literal_value(column_type, raw),
                python_coercion=int,
            )
        if column_type in ENCODABLE_FLOAT_TYPES:
            return _ColumnEncoding(
                name=column,
                column_type=column_type,
                function=_cached_column_function(function_name, column_type),
                value_factory=lambda raw: self._literal_value(column_type, raw),
                python_coercion=_parse_finite_decimal,
            )
        if column_type in {"str", "string"}:
            return _ColumnEncoding(
                name=column,
                column_type=column_type,
                function=_cached_column_function(function_name, column_type),
                value_factory=lambda raw: self._literal_value(column_type, raw),
                # No coercion can fail: the cell is already a string and ``str`` is total.
                python_coercion=None,
            )
        raise ValueError(f"Unsupported schema type '{column_type}' for column '{column}'.")

    def _add_value_assignments(
        self,
        solver: Solver,
        encodings: dict[str, _ColumnEncoding],
        proposed_fix: ProposedFix,
        cells: list[tuple[str, int]],
    ) -> None:
        """Ground the selected cells in column and row order."""
        ground_equalities: list[Any] = []
        for column, index in cells:
            encoding = encodings[column]
            raw_value = self._post_fix_value(index, column, proposed_fix)
            try:
                z3_value = encoding.value_factory(raw_value)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Could not encode value '{raw_value}' for column '{column}' "
                    f"as type '{encoding.column_type}'."
                ) from exc
            ground_equalities.append(self._cell_term(encoding, index) == z3_value)
        if ground_equalities:
            solver.add(*ground_equalities)

    def _track_domain_bound(
        self,
        tracked: list[tuple[Any, Any]],
        encoding: _ColumnEncoding,
        proposed_fix: ProposedFix,
        bound: DomainBound,
    ) -> None:
        if encoding.column_type in {"str", "string"}:
            row_expr = self._literal_value("real", proposed_fix.fix.new_value)
        elif encoding.column_type in ENCODABLE_INT_TYPES:
            row_expr = ToReal(self._cell_expr(encoding, proposed_fix.fix.row))
        else:
            row_expr = self._cell_expr(encoding, proposed_fix.fix.row)
        if bound.min_value is not None:
            label = Bool(f"domain::{bound.column}::min::row::{proposed_fix.fix.row}")
            threshold = self._literal_value("real", str(bound.min_value))
            formula = row_expr >= threshold if bound.inclusive_min else row_expr > threshold
            tracked.append((formula, label))
        if bound.max_value is not None:
            label = Bool(f"domain::{bound.column}::max::row::{proposed_fix.fix.row}")
            threshold = self._literal_value("real", str(bound.max_value))
            formula = row_expr <= threshold if bound.inclusive_max else row_expr < threshold
            tracked.append((formula, label))

    def _track_not_null(
        self,
        tracked: list[tuple[Any, Any]],
        encoding: _ColumnEncoding,
        proposed_fix: ProposedFix,
        *,
        label_prefix: str = "not_null",
    ) -> None:
        """Track a non-empty value constraint for the candidate cell."""
        if encoding.column_type not in {"str", "string"}:
            return
        label = Bool(f"{label_prefix}::{encoding.name}::row::{proposed_fix.fix.row}")
        row_expr = self._cell_expr(encoding, proposed_fix.fix.row)
        empty_value = encoding.value_factory("")
        tracked.append((row_expr != empty_value, label))

    def _track_unique(
        self,
        tracked: list[tuple[Any, Any]],
        encoding: _ColumnEncoding,
        proposed_fix: ProposedFix,
        peer_rows: list[int],
        *,
        label_prefix: str = "unique",
    ) -> None:
        """Track that the candidate value differs from every row that already holds it.

        ``peer_rows`` is the set of rows whose current value equals the candidate's new value.
        Every other row satisfies the disequality under the ground assignment, so asserting it
        would add a tautology; dropping tautologies cannot change satisfiability. When the set is
        empty the constraint holds and nothing is asserted -- previously this built ``rows - 1``
        disequalities to reach the same conclusion.
        """
        if not peer_rows:
            return
        candidate_expr = self._cell_expr(encoding, proposed_fix.fix.row)
        other_rows = [self._cell_expr(encoding, index) != candidate_expr for index in peer_rows]
        label = Bool(f"{label_prefix}::{encoding.name}::row::{proposed_fix.fix.row}")
        tracked.append((And(*other_rows), label))

    def _track_accepted_values(
        self,
        tracked: list[tuple[Any, Any]],
        encoding: _ColumnEncoding,
        proposed_fix: ProposedFix,
        values: tuple[str, ...],
    ) -> None:
        """Track that the candidate value belongs to a closed allowed set.

        Rather than building ``len(values)`` z3 value nodes (e.g. 150 ``StringVal`` calls per
        fix on a reference gazetteer), coercibility of the allowed set is checked in Python and
        a single ground witness equality is asserted and tracked under the same unsat-core label:
        the matching allowed literal when the candidate belongs to the set, or ``values[0]``
        (which contradicts the candidate's ground assignment) when it does not.
        """
        if not values:
            return
        row_expr = self._cell_expr(encoding, proposed_fix.fix.row)
        new_raw = proposed_fix.fix.new_value
        matched_literal: str | None = None
        try:
            if encoding.python_coercion is None:
                if new_raw in values:
                    matched_literal = new_raw
            else:
                target_key = _canonical_value_key(new_raw, encoding.column_type)
                for value in values:
                    if (
                        _canonical_value_key(value, encoding.column_type) == target_key
                        and matched_literal is None
                    ):
                        matched_literal = value
            witness_z3 = encoding.value_factory(
                matched_literal if matched_literal is not None else values[0]
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Could not encode accepted values for column '{encoding.name}' "
                f"as type '{encoding.column_type}'."
            ) from exc
        label = Bool(f"accepted_values::{encoding.name}::row::{proposed_fix.fix.row}")
        tracked.append((row_expr == witness_z3, label))

    def _check_regex_constraints(
        self,
        column: str,
        proposed_fix: ProposedFix,
    ) -> VerificationResult | None:
        """Conservatively evaluate declared regex constraints before solver check."""
        if column != proposed_fix.fix.column:
            return None
        for rule in self._schema.regex_constraints_for(column):
            try:
                matches = re.fullmatch(rule.pattern, proposed_fix.fix.new_value) is not None
            except re.error as exc:
                return VerificationResult(
                    verdict=VerificationVerdict.UNKNOWN,
                    reason=f"Invalid regex constraint for column '{column}': {exc}",
                )
            if not matches:
                label = f"regex::{column}::row::{proposed_fix.fix.row}"
                return VerificationResult(
                    verdict=VerificationVerdict.REJECT,
                    reason=explain_unsat_core((label,), self._schema),
                    unsat_core=(label,),
                )
        return None

    def _track_fd_constraint(
        self,
        tracked: list[tuple[Any, Any]],
        encodings: dict[str, _ColumnEncoding],
        proposed_fix: ProposedFix,
        fd: FunctionalDependency,
        peer_rows: list[int],
    ) -> None:
        """Track the FD over its determinant group, expanded rather than quantified.

        This was a ``ForAll`` over an unbounded ``Int``, which took the problem out of the
        decidable quantifier-free fragment for no benefit: the row set is finite, known, and
        ground. z3's guide is explicit that quantifier reasoning is undecidable and that the
        solver will "likely diverge" on satisfiable formulas without finite models, and its own
        decidability argument for bounded quantifiers is expansion into a finite conjunction.
        That is what this does.

        ``peer_rows`` already shares the candidate's post-fix determinant tuple and has been
        deduplicated by dependent value (see ``_fd_peer_rows``), so ``determinant_equal`` is true
        for each by construction. The implication is kept anyway: it makes the assertion
        self-evidently equivalent to the quantified form, and it keeps the encoding correct if the
        peer computation is ever widened.
        """
        if not peer_rows and not fd.reference_mapping:
            return
        cand_row = proposed_fix.fix.row
        dep_enc = encodings[fd.dependent]
        clauses = []
        if fd.reference_mapping:
            ref_map = fd.reference_map()
            raw_det_tuple = tuple(
                self._post_fix_value(cand_row, col, proposed_fix).strip() for col in fd.determinant
            )
            if all(part != "" for part in raw_det_tuple):
                expected_ref_raw = ref_map.get(raw_det_tuple)
                cand_dep_expr = self._cell_expr(dep_enc, cand_row)
                if expected_ref_raw is None:
                    clauses.append(cand_dep_expr != cand_dep_expr)
                else:
                    expected_z3 = dep_enc.value_factory(expected_ref_raw)
                    clauses.append(cand_dep_expr == expected_z3)
        if peer_rows:
            cand_dep_expr = self._cell_expr(dep_enc, cand_row)
            det_encs = [encodings[col] for col in fd.determinant]
            cand_det_exprs = [self._cell_expr(enc, cand_row) for enc in det_encs]
            for index in peer_rows:
                if len(det_encs) == 1:
                    determinant_equal = cand_det_exprs[0] == self._cell_expr(det_encs[0], index)
                else:
                    determinant_equal = And(
                        *[
                            cand_det == self._cell_expr(enc, index)
                            for cand_det, enc in zip(cand_det_exprs, det_encs, strict=True)
                        ]
                    )
                dependent_equal = cand_dep_expr == self._cell_expr(dep_enc, index)
                clauses.append(Implies(determinant_equal, dependent_equal))
        if not clauses:
            return
        determinant_label = "+".join(fd.determinant)
        label = Bool(f"fd::{determinant_label}::{fd.dependent}::row::{cand_row}")
        tracked.append((clauses[0] if len(clauses) == 1 else And(*clauses), label))


class SMTVerifier:
    """Compatibility wrapper over the Week 3 `SchemaToSMT` verifier."""

    def __init__(self) -> None:
        self._group_index = DeterminantGroupIndex(cache_groups=True)
        self._coercion_cache: dict[tuple[int, str, str, int], tuple[tuple[int, str], ...]] = {}
        self._term_table: ref[TableLike] | None = None
        self._terms = _SymbolicTerms()
        self._solver_state = local()

    def _terms_for(self, df: TableLike) -> _SymbolicTerms:
        if self._term_table is None or self._term_table() is not df:
            self._terms = _SymbolicTerms()
            try:
                self._term_table = ref(df)
            except TypeError:
                self._term_table = None
        return self._terms

    @contextmanager
    def _incremental_solver(self, timeout_ms: int) -> Iterator[Solver]:
        solver = getattr(self._solver_state, "solver", None)
        if solver is None:
            solver = self._solver_state.solver = Solver()
        solver.set(timeout=timeout_ms, unsat_core=True)
        solver.push()
        try:
            yield solver
        finally:
            # Core and unknown reason are read by the caller while the candidate scope is live.
            solver.pop()

    def verify(
        self,
        df: TableLike,
        fixes: list[ProposedFix],
        schema: Schema | None = None,
        *,
        verification_schema: Schema | None = None,
    ) -> VerificationResult:
        """Verify one or more candidate fixes against the working dataframe.

        ``schema`` is the authoritative (declared or reviewed) schema and is
        verified rigorously with z3 when present. ``verification_schema`` is the
        advisory, inferred safety net used only when no authoritative schema
        exists: it lets the verifier reject clear violations of a proposed value
        (type / domain / regex / functional dependency) instead of structurally
        auto-accepting it. It is value-focused and never imposes inferred
        constraints on the rest of the (possibly dirty) table.
        """
        if schema is None:
            total_rows = row_count(df)
            columns = set(column_names(df))
            for proposed in fixes:
                if proposed.fix.row < 0 or proposed.fix.row >= total_rows:
                    return VerificationResult(
                        verdict=VerificationVerdict.REJECT,
                        reason=f"Row {proposed.fix.row} is out of bounds for the input file.",
                    )
                if proposed.fix.column not in columns:
                    return VerificationResult(
                        verdict=VerificationVerdict.REJECT,
                        reason=f"Column '{proposed.fix.column}' does not exist in the input file.",
                    )
            if verification_schema is None:
                return VerificationResult(
                    verdict=VerificationVerdict.ACCEPT,
                    reason="All proposed fixes passed structural verification.",
                )
            return self._verify_against_inferred(df, fixes, verification_schema)

        total_rows = row_count(df)
        columns = set(column_names(df))
        staged_targets: dict[tuple[int, str], str] = {}
        for proposed in fixes:
            fix = proposed.fix
            if fix.operation != "update":
                return VerificationResult(
                    verdict=VerificationVerdict.REJECT,
                    reason="Only cell updates are supported by the verifier.",
                )
            if fix.row < 0 or fix.row >= total_rows:
                return VerificationResult(
                    verdict=VerificationVerdict.REJECT,
                    reason=f"Row {fix.row} is out of bounds for the input file.",
                )
            if fix.column not in columns:
                return VerificationResult(
                    verdict=VerificationVerdict.REJECT,
                    reason=f"Column '{fix.column}' does not exist in the input file.",
                )
            target = (fix.row, fix.column)
            if target in staged_targets and staged_targets[target] != fix.new_value:
                return VerificationResult(
                    verdict=VerificationVerdict.REJECT,
                    reason=f"Conflicting candidate updates for row {fix.row}, column '{fix.column}'.",
                )
            staged_targets[target] = fix.new_value

        if len(fixes) <= 1:
            # Single-fix verification does not need a table copy: SchemaToSMT substitutes
            # proposed_fix.fix.new_value virtually on every cell read, and keeping the
            # caller's Table preserves column_revision stamps across fixes.
            verifier = SchemaToSMT(
                schema,
                df,
                group_index=self._group_index,
                coercion_cache=self._coercion_cache,
                _terms=self._terms_for(df),
                _solver_scope=self._incremental_solver,
            )
            for proposed in fixes:
                result = verifier.verify_fix(proposed)
                if result.verdict != VerificationVerdict.ACCEPT:
                    return result
            return VerificationResult(
                verdict=VerificationVerdict.ACCEPT,
                reason="All proposed fixes passed the SMT verifier.",
            )

        working_df = copy_table(df)
        for (fix_row, fix_col), new_val in staged_targets.items():
            set_cell_value(working_df, fix_row, fix_col, new_val)

        verifier = SchemaToSMT(schema, working_df)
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
                            (schema.column_type(col) or "str").strip().lower()
                            for col in fd.determinant
                        )
                        if all(dtype in {"str", "string"} for dtype in det_types):
                            str_key = tuple(
                                cell_value(key_source_df, proposed.fix.row, col)
                                for col in fd.determinant
                            )
                            pre_group_rows = self._group_index.rows_for_key(
                                df, tuple(fd.determinant), str_key
                            )
                        else:
                            target_key = tuple(
                                _canonical_value_key(
                                    cell_value(key_source_df, proposed.fix.row, col),
                                    dtype,
                                )
                                for col, dtype in zip(fd.determinant, det_types, strict=True)
                            )
                            pre_group_rows = [
                                r
                                for r in range(total_rows)
                                if tuple(
                                    _canonical_value_key(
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
                        label = f"fd::{det_label}::{fd.dependent}::row::{proposed.fix.row}"
                        return VerificationResult(
                            verdict=VerificationVerdict.REJECT,
                            reason=explain_unsat_core((label,), schema),
                            unsat_core=(label,),
                        )

        for proposed in fixes:
            result = verifier.verify_fix(proposed)
            if result.verdict != VerificationVerdict.ACCEPT:
                return result
        return VerificationResult(
            verdict=VerificationVerdict.ACCEPT,
            reason="All proposed fixes passed the SMT verifier.",
        )

    def _verify_against_inferred(
        self,
        df: TableLike,
        fixes: list[ProposedFix],
        verification_schema: Schema,
    ) -> VerificationResult:
        """Value-focused advisory check against inferred constraints.

        Pure Python by design: it inspects only the *proposed value* (and, for
        functional dependencies, the determinant consensus). It never encodes
        sibling cells, so dirty rows cannot mask a violation or turn a valid
        correction UNKNOWN. Only definitive violations are rejected; anything
        the inferred schema cannot speak to passes.
        """
        working_df = df if len(fixes) <= 1 else copy_table(df)
        for idx, proposed in enumerate(fixes):
            if proposed.fix.operation != "update":
                # Inferred guard speaks only to cell values; defer other ops.
                continue
            violation = inferred_value_violation(
                working_df,
                proposed.fix.row,
                proposed.fix.column,
                str(proposed.fix.new_value),
                verification_schema,
            )
            if violation is not None:
                return VerificationResult(
                    verdict=VerificationVerdict.REJECT,
                    reason=(
                        f"Proposed value for column '{proposed.fix.column}' "
                        f"failed inferred-constraint verification: {violation}."
                    ),
                )
            if idx + 1 < len(fixes):
                set_cell_value(
                    working_df, proposed.fix.row, proposed.fix.column, proposed.fix.new_value
                )
        return VerificationResult(
            verdict=VerificationVerdict.ACCEPT,
            reason="All proposed fixes passed inferred-constraint verification.",
        )
