"""Plan owner-specified CSV changes against a single immutable input snapshot."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from dataforge.approved_batch import ApprovedBatch, ApprovedEdit
from dataforge.transactions.files import fsync_parent_directory


class KeyedChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    where: dict[str, str] = Field(min_length=1, max_length=1)
    column: str = Field(min_length=1)
    expected_old_value: str
    new_value: str


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for name, value in pairs:
        if name in fields:
            raise ValueError(f"Duplicate JSON field {name!r}.")
        fields[name] = value
    return fields


def plan_keyed_batch(
    source: Path, changes: Path, *, review_id: str = ""
) -> tuple[ApprovedBatch, list[KeyedChange]]:
    """Resolve one shared business key to the existing snapshot-bound writer format."""
    items = TypeAdapter(list[KeyedChange]).validate_python(
        json.loads(changes.read_bytes(), object_pairs_hook=_unique_fields)
    )
    if not items:
        raise ValueError("Supply at least one keyed change.")
    key_name = next(iter(items[0].where))
    if not key_name or any(set(item.where) != {key_name} for item in items):
        raise ValueError("Every change must use the same named key column.")
    if any(item.column == key_name for item in items):
        raise ValueError("The correction cannot edit the identity column.")

    target = source.resolve(strict=True)
    snapshot = target.read_bytes()
    reader = csv.reader(io.StringIO(snapshot.decode("utf-8-sig"), newline=""), strict=True)
    header = next(reader, [])
    if not header or "" in header or len(header) != len(set(header)):
        raise ValueError("Expected unique, nonempty CSV column names.")
    positions = {name: i for i, name in enumerate(header)}
    if key_name not in positions or any(item.column not in positions for item in items):
        raise ValueError("A requested column or identity column is missing from the CSV.")
    key_position = positions[key_name]
    requested = {item.where[key_name] for item in items}
    matches: dict[str, tuple[int, list[str]]] = {}
    seen: set[str] = set()
    for index, row in enumerate(reader):
        if len(row) != len(header):
            raise ValueError(f"CSV data row {index} has the wrong number of fields.")
        key = row[key_position]
        if not key or key in seen:
            raise ValueError(f"Empty or repeated identity in {key_name!r} at data row {index}.")
        seen.add(key)
        if key in requested:
            matches[key] = index, row

    edits = []
    for item in items:
        key = item.where[key_name]
        if key not in matches:
            raise ValueError(f"Missing record for {key_name}={key!r}.")
        index, row = matches[key]
        if row[positions[item.column]] != item.expected_old_value:
            raise ValueError(f"Stale expected value for {key_name}={key!r}, {item.column!r}.")
        edits.append(
            ApprovedEdit(
                row=index,
                column=item.column,
                old_value=item.expected_old_value,
                new_value=item.new_value,
            )
        )
    return ApprovedBatch(
        backend="csv",
        review_id=review_id,
        target=str(target),
        source_sha256=hashlib.sha256(snapshot).hexdigest(),
        edits=tuple(edits),
    ), items


def save_new_plan(path: Path, batch: ApprovedBatch) -> None:
    """Publish complete private plan bytes only if the output name is unused."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".batch-")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(batch.model_dump_json(indent=2).encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)
        fsync_parent_directory(path)
    finally:
        temporary.unlink(missing_ok=True)
