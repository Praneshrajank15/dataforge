"""Exact edits reviewed and approved by a local operator."""

from __future__ import annotations

import base64
import codecs
import csv
import hashlib
import io
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from dataforge.transactions.files import atomic_write_bytes, source_path_lock

_DIGEST = r"^[0-9a-f]{64}$"


class ApprovedEdit(BaseModel):
    """An exact update, including the current value the operator reviewed."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    row: int | None = Field(default=None, ge=0)
    key_column: str | None = Field(default=None, min_length=1)
    key_value: str | None = None
    column: str = Field(min_length=1)
    old_value: str
    new_value: str


class ApprovedBatch(BaseModel):
    """One target with one unambiguous, ordered set of edits."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["approved_batch_v1"] = "approved_batch_v1"
    review_id: str = Field(default="", max_length=100)
    backend: Literal["csv", "duckdb"]
    target: str = Field(min_length=1)
    relation: str | None = None
    source_sha256: str | None = Field(default=None, pattern=_DIGEST)
    edits: tuple[ApprovedEdit, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def check_target(self) -> Self:
        target = Path(self.target)
        if not target.is_absolute() or str(target.resolve()) != str(target):
            raise ValueError("Use the resolved absolute target path.")

        cells: set[tuple[int | str | None, str]] = set()
        key_columns: set[str] = set()
        edited_columns: set[str] = set()
        for edit in self.edits:
            cell: tuple[int | str, str]
            if edit.old_value == edit.new_value:
                raise ValueError("Each approved edit must change its reviewed value.")
            if self.backend == "csv":
                if edit.row is None or edit.key_column is not None or edit.key_value is not None:
                    raise ValueError("CSV edits require a zero-based data row.")
                cell = (edit.row, edit.column)
            else:
                if edit.row is not None or edit.key_column is None or edit.key_value is None:
                    raise ValueError("DuckDB edits require a key column and value.")
                key_columns.add(edit.key_column.casefold())
                edited_columns.add(edit.column.casefold())
                cell = (edit.key_value, edit.column.casefold())
            if cell in cells:
                raise ValueError(f"More than one edit addresses {cell!r}.")
            cells.add(cell)

        if self.backend == "csv":
            if (
                target.suffix.lower() != ".csv"
                or not self.source_sha256
                or self.relation is not None
            ):
                raise ValueError("CSV approval requires a .csv file and its SHA-256 digest.")
        elif (
            not self.relation
            or self.source_sha256 is not None
            or len(key_columns) != 1
            or edited_columns.intersection(key_columns)
        ):
            raise ValueError(
                "DuckDB needs one relation and one key column that the batch preserves."
            )
        return self

    def canonical_bytes(self) -> bytes:
        return json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        ).encode("utf-8")

    def sha256(self) -> str:
        return hashlib.sha256(self.canonical_bytes()).hexdigest()


class BatchOutcomeUnknownError(RuntimeError):
    """The local journal cannot establish the outcome of an interrupted operation."""


def _record_path(state_root: Path, batch_id: str) -> Path:
    if re.fullmatch(_DIGEST, batch_id) is None:
        raise ValueError("Use the full SHA-256 digest of an approved batch.")
    directory = state_root.resolve() / "approved-batches"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ValueError("The approval record directory must be a local directory.")
    if os.name == "posix":
        metadata = directory.stat()
        if metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
            raise ValueError("The approval directory must be owned by the operator and private.")
    return directory / f"{batch_id}.json"


def _read_record(path: Path, batch_id: str) -> tuple[ApprovedBatch, dict[str, object]]:
    if not path.is_file():
        raise ValueError(f"No local approval for batch {batch_id}.")
    record = json.loads(path.read_bytes())
    if not isinstance(record, dict) or "batch" not in record or "status" not in record:
        raise ValueError("The local approval record is incomplete.")
    batch = ApprovedBatch.model_validate(record["batch"])
    if batch.sha256() != batch_id:
        raise ValueError("The saved approval does not match its digest.")
    return batch, record


def record_approval(batch: ApprovedBatch, confirmation: str, *, state_root: Path) -> str:
    """Save the plan only after the local operator confirms its displayed digest."""
    batch_id = batch.sha256()
    if confirmation != batch_id:
        raise ValueError("The confirmation does not match the reviewed digest.")
    path = _record_path(state_root, batch_id)
    with source_path_lock(path):
        if path.exists():
            _read_record(path, batch_id)
        else:
            _save_record(
                path,
                {
                    "batch": batch.model_dump(mode="json"),
                    "status": "approved",
                    "approved_at": datetime.now(UTC).isoformat(),
                },
            )
    return batch_id


def _save_record(path: Path, record: dict[str, object]) -> None:
    atomic_write_bytes(path, json.dumps(record, sort_keys=True).encode("utf-8"))


