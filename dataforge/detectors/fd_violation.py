"""Detector for functional-dependency violations in tabular data.

Given a declared functional dependency X -> Y (where X is a set of
determinant columns and Y is a dependent column), this detector groups
rows by X and flags any group where Y takes more than one distinct value.

Week 1 scope: declared FDs only (from the schema YAML).  Automatic FD
mining is deferred to a later milestone.

The detector is **pure**: no LLM calls, no I/O, no side effects.
"""

from __future__ import annotations

from dataforge.detectors.base import Issue, Schema, Severity
from dataforge.table import TableLike, column_names, column_values, row_count


class FDViolationDetector:
    """Detects rows that violate declared functional dependencies.

    For each FD ``determinant -> dependent`` in the schema, groups the
    DataFrame by the determinant columns and checks that each group has
    exactly one unique value in the dependent column.  All rows in a
    violating group are flagged.

    Requires a ``Schema`` with ``functional_dependencies`` to do anything;
    returns an empty list if no schema or no FDs are provided.

    Example:
        >>> import pandas as pd
        >>> from dataforge.detectors.base import FunctionalDependency, Schema
        >>> detector = FDViolationDetector()
        >>> df = pd.DataFrame({
        ...     "zip": ["10001", "10001", "90210"],
        ...     "city": ["NY", "Manhattan", "LA"],
        ... })
        >>> schema = Schema(functional_dependencies=[
        ...     FunctionalDependency(determinant=["zip"], dependent="city"),
        ... ])
        >>> issues = detector.detect(df, schema)
        >>> len(issues)
        2
    """

    def detect(self, df: TableLike, schema: Schema | None = None) -> list[Issue]:
        """Detect FD-violation issues in the DataFrame.

        Args:
            df: The input DataFrame to analyze.
            schema: Schema containing declared functional dependencies.
                If None or no FDs declared, returns an empty list.

        Returns:
            A list of Issue objects for rows violating declared FDs.
        """
        if schema is None or not schema.functional_dependencies:
            return []

        issues: list[Issue] = []

        for fd in schema.functional_dependencies:
            fd_issues = self._check_fd(
                df,
                fd.determinant,
                fd.dependent,
                reference_mapping=fd.reference_map() if fd.reference_mapping else None,
            )
            issues.extend(fd_issues)

        return issues

    def _check_fd(
        self,
        df: TableLike,
        determinant: tuple[str, ...],
        dependent: str,
        *,
        reference_mapping: dict[tuple[str, ...], str] | None = None,
    ) -> list[Issue]:
        """Check a single functional dependency X -> Y.

        Args:
            df: The DataFrame to check.
            determinant: List of determinant column names (X).
            dependent: The dependent column name (Y).

        Returns:
            Issues for all rows in groups that violate the FD.
        """
        determinant_columns = list(determinant)

        # Verify all columns exist in the DataFrame.
        all_cols = [*determinant_columns, dependent]
        available_columns = set(column_names(df))
        for col in all_cols:
            if col not in available_columns:
                return []

        total_rows = row_count(df)
        if total_rows == 0:
            return []

        det_cols = [
            [v if isinstance(v, str) else str(v) for v in column_values(df, col)]
            for col in determinant_columns
        ]
        dep_col = [v if isinstance(v, str) else str(v) for v in column_values(df, dependent)]

        groups: dict[tuple[str, ...], list[int]] = {}
        if len(det_cols) == 1:
            col0 = det_cols[0]
            for row, val0 in enumerate(col0):
                if val0 == "":
                    continue
                key = (val0,)
                bucket = groups.get(key)
                if bucket is None:
                    groups[key] = [row]
                else:
                    bucket.append(row)
        else:
            for row, group_key in enumerate(zip(*det_cols, strict=True)):
                if "" in group_key:
                    continue
                bucket = groups.get(group_key)
                if bucket is None:
                    groups[group_key] = [row]
                else:
                    bucket.append(row)

        if not groups:
            return []

        issues: list[Issue] = []
        for group_key, row_indices in groups.items():
            if len(row_indices) == 1 and not reference_mapping:
                continue
            unique_deps: list[str] = []
            seen_deps: set[str] = set()
            for row in row_indices:
                value = dep_col[row]
                if value == "" or value in seen_deps:
                    continue
                seen_deps.add(value)
                unique_deps.append(value)
            if len(unique_deps) <= 1:
                if reference_mapping and len(unique_deps) == 1:
                    normalized_key = tuple(part.strip() for part in group_key)
                    expected_ref = reference_mapping.get(normalized_key)
                    if expected_ref is not None and unique_deps[0] != expected_ref:
                        det_desc = self._format_determinant(determinant, group_key)
                        for idx in row_indices:
                            actual_val = dep_col[idx]
                            if actual_val == "" or actual_val == expected_ref:
                                continue
                            issues.append(
                                Issue(
                                    row=int(idx),
                                    column=dependent,
                                    issue_type="fd_violation",
                                    severity=Severity.UNSAFE,
                                    confidence=0.95,
                                    actual=actual_val,
                                    expected=expected_ref,
                                    reason=(
                                        f"Functional dependency {determinant} -> {dependent} "
                                        f"violated against reference mapping: {det_desc} maps to "
                                        f"{actual_val!r}, expected {expected_ref!r}"
                                    ),
                                )
                            )
                continue

            det_desc = self._format_determinant(determinant, group_key)
            unique_str = ", ".join(repr(str(v)) for v in unique_deps)

            for idx in row_indices:
                actual_val = dep_col[idx]
                reason = (
                    f"Functional dependency {determinant} -> {dependent} "
                    f"violated: {det_desc} maps to multiple values: "
                    f"{{{unique_str}}}"
                )
                issues.append(
                    Issue(
                        row=int(idx),
                        column=dependent,
                        issue_type="fd_violation",
                        severity=Severity.UNSAFE,
                        confidence=0.95,
                        actual=actual_val,
                        reason=reason,
                    )
                )

        return issues

    @staticmethod
    def _format_determinant(determinant: tuple[str, ...], group_key: object) -> str:
        """Format the determinant key for human-readable output.

        Args:
            determinant: List of determinant column names.
            group_key: The group key (scalar or tuple).

        Returns:
            A formatted string like ``zip_code='10001'``.
        """
        if len(determinant) == 1:
            return f"{determinant[0]}='{group_key}'"

        # Composite key: group_key is a tuple.
        if isinstance(group_key, tuple):
            parts = [f"{col}='{val}'" for col, val in zip(determinant, group_key, strict=True)]
            return ", ".join(parts)

        return f"{determinant}='{group_key}'"
