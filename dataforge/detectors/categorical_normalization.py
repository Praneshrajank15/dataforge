"""Detector for categorical normalization variants (case/whitespace/punctuation).

Categorical columns often contain the same logical value written several ways:
``"New York"`` / ``"new york"`` / ``"NEW  YORK"``. This detector clusters values
by a normalization key and, within a cluster that has a clear dominant exact
form, flags the minority variants as ``categorical_normalization`` with the
dominant form as the expected value.

Precision guards: only categorical columns are considered (low distinct
cardinality with real repetition), and a variant is only flagged when its
cluster has a strict-majority canonical form. Free-text and high-cardinality
columns are skipped.

The detector is pure: no LLM calls, no I/O, no side effects.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict

from dataforge.detectors.base import Issue, Schema, Severity
from dataforge.table import TableLike, column_names, column_values

_MIN_VALUES = 8
# A column is categorical when distinct normalized keys are a small fraction of
# its non-empty values (i.e. values repeat).
_MAX_DISTINCT_RATIO = 0.6
_WS = re.compile(r"\s+")


def normalization_key(value: str) -> str:
    """Return the case/whitespace/punctuation-insensitive key for a value."""
    lowered = value.strip().lower()
    collapsed = _WS.sub(" ", lowered)
    return "".join(ch for ch in collapsed if ch.isalnum() or ch == " ").strip()


class CategoricalNormalizationDetector:
    """Flags minority spelling/format variants of a categorical value.

    Example:
        >>> import pandas as pd
        >>> detector = CategoricalNormalizationDetector()
        >>> col = ["NY", "NY", "ny", "NY", "CA", "CA", "CA", "NY", "ca", "NY"]
        >>> issues = detector.detect(pd.DataFrame({"state": col}))
        >>> sorted(i.row for i in issues)
        [2, 8]
    """

    def detect(self, df: TableLike, schema: Schema | None = None) -> list[Issue]:
        """Detect categorical-normalization issues across categorical columns."""
        issues: list[Issue] = []
        for col_name in column_names(df):
            issues.extend(self._check_column(df, str(col_name)))
        return issues

    def _check_column(self, df: TableLike, col_name: str) -> list[Issue]:
        """Flag minority variants within near-duplicate clusters of one column."""
        col_vals = column_values(df, col_name)
        if len(col_vals) < _MIN_VALUES:
            return []

        raw_counts = Counter(col_vals)
        value_counts: Counter[str] = Counter()
        total_entries = 0
        for raw, cnt in raw_counts.items():
            value = raw.strip() if isinstance(raw, str) else str(raw).strip()
            if not value:
                continue
            value_counts[value] += cnt
            total_entries += cnt

        if total_entries < _MIN_VALUES or len(value_counts) < 2:
            return []

        max_distinct_keys = int(total_entries * _MAX_DISTINCT_RATIO + 1e-9)
        forms_by_key: dict[str, Counter[str]] = defaultdict(Counter)
        for value, cnt in value_counts.items():
            key = normalization_key(value)
            if not key:
                continue
            forms_by_key[key][value] = cnt
            if len(forms_by_key) > max_distinct_keys:
                return []  # unique-ID-like or free-text column

        if not forms_by_key or len(forms_by_key) / total_entries > _MAX_DISTINCT_RATIO:
            return []  # unique-ID-like or free-text column

        minority_meta: dict[str, tuple[str, float]] = {}
        for _key, form_counts in forms_by_key.items():
            if len(form_counts) < 2:
                continue  # no variants in this cluster
            ranked = form_counts.most_common()
            canonical, top = ranked[0]
            second = ranked[1][1]
            if top <= second:
                continue  # no strict-majority canonical; ambiguous, skip
            cluster_total = sum(form_counts.values())
            confidence = round(min(0.95, 0.5 + top / cluster_total / 2), 2)
            for form, _count in ranked[1:]:
                minority_meta[form] = (canonical, confidence)

        if not minority_meta:
            return []

        # Collect row indices only for the minority forms that will actually be flagged.
        rows_by_minority: dict[str, list[int]] = defaultdict(list)
        for row_idx, raw in enumerate(col_vals):
            value = raw.strip() if isinstance(raw, str) else str(raw).strip()
            if value in minority_meta:
                rows_by_minority[value].append(row_idx)

        issues: list[Issue] = []
        for form, (canonical, confidence) in minority_meta.items():
            for row_idx in rows_by_minority[form]:
                issues.append(
                    Issue(
                        row=row_idx,
                        column=col_name,
                        issue_type="categorical_normalization",
                        severity=Severity.REVIEW,
                        confidence=confidence,
                        expected=canonical,
                        actual=form,
                        reason=(
                            f"Value '{form}' is a normalization variant of the dominant "
                            f"form '{canonical}' in column '{col_name}'."
                        ),
                    )
                )
        return issues