def _csv_after_edits(batch: ApprovedBatch, before: bytes) -> bytes:
    reader = csv.reader(io.StringIO(before.decode("utf-8-sig"), newline=""), strict=True)
    columns = next(reader, [])
    rows = list(reader)
    if not columns or len(set(columns)) != len(columns):
        raise ValueError("CSV must have a header with unique column names.")
    if any(len(row) != len(columns) for row in rows):
        raise ValueError("CSV has a record with a different width from its header.")
    positions = {column: index for index, column in enumerate(columns)}
    conflicts = []
    for edit in batch.edits:
        assert edit.row is not None
        position = positions.get(edit.column)
        if position is None or edit.row >= len(rows):
            raise ValueError(f"Reviewed cell is unavailable at row {edit.row}, {edit.column!r}.")
        current = rows[edit.row][position]
        if current != edit.old_value:
            conflicts.append(
                f"row {edit.row}, column {edit.column!r}: "
                f"reviewed {edit.old_value!r}, current {current!r}"
            )
    if conflicts:
        raise ValueError("Stale batch. " + "; ".join(conflicts))
    if hashlib.sha256(before).hexdigest() != batch.source_sha256:
        raise ValueError("The CSV snapshot changed. Review its row positions again.")

    for edit in batch.edits:
        assert edit.row is not None
        rows[edit.row][positions[edit.column]] = edit.new_value
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(columns)
    writer.writerows(rows)
    bom = codecs.BOM_UTF8 if before.startswith(codecs.BOM_UTF8) else b""
    return bom + output.getvalue().encode("utf-8")


def _execute_csv(batch: ApprovedBatch, path: Path, record: dict[str, object], *, undo: bool) -> str:
    target = Path(batch.target)
    status = record["status"]
    if status in {"apply_pending", "undo_pending"}:
        raise BatchOutcomeUnknownError(
            "A previous CSV operation was interrupted. Preserve the target and "
            "the saved approval record for reconciliation before continuing."
        )
    if status == "reverted":
        if not undo:
            raise ValueError("This approval was reverted. Review and approve a fresh batch.")
    elif status not in {"approved", "applied"}:
        raise ValueError("The approval record has an invalid status.")
    if status == "approved" and undo:
        raise ValueError("This batch has no recorded write to undo.")

    with source_path_lock(target):
        current = target.read_bytes()
        current_digest = hashlib.sha256(current).hexdigest()
        if status == "reverted" or (status == "applied" and not undo):
            expected = batch.source_sha256 if undo else record.get("after_sha256")
            if current_digest != expected:
                raise ValueError(f"This batch was {status}, and the CSV has changed since then.")
            return "already_reverted" if undo else "already_applied"
        if undo:
            if current_digest != record.get("after_sha256"):
                raise ValueError(
                    "The CSV changed after apply. Undo would overwrite a later change."
                )
            encoded_before = record.get("before_bytes")
            if not isinstance(encoded_before, str):
                raise ValueError("The recorded CSV snapshot is missing.")
            result = base64.b64decode(encoded_before, validate=True)
            if hashlib.sha256(result).hexdigest() != batch.source_sha256:
                raise ValueError("The recorded CSV snapshot does not match the approval.")
            record["status"] = "undo_pending"
        else:
            result = _csv_after_edits(batch, current)
            record["before_bytes"] = base64.b64encode(current).decode("ascii")
            record["after_sha256"] = hashlib.sha256(result).hexdigest()
            record["status"] = "apply_pending"
        _save_record(path, record)
        try:
            atomic_write_bytes(target, result)
            record["status"] = "reverted" if undo else "applied"
            _save_record(path, record)
        except OSError as exc:
            raise BatchOutcomeUnknownError(
                "CSV operation stopped after recording its intent. Check the target and "
                "preserve the approval record for reconciliation."
            ) from exc
        return str(record["status"])


def execute_approved_batch(
    batch_id: str,
    *,
    state_root: Path,
    undo: bool = False,
    check_target: bool = False,
    expected_target: Path | None = None,
    expected_relation: str | None = None,
) -> str:
    """Execute or undo an existing approval, optionally scoped by an integration."""
    path = _record_path(state_root, batch_id)
    with source_path_lock(path):
        batch, record = _read_record(path, batch_id)
        target = Path(batch.target)
        if target.resolve() != target:
            raise ValueError("The reviewed target now resolves to a different path.")
        if check_target and (
            expected_target is None
            or target != expected_target.resolve()
            or batch.relation != expected_relation
        ):
            raise ValueError("The approved target does not match this invocation.")
        if batch.backend == "csv":
            return _execute_csv(batch, path, record, undo=undo)

        from dataforge.stores.approved_duckdb import apply_approved_duckdb, undo_approved_duckdb

        assert batch.relation is not None
        if undo:
            changed = undo_approved_duckdb(batch.target, batch.relation, batch.edits, batch_id)
            return "reverted" if changed else "already_reverted"
        changed = apply_approved_duckdb(batch.target, batch.relation, batch.edits, batch_id)
        return "applied" if changed else "already_applied"


def inspect_csv_batch(batch_id: str, *, state_root: Path) -> dict[str, str | None]:
    """Compare the recorded CSV outcome with the current file without changing it."""
    path = _record_path(state_root, batch_id)
    with source_path_lock(path):
        batch, record = _read_record(path, batch_id)
        target = Path(batch.target)
        if batch.backend != "csv" or target.resolve() != target:
            raise ValueError("Batch status requires the original resolved CSV target.")
        with source_path_lock(target):
            observed = hashlib.sha256(target.read_bytes()).hexdigest()
        recorded_after = record.get("after_sha256")
        receipt_status = str(record["status"])
        pending = receipt_status in {"apply_pending", "undo_pending"}
        return {
            "status": "unresolved" if pending else receipt_status,
            "recorded_phase": receipt_status,
            "digest": batch_id,
            "observed_sha256": observed,
            "before_sha256": batch.source_sha256,
            "intended_after_sha256": recorded_after if isinstance(recorded_after, str) else None,
        }
