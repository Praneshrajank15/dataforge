"""Reviewable schema and constraint inference for DataForge profiles."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
from collections import Counter, defaultdict
from contextlib import suppress
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from dataforge.table import TableLike, column_names, column_values, row_count
from dataforge.transactions.log import sha256_bytes
from dataforge.verifier.schema import (
    DomainBound,
    FunctionalDependency,
    RegexConstraint,
    Schema,
)

# Confidence floors for the *verification-only* inferred guard. These are
# stricter than the review thresholds in ``to_schema`` because inferred
# verification constraints are enforced automatically (no human review) and may
# only reject a proposed correction -- never drive a repair or raise an issue.
_VERIFY_FD_MIN_CONFIDENCE = 0.95
_VERIFY_DOMAIN_MIN_CONFIDENCE = 1.0
_VERIFY_REGEX_MIN_CONFIDENCE = 1.0

ConstraintKind = Literal[
    "column_type",
    "domain_bound",
    "regex",
    "unique",
    "functional_dependency",
]
ConstraintDecision = Literal["pending", "accepted", "rejected"]
CONSTRAINT_REVIEW_SCHEMA_VERSION: Literal["constraint_review_v1"] = "constraint_review_v1"
REPAIR_SUPPORTED_CONSTRAINT_KINDS = frozenset(
    {"column_type", "domain_bound", "functional_dependency"}
)

_INT_RE = re.compile(r"^[+-]?\d+$")
_FLOAT_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DIGITS_RE = re.compile(r"^\d+$")
_UPPER_CODE_RE = re.compile(r"^[A-Z0-9_-]+$")


class ConstraintCandidate(BaseModel):
    """One inferred constraint candidate that must be reviewed before adoption.

    The functional-dependency support statistics below are **reported, never gated**. They
    were previously computed and then discarded into the English ``evidence`` sentence,
    which meant a reviewer could read them but nothing downstream could.

    ``tested_confidence`` in particular separates true from false dependencies perfectly on
    hospital where ``confidence`` does not, but a threshold on it would be fitted to one
    corpus with no second corpus available to validate it. Carrying it as a field puts the
    number in front of the human who accepts the constraint without turning it into a
    parameter. See ``docs/trust/premise-quality-result.md``.
    """

    kind: ConstraintKind
    columns: tuple[str, ...] = Field(min_length=1)
    dependent: str | None = None
    inferred_type: str | None = None
    pattern: str | None = None
    min_value: float | None = None
    max_value: float | None = None
    confidence: float = Field(ge=0.0, le=1.0)
    #: ``1 - violations / rows_in_multi_row_groups``: confidence measured only on rows that
    #: can actually falsify the dependency. Singleton determinant groups are consistent with
    #: any dependent value, so counting them inflates ``confidence``.
    tested_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    #: Rows living in a determinant group of two or more - the evidence that actually tests
    #: the dependency, as opposed to the row count ``confidence`` divides by.
    rows_in_multi_row_groups: int | None = Field(default=None, ge=0)
    multi_row_groups: int | None = Field(default=None, ge=0)
    violations: int | None = Field(default=None, ge=0)
    determinant_distinct: int | None = Field(default=None, ge=0)
    #: Share of rows holding the dependent's most common value. A dependency that does not
    #: beat this is less informative than ignoring the determinant and emitting the mode.
    dependent_majority_share: float | None = Field(default=None, ge=0.0, le=1.0)
    #: ``mu+`` (Piatetsky-Shapiro and Matheus): the proportional error reduction, corrected
    #: for the inflation that unfalsifiable singleton determinant groups produce. Unlike
    #: ``tested_confidence`` its decision point is **0** rather than a constant fitted to a
    #: corpus, because the correction is computed from this table's own marginals. Zero means
    #: the determinant supplies no evidence beyond the dependent's own distribution.
    #: See ``dataforge/premise_quality.py`` and ``specs/SPEC_premise_quality.md``.
    mu_plus: float | None = Field(default=None, ge=0.0, le=1.0)
    #: ``g3'`` (Giannella and Robertson): the combinatorial sibling of ``mu+``, subtracting
    #: the same ``|dom_X|`` floor. Reported so the choice of ``mu+`` stays auditable; never
    #: gated, because it is sensitive to RHS-skew where ``mu+`` is not.
    g3_prime: float | None = Field(default=None, ge=0.0, le=1.0)
    evidence: str = Field(min_length=1)
    provenance: str = "profile_inference_v1"

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class SchemaInferenceResult(BaseModel):
    """Reviewable schema inference result emitted by profile and benchmarks."""

    columns: dict[str, str] = Field(default_factory=dict)
    candidates: list[ConstraintCandidate] = Field(default_factory=list)
    row_count: int = Field(ge=0)

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    def to_schema(self, *, include_inferred_constraints: bool = False) -> Schema:
        """Convert reviewed inference output into a verifier Schema."""
        if not include_inferred_constraints:
            return Schema(columns=dict(self.columns))

        fds: list[FunctionalDependency] = []
        bounds: list[DomainBound] = []
        for candidate in self.candidates:
            if (
                candidate.kind == "functional_dependency"
                and candidate.dependent is not None
                and candidate.confidence >= 0.9
            ):
                fds.append(
                    FunctionalDependency(
                        determinant=candidate.columns,
                        dependent=candidate.dependent,
                    )
                )
            elif candidate.kind == "domain_bound" and candidate.confidence >= 0.95:
                bounds.append(
                    DomainBound(
                        column=candidate.columns[0],
                        min_value=candidate.min_value,
                        max_value=candidate.max_value,
                    )
                )
        return Schema(
            columns=dict(self.columns),
            functional_dependencies=tuple(fds),
            domain_bounds=tuple(bounds),
        )


class ReviewedConstraintCandidate(BaseModel):
    """A profile-inferred candidate plus its explicit review decision."""

    candidate_id: str = Field(pattern=r"^cnd-[0-9a-f]{16}$")
    decision: ConstraintDecision = "pending"
    candidate: ConstraintCandidate
    review_note: str | None = None

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class ConstraintReviewArtifact(BaseModel):
    """Strict JSON artifact that records review decisions for inferred constraints."""

    schema_version: Literal["constraint_review_v1"] = CONSTRAINT_REVIEW_SCHEMA_VERSION
    source_path: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    row_count: int = Field(ge=0)
    candidates: list[ReviewedConstraintCandidate] = Field(default_factory=list)

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    def accepted_candidates(self) -> list[ReviewedConstraintCandidate]:
        """Return candidates explicitly accepted by review."""
        return [candidate for candidate in self.candidates if candidate.decision == "accepted"]

    def to_schema(self) -> Schema:
        """Convert accepted repair-supported candidates into a verifier Schema."""
        columns: dict[str, str] = {}
        fds: list[FunctionalDependency] = []
        bounds: list[DomainBound] = []

        for reviewed in self.accepted_candidates():
            candidate = reviewed.candidate
            if candidate.kind == "column_type" and candidate.inferred_type is not None:
                columns[candidate.columns[0]] = candidate.inferred_type
            elif candidate.kind == "domain_bound":
                bounds.append(
                    DomainBound(
                        column=candidate.columns[0],
                        min_value=candidate.min_value,
                        max_value=candidate.max_value,
                    )
                )
            elif candidate.kind == "functional_dependency" and candidate.dependent is not None:
                fds.append(
                    FunctionalDependency(
                        determinant=candidate.columns,
                        dependent=candidate.dependent,
                    )
                )

        return Schema(
            columns=columns,
            functional_dependencies=tuple(fds),
            domain_bounds=tuple(bounds),
        )

    def accepted_candidate_ids(self) -> list[str]:
        """Return accepted candidate ids that affect repair in v1."""
        return [
            reviewed.candidate_id
            for reviewed in self.accepted_candidates()
            if reviewed.candidate.kind in REPAIR_SUPPORTED_CONSTRAINT_KINDS
        ]


class ConstraintReviewError(ValueError):
    """Raised when a reviewed constraint artifact cannot be used safely."""


def _canonical_candidate_payload(candidate: ConstraintCandidate) -> str:
    """Return stable JSON used for candidate ids and deterministic artifacts."""
    return json.dumps(
        candidate.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
    )


def constraint_candidate_id(candidate: ConstraintCandidate) -> str:
    """Return the stable id for one inferred constraint candidate.

    "Stable" means stable for a given candidate *schema*: the digest covers every field, so
    adding a field rotates the ids of the candidates that populate it. Adding the
    functional-dependency support statistics on 2026-08-25 rotated every FD ``cnd-`` id.

    That is safe here, and deliberately not hidden behind a ``schema_version`` bump. A review
    artifact stores its own ids alongside the decisions keyed to them, so an artifact written
    before the change still loads and still resolves - the new fields are optional and default
    to ``None``. Nothing compares an id across a regeneration boundary, because an artifact is
    pinned to ``source_sha256`` and is regenerated whenever the source changes anyway.

    What would be unsafe is treating these ids as durable external references. They are
    content addresses for a candidate, not names.
    """
    digest = hashlib.sha256(_canonical_candidate_payload(candidate).encode("utf-8")).hexdigest()
    return f"cnd-{digest[:16]}"


def build_constraint_review_artifact(
    inference: SchemaInferenceResult,
    *,
    source_path: Path,
    source_sha256: str,
) -> ConstraintReviewArtifact:
    """Create a pending review artifact from a schema inference result."""
    reviewed: list[ReviewedConstraintCandidate] = []
    seen_ids: set[str] = set()
    for candidate in inference.candidates:
        candidate_id = constraint_candidate_id(candidate)
        if candidate_id in seen_ids:
            raise ConstraintReviewError(f"Duplicate inferred constraint id: {candidate_id}.")
        seen_ids.add(candidate_id)
        reviewed.append(
            ReviewedConstraintCandidate(
                candidate_id=candidate_id,
                candidate=candidate,
            )
        )
    return ConstraintReviewArtifact(
        source_path=str(source_path),
        source_sha256=source_sha256,
        row_count=inference.row_count,
        candidates=reviewed,
    )


def validate_constraint_review_artifact(artifact: ConstraintReviewArtifact) -> None:
    """Validate review-artifact integrity beyond the strict JSON schema."""
    seen_ids: set[str] = set()
    duplicate_ids: list[str] = []
    mismatched_ids: list[str] = []
    for reviewed in artifact.candidates:
        if reviewed.candidate_id in seen_ids:
            duplicate_ids.append(reviewed.candidate_id)
        seen_ids.add(reviewed.candidate_id)

        expected_id = constraint_candidate_id(reviewed.candidate)
        if reviewed.candidate_id != expected_id:
            mismatched_ids.append(f"{reviewed.candidate_id} should be {expected_id}")

    errors: list[str] = []
    if duplicate_ids:
        errors.append("duplicate candidate ids: " + ", ".join(sorted(set(duplicate_ids))))
    if mismatched_ids:
        errors.append("candidate id payload mismatch: " + "; ".join(mismatched_ids))
    if errors:
        raise ConstraintReviewError("Invalid constraints artifact: " + "; ".join(errors))


def load_constraint_review_artifact(path: Path) -> tuple[ConstraintReviewArtifact, str]:
    """Load a strict constraint review artifact and return it with its SHA-256."""
    try:
        payload = path.read_bytes()
    except OSError as exc:
        raise ConstraintReviewError(f"Could not read constraints file '{path}': {exc}") from exc
    try:
        artifact = ConstraintReviewArtifact.model_validate_json(payload)
    except ValueError as exc:
        raise ConstraintReviewError(f"Invalid constraints file '{path}': {exc}") from exc
    validate_constraint_review_artifact(artifact)
    return artifact, sha256_bytes(payload)


def dump_constraint_review_artifact(artifact: ConstraintReviewArtifact) -> str:
    """Return deterministic, human-reviewable JSON for a constraint artifact."""
    validate_constraint_review_artifact(artifact)
    return json.dumps(artifact.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"


def update_constraint_review_artifact(
    artifact: ConstraintReviewArtifact,
    *,
    accept_ids: list[str] | tuple[str, ...] = (),
    reject_ids: list[str] | tuple[str, ...] = (),
    pending_ids: list[str] | tuple[str, ...] = (),
    notes: dict[str, str | None] | None = None,
) -> ConstraintReviewArtifact:
    """Return a reviewed artifact with explicit decision and note edits applied."""
    validate_constraint_review_artifact(artifact)
    notes = notes or {}
    decisions: dict[str, ConstraintDecision] = {}
    conflicts: set[str] = set()
    for candidate_id in accept_ids:
        if candidate_id in decisions:
            conflicts.add(candidate_id)
        decisions[candidate_id] = "accepted"
    for candidate_id in reject_ids:
        if candidate_id in decisions:
            conflicts.add(candidate_id)
        decisions[candidate_id] = "rejected"
    for candidate_id in pending_ids:
        if candidate_id in decisions:
            conflicts.add(candidate_id)
        decisions[candidate_id] = "pending"
    if conflicts:
        raise ConstraintReviewError(
            "Candidate ids received conflicting review decisions: " + ", ".join(sorted(conflicts))
        )

    known_ids = {reviewed.candidate_id for reviewed in artifact.candidates}
    unknown_ids = sorted((set(decisions) | set(notes)) - known_ids)
    if unknown_ids:
        raise ConstraintReviewError("Unknown candidate ids: " + ", ".join(unknown_ids))

    updated_candidates: list[ReviewedConstraintCandidate] = []
    for reviewed in artifact.candidates:
        update: dict[str, object] = {}
        if reviewed.candidate_id in decisions:
            update["decision"] = decisions[reviewed.candidate_id]
        if reviewed.candidate_id in notes:
            note = notes[reviewed.candidate_id]
            update["review_note"] = note if note else None
        updated_candidates.append(reviewed.model_copy(update=update))

    updated = artifact.model_copy(update={"candidates": updated_candidates})
    validate_constraint_review_artifact(updated)
    return updated


def write_constraint_review_artifact_atomic(path: Path, artifact: ConstraintReviewArtifact) -> str:
    """Atomically rewrite a constraints artifact and return the written SHA-256."""
    payload = dump_constraint_review_artifact(artifact).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except Exception:
        with suppress(OSError):
            temp_path.unlink()
        raise
    return sha256_bytes(payload)


def merge_schema_with_reviewed_constraints(
    base_schema: Schema | None,
    artifact: ConstraintReviewArtifact | None,
    *,
    source_sha256: str,
) -> tuple[Schema | None, list[str]]:
    """Merge a declared schema with accepted reviewed constraints.

    Pending and rejected candidates are ignored. Accepted regex and uniqueness
    candidates stay recorded in the artifact but do not affect repair in v1.
    """
    if artifact is None:
        return base_schema, []
    if artifact.source_sha256 != source_sha256:
        raise ConstraintReviewError(
            "Constraint review artifact source_sha256 does not match the CSV being repaired."
        )

    accepted_schema = artifact.to_schema()
    accepted_ids = artifact.accepted_candidate_ids()
    if not accepted_ids:
        return base_schema, []
    if base_schema is None:
        return accepted_schema, accepted_ids

    conflicts: list[str] = []
    merged_columns = dict(base_schema.columns)
    accepted_by_id = {
        reviewed.candidate_id: reviewed
        for reviewed in artifact.accepted_candidates()
        if reviewed.candidate.kind in REPAIR_SUPPORTED_CONSTRAINT_KINDS
    }

    for candidate_id, reviewed in accepted_by_id.items():
        candidate = reviewed.candidate
        if candidate.kind != "column_type" or candidate.inferred_type is None:
            continue
        column = candidate.columns[0]
        declared_type = merged_columns.get(column)
        if declared_type is not None and declared_type != candidate.inferred_type:
            conflicts.append(
                f"{candidate_id}: column '{column}' declared as {declared_type!r} "
                f"but accepted candidate infers {candidate.inferred_type!r}"
            )
            continue
        merged_columns[column] = candidate.inferred_type

    merged_fds = list(base_schema.functional_dependencies)
    fd_keys = {(fd.determinant, fd.dependent) for fd in merged_fds}
    for fd in accepted_schema.functional_dependencies:
        fd_key = (fd.determinant, fd.dependent)
        if fd_key not in fd_keys:
            merged_fds.append(fd)
            fd_keys.add(fd_key)

    merged_bounds = list(base_schema.domain_bounds)
    bound_keys = {
        (
            bound.column,
            bound.min_value,
            bound.max_value,
            bound.inclusive_min,
            bound.inclusive_max,
        )
        for bound in merged_bounds
    }
    bounds_by_column = {bound.column: bound for bound in base_schema.domain_bounds}
    for candidate_id, reviewed in accepted_by_id.items():
        candidate = reviewed.candidate
        if candidate.kind != "domain_bound":
            continue
        accepted_bound = DomainBound(
            column=candidate.columns[0],
            min_value=candidate.min_value,
            max_value=candidate.max_value,
        )
        declared_bound = bounds_by_column.get(accepted_bound.column)
        if declared_bound is not None and declared_bound != accepted_bound:
            conflicts.append(
                f"{candidate_id}: domain bound for '{accepted_bound.column}' conflicts "
                "with declared schema"
            )
            continue
        bound_key = (
            accepted_bound.column,
            accepted_bound.min_value,
            accepted_bound.max_value,
            accepted_bound.inclusive_min,
            accepted_bound.inclusive_max,
        )
        if bound_key not in bound_keys:
            merged_bounds.append(accepted_bound)
            bound_keys.add(bound_key)

    if conflicts:
        raise ConstraintReviewError(
            "Accepted constraints conflict with the declared schema: " + "; ".join(conflicts)
        )

    return (
        Schema(
            columns=merged_columns,
            functional_dependencies=tuple(merged_fds),
            pii_columns=base_schema.pii_columns,
            primary_key_columns=base_schema.primary_key_columns,
            not_null_columns=base_schema.not_null_columns,
            unique_columns=base_schema.unique_columns,
            accepted_values=base_schema.accepted_values,
            regex_constraints=base_schema.regex_constraints,
            relationships=base_schema.relationships,
            domain_bounds=tuple(merged_bounds),
            aggregate_dependencies=base_schema.aggregate_dependencies,
        ),
        accepted_ids,
    )


def _non_empty(values: list[object]) -> list[str]:
    """Return non-empty string values."""
    result: list[str] = []
    for value in values:
        s = value.strip() if isinstance(value, str) else str(value).strip()
        if s:
            result.append(s)
    return result


def _try_float(value: str) -> float | None:
    """Parse a finite float or return None."""
    try:
        parsed = float(value)
    except ValueError:
        return None
    return parsed if math.isfinite(parsed) else None


def _infer_column_type(
    values: list[str],
    value_counts: Counter[str] | None = None,
) -> tuple[str, float, str]:
    """Infer a conservative verifier-compatible column type."""
    if not values:
        return "str", 0.0, "No non-empty values were available."

    counts = value_counts if value_counts is not None else Counter(values)
    int_count = sum(cnt for value, cnt in counts.items() if _INT_RE.fullmatch(value))
    float_count = sum(cnt for value, cnt in counts.items() if _FLOAT_RE.fullmatch(value))
    date_count = sum(cnt for value, cnt in counts.items() if _ISO_DATE_RE.fullmatch(value))
    total = len(values)

    if int_count / total >= 0.95:
        return "int", round(int_count / total, 4), f"{int_count}/{total} values parse as integers."
    if float_count / total >= 0.9:
        return (
            "float",
            round(float_count / total, 4),
            f"{float_count}/{total} values parse as floats.",
        )
    if date_count / total >= 0.9:
        return (
            "str",
            round(date_count / total, 4),
            f"{date_count}/{total} values look like ISO dates.",
        )
    return "str", 1.0, "Column is treated as string unless reviewed otherwise."


def _regex_candidate(
    column: str,
    values: list[str],
    value_counts: Counter[str] | None = None,
) -> ConstraintCandidate | None:
    """Infer a simple regex candidate for consistent identifier-like columns."""
    if not values:
        return None
    distinct = value_counts.keys() if value_counts is not None else set(values)
    if all(_DIGITS_RE.fullmatch(value) for value in distinct):
        lengths = sorted({len(value) for value in distinct})
        pattern = rf"^\d{{{lengths[0]}}}$" if len(lengths) == 1 else r"^\d+$"
    elif all(_UPPER_CODE_RE.fullmatch(value) for value in distinct):
        pattern = r"^[A-Z0-9_-]+$"
    else:
        return None
    return ConstraintCandidate(
        kind="regex",
        columns=(column,),
        pattern=pattern,
        confidence=1.0,
        evidence=f"{len(values)} non-empty values matched {pattern}.",
    )


def _domain_candidate(
    column: str,
    values: list[str],
    value_counts: Counter[str] | None = None,
) -> ConstraintCandidate | None:
    """Infer a numeric min/max domain candidate."""
    if len(values) < 3:
        return None
    distinct = value_counts.keys() if value_counts is not None else set(values)
    parsed_distinct: list[float] = []
    for value in distinct:
        parsed = _try_float(value)
        if parsed is None:
            return None
        parsed_distinct.append(parsed)
    return ConstraintCandidate(
        kind="domain_bound",
        columns=(column,),
        min_value=min(parsed_distinct),
        max_value=max(parsed_distinct),
        confidence=1.0,
        evidence=f"{len(values)} values define the observed numeric range.",
    )


def _unique_candidate(
    column: str,
    values: list[str],
    value_counts: Counter[str] | None = None,
) -> ConstraintCandidate | None:
    """Infer a uniqueness candidate when every non-empty value is distinct."""
    distinct_count = len(value_counts) if value_counts is not None else len(set(values))
    if len(values) < 3 or distinct_count != len(values):
        return None
    return ConstraintCandidate(
        kind="unique",
        columns=(column,),
        confidence=1.0,
        evidence=f"{len(values)} non-empty values are distinct.",
    )


# FD-mining anti-spurious guards (see docs/trust/constraint-circularity.md).
# A determinant at/above this distinct-value fraction is a near-(super)key that
# vacuously determines any attribute, so it is rejected.
_MAX_DETERMINANT_UNIQUE_FRACTION = 0.9
# A genuine FD needs repeated determinant values as evidence; require at least
# this many determinant groups with >= 2 rows before emitting a candidate.
_MIN_FD_SUPPORT_GROUPS = 2


def _fd_candidates(
    table: TableLike,
    columns: list[str],
    *,
    values_by_column: dict[str, list[str]] | None = None,
    counts_by_column: dict[str, Counter[str]] | None = None,
) -> list[ConstraintCandidate]:
    """Infer single-column functional dependencies with violation tolerance.

    Guards against spurious FDs (constraint circularity): a near-(super)key
    determinant trivially "determines" any attribute because almost every group
    has one row, and a coincidence on singleton groups is not evidence of a real
    dependency. We therefore reject determinants whose distinct-value fraction is
    at/above ``_MAX_DETERMINANT_UNIQUE_FRACTION`` (near-key) and require at least
    ``_MIN_FD_SUPPORT_GROUPS`` determinant groups with repeated values (genuine
    repeated evidence). The emitted evidence reports support and informativeness so
    any acceptance decision is informed, not blind. See docs/trust/constraint-circularity.md.
    """
    total_rows = row_count(table)
    if total_rows < 5:
        return []

    if values_by_column is None:
        values_by_column = {column: _non_empty(column_values(table, column)) for column in columns}
    if counts_by_column is None:
        counts_by_column = {
            column: Counter(values_by_column[column])
            for column in columns
            if len(values_by_column[column]) == total_rows
        }

    full_columns = [col for col in columns if len(values_by_column[col]) == total_rows]
    if len(full_columns) < 2:
        return []

    # Pre-encode full columns to compact integer IDs and precompute marginal statistics
    # once per column rather than rebuilding them on every (determinant, dependent) pair.
    encoded_by_col: dict[str, list[int]] = {}
    majority_share_by_col: dict[str, float] = {}
    marginal_by_col: dict[str, float] = {}
    total_rows_sq = float(total_rows * total_rows)
    for col in full_columns:
        col_counts = counts_by_column[col]
        if len(col_counts) >= 2:
            majority_share_by_col[col] = round(col_counts.most_common(1)[0][1] / total_rows, 4)
            marginal_by_col[col] = (
                sum(count * count for count in col_counts.values()) / total_rows_sq
            )
            vocab: dict[str, int] = {}
            encoded_by_col[col] = [
                vocab.setdefault(val, len(vocab)) for val in values_by_column[col]
            ]

    max_violations = int(total_rows * 0.10005) + 1
    candidates: list[ConstraintCandidate] = []
    for determinant in full_columns:
        determinant_unique = len(counts_by_column[determinant])
        # Reject constant determinants and near-(super)keys: a determinant that is
        # (almost) unique per row vacuously determines everything.
        if (
            determinant_unique < 2
            or determinant_unique >= total_rows * _MAX_DETERMINANT_UNIQUE_FRACTION
        ):
            continue

        det_values = values_by_column[determinant]
        det_index_groups: dict[str, list[int]] = defaultdict(list)
        for row_idx, det_val in enumerate(det_values):
            det_index_groups[det_val].append(row_idx)

        multi_groups = [idxs for idxs in det_index_groups.values() if len(idxs) >= 2]
        # Minimum support: an FD needs repeated determinant values to be
        # evidence. Without enough multi-row groups it is a singleton
        # coincidence (the near-key spurious-FD case), so do not emit it.
        multi_row_groups = len(multi_groups)
        if multi_row_groups < _MIN_FD_SUPPORT_GROUPS:
            continue

        # Check largest groups first so non-FD pairs exceed max_violations immediately.
        multi_groups.sort(key=len, reverse=True)
        rows_in_multi_row_groups = sum(len(idxs) for idxs in multi_groups)
        singleton_groups_count = float(determinant_unique - multi_row_groups)

        for dependent in full_columns:
            if dependent == determinant:
                continue
            # Reject constant dependents. A single-valued column is determined by
            # everything, so the dependency is vacuous: it can never derive a repair, and
            # it costs a human a review decision for no possible benefit. This is the rule
            # scripts/bench/measure_deductive_coverage.py's oracle already applied, now
            # applied by the miner that feeds it. On hospital it removes 34 of 119
            # candidates, all with RAHA's constant 'empty' token as the dependent.
            #
            # It does NOT improve measured FD-set precision -- it lowers it from 0.8655 to
            # 0.8118 by removing candidates that are true-but-vacuous -- and it is not
            # claimed to. See docs/trust/premise-quality-result.md.
            dependent_unique = len(counts_by_column[dependent])
            if dependent_unique < 2:
                continue

            dep_codes = encoded_by_col[dependent]
            # Singleton determinant groups always have 0 violations (1 - 1 == 0), so
            # counting violations only over multi-row groups is exact and avoids
            # allocating Counter objects for thousands of singleton groups.
            violations = 0
            within_multi = 0.0
            for idxs in multi_groups:
                group_len = len(idxs)
                if group_len == 2:
                    if dep_codes[idxs[0]] != dep_codes[idxs[1]]:
                        violations += 1
                        within_multi += 1.0
                    else:
                        within_multi += 2.0
                else:
                    group_codes = [dep_codes[i] for i in idxs]
                    first_code = group_codes[0]
                    if group_codes.count(first_code) == group_len:
                        within_multi += float(group_len)
                        continue
                    group_counts = Counter(group_codes)
                    most_common = max(group_counts.values())
                    violations += group_len - most_common
                    within_multi += (
                        sum(c * c for c in group_counts.values()) / group_len
                    )
                if violations > max_violations:
                    break

            confidence = round(1.0 - (violations / total_rows), 4)
            if confidence < 0.9:
                continue

            tested_confidence = (
                round(1.0 - (violations / rows_in_multi_row_groups), 4)
                if rows_in_multi_row_groups
                else 0.0
            )
            majority_share = majority_share_by_col[dependent]
            marginal = marginal_by_col[dependent]
            if determinant_unique >= total_rows or marginal >= 1.0:
                raw_mu_plus = 0.0
            else:
                within = (singleton_groups_count + within_multi) / total_rows
                proportional_error = (1.0 - within) / (1.0 - marginal)
                singleton_correction = (total_rows - 1) / (total_rows - determinant_unique)
                raw_mu_plus = max(1.0 - proportional_error * singleton_correction, 0.0)
            candidate_mu_plus = round(raw_mu_plus, 4)
            raw_g3_prime = (
                (total_rows - violations - determinant_unique)
                / (total_rows - determinant_unique)
                if determinant_unique < total_rows
                else 0.0
            )
            candidate_g3_prime = round(raw_g3_prime, 4)
            candidates.append(
                ConstraintCandidate(
                    kind="functional_dependency",
                    columns=(determinant,),
                    dependent=dependent,
                    confidence=confidence,
                    tested_confidence=tested_confidence,
                    rows_in_multi_row_groups=rows_in_multi_row_groups,
                    multi_row_groups=multi_row_groups,
                    violations=violations,
                    determinant_distinct=determinant_unique,
                    dependent_majority_share=majority_share,
                    mu_plus=candidate_mu_plus,
                    g3_prime=candidate_g3_prime,
                    evidence=(
                        f"{determinant} determined {dependent} in "
                        f"{total_rows - violations}/{total_rows} rows "
                        f"(support: {multi_row_groups} repeated-determinant group(s); "
                        f"determinant distinct {determinant_unique}/{total_rows}). "
                        f"Measured on the {rows_in_multi_row_groups} row(s) that can "
                        f"actually violate it, confidence is {tested_confidence}; "
                        f"always emitting {dependent}'s most common value would be right "
                        f"{majority_share} of the time. "
                        f"Corrected for unfalsifiable singleton groups, mu+ is "
                        f"{candidate_mu_plus} (0 means no evidence beyond {dependent}'s own "
                        f"distribution) and g3' is {candidate_g3_prime}. "
                        f"Approximate FDs (<1.0) may overwrite legitimate variation on "
                        f"acceptance; review support before accepting."
                    ),
                )
            )
    return candidates


def infer_schema(table: TableLike) -> SchemaInferenceResult:
    """Infer reviewable schema candidates from a table-like object."""
    columns = column_names(table)
    inferred_columns: dict[str, str] = {}
    candidates: list[ConstraintCandidate] = []
    values_by_column: dict[str, list[str]] = {}
    counts_by_column: dict[str, Counter[str]] = {}

    for column in columns:
        values = _non_empty(column_values(table, column))
        value_counts = Counter(values)
        values_by_column[column] = values
        counts_by_column[column] = value_counts
        inferred_type, confidence, evidence = _infer_column_type(values, value_counts)
        inferred_columns[column] = inferred_type
        candidates.append(
            ConstraintCandidate(
                kind="column_type",
                columns=(column,),
                inferred_type=inferred_type,
                confidence=confidence,
                evidence=evidence,
            )
        )
        regex_candidate = _regex_candidate(column, values, value_counts)
        if regex_candidate is not None:
            candidates.append(regex_candidate)
        domain_candidate = _domain_candidate(column, values, value_counts)
        if domain_candidate is not None:
            candidates.append(domain_candidate)
        unique_candidate = _unique_candidate(column, values, value_counts)
        if unique_candidate is not None:
            candidates.append(unique_candidate)

    candidates.extend(
        _fd_candidates(
            table,
            columns,
            values_by_column=values_by_column,
            counts_by_column=counts_by_column,
        )
    )
    return SchemaInferenceResult(
        columns=inferred_columns,
        candidates=candidates,
        row_count=row_count(table),
    )


def infer_verification_schema(table: TableLike) -> Schema:
    """Infer a high-confidence, verification-only ``Schema`` for the guard.

    This is the schema-less safety net for the verifier: when no declared or
    reviewed schema exists, the engine still has *something* to check a proposed
    correction against, so untrusted (e.g. LLM-originated) values are no longer
    auto-accepted. It is deliberately distinct from the reviewed-constraint path:

    * It is built without human review, so it only adopts constraints at very
      high confidence and only of kinds that cannot block legitimate repairs.
    * It carries column types (numeric only -- ``str`` is permissive), the
      *observed* numeric domain (tolerance is applied at check time, not baked
      into the bound), strong structural regexes (fixed-width digit / upper
      code columns), and high-confidence single-column functional dependencies.
    * It intentionally infers **no** closed value set for free-text categoricals.
      A hard enum drawn from dirty values would reject exactly the canonical
      normalizations the corrector exists to make.

    These constraints never generate issues and never drive repairs; they only
    gate corrections that would otherwise bypass semantic verification.
    """
    inference = infer_schema(table)
    columns = dict(inference.columns)

    bounds: list[DomainBound] = []
    regexes: list[RegexConstraint] = []
    for candidate in inference.candidates:
        if (
            candidate.kind == "domain_bound"
            and candidate.confidence >= _VERIFY_DOMAIN_MIN_CONFIDENCE
        ):
            bounds.append(
                DomainBound(
                    column=candidate.columns[0],
                    min_value=candidate.min_value,
                    max_value=candidate.max_value,
                )
            )
        elif (
            candidate.kind == "regex"
            and candidate.pattern is not None
            and candidate.confidence >= _VERIFY_REGEX_MIN_CONFIDENCE
        ):
            regexes.append(RegexConstraint(column=candidate.columns[0], pattern=candidate.pattern))

    fds = [
        FunctionalDependency(determinant=candidate.columns, dependent=candidate.dependent)
        for candidate in inference.candidates
        if (
            candidate.kind == "functional_dependency"
            and candidate.dependent is not None
            and candidate.confidence >= _VERIFY_FD_MIN_CONFIDENCE
        )
    ]

    return Schema(
        columns=columns,
        functional_dependencies=tuple(fds),
        regex_constraints=tuple(regexes),
        domain_bounds=tuple(bounds),
    )
