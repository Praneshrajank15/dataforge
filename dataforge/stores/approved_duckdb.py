"""Execute an approved, keyed batch and its recovery marker in one DuckDB transaction."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dataforge.approved_batch import BatchOutcomeUnknownError
from dataforge.stores.sql import quote_identifier

if TYPE_CHECKING:
    from dataforge.approved_batch import ApprovedEdit


_JOURNAL_SCHEMA = "__dataforge"
_JOURNAL = '"__dataforge"."approved_batches_v1"'


def _relation_sql(relation: str) -> str:
    parts = relation.split(".")
    if len(parts) == 1:
        parts.insert(0, "main")
    if len(parts) != 2 or parts[0].lower() == _JOURNAL_SCHEMA:
        raise ValueError("Expected a user table named table or schema.table.")
    return ".".join(quote_identifier(part) for part in parts)


def _cell_sql(edits: tuple[ApprovedEdit, ...]) -> list[tuple[str, str]]:
    if not edits:
        raise ValueError("An approved DuckDB batch requires at least one edit.")
    keys = {edit.key_column.lower() for edit in edits if edit.key_column is not None}
    cells: list[tuple[str, str]] = []
    for edit in edits:
        if edit.row is not None or edit.key_column is None or edit.key_value is None:
            raise ValueError(
                "Each DuckDB edit needs a key column and key value, without a row index."
            )
        if edit.column.lower() in keys:
            raise ValueError(f"Refusing to edit identity column {edit.column!r}.")
        if edit.old_value == edit.new_value:
            raise ValueError(f"Approved values are identical for {edit.column!r}.")
        column = quote_identifier(edit.column)
        key = quote_identifier(edit.key_column)
        cells.append((column, f"CAST({key} AS VARCHAR) = ?"))
    return cells


def _check_cells(
    conn: Any,
    table: str,
    edits: tuple[ApprovedEdit, ...],
    cells: list[tuple[str, str]],
    *,
    expect_new: bool,
) -> None:
    for edit, (column, predicate) in zip(edits, cells, strict=True):
        rows = conn.execute(
            f"SELECT CAST({column} AS VARCHAR) FROM {table} WHERE {predicate} LIMIT 2",
            [edit.key_value],
        ).fetchall()
        location = f"{edit.key_column}={edit.key_value!r}, column {edit.column!r}"
        if len(rows) != 1:
            found = "no rows" if not rows else "multiple rows"
            raise ValueError(f"Expected exactly one row for {location}, found {found}.")
        expected = edit.new_value if expect_new else edit.old_value
        if rows[0][0] != expected:
            raise ValueError(
                f"Stale value at {location}: expected {expected!r}, found {rows[0][0]!r}."
            )


def _write_rows(
    conn: Any,
    table: str,
    edits: tuple[ApprovedEdit, ...],
    cells: list[tuple[str, str]],
    *,
    undo: bool,
) -> None:
    # A row-level constraint can require several columns to change in one statement.
    by_key: dict[str, list[tuple[ApprovedEdit, str, str]]] = {}
    for edit, (column, predicate) in zip(edits, cells, strict=True):
        assert edit.key_value is not None
        by_key.setdefault(edit.key_value, []).append((edit, column, predicate))

    for key, updates in by_key.items():
        replacements = [edit.old_value if undo else edit.new_value for edit, _, _ in updates]
        reviewed = [edit.new_value if undo else edit.old_value for edit, _, _ in updates]
        assignments = ", ".join(f"{column} = ?" for _, column, _ in updates)
        readback = ", ".join(f"CAST({column} AS VARCHAR)" for _, column, _ in updates)
        old_match = " AND ".join(f"CAST({column} AS VARCHAR) = ?" for _, column, _ in updates)
        key_match = updates[0][2]
        changed = conn.execute(
            f"UPDATE {table} SET {assignments} WHERE {key_match} AND {old_match} "
            f"RETURNING {readback}",
            [*replacements, key, *reviewed],
        ).fetchall()
        if changed != [tuple(replacements)]:
            raise ValueError(f"Could not write exact approved values at key {key!r}.")


def _change_batch(
    target: str, relation: str, edits: tuple[ApprovedEdit, ...], batch_id: str, *, undo: bool
) -> bool:
    table = _relation_sql(relation)
    cells = _cell_sql(edits)
    path = Path(target).resolve(strict=True)
    if not path.is_file():
        raise ValueError(f"Expected an existing DuckDB database file: {path}")
    payload = [[e.key_column, e.key_value, e.column, e.old_value, e.new_value] for e in edits]
    digest = hashlib.sha256(
        json.dumps([table, payload], separators=(",", ":")).encode()
    ).hexdigest()
    try:
        import duckdb
    except ImportError as exc:
        raise ValueError("Approved DuckDB writes require the duckdb package.") from exc

    try:
        with duckdb.connect(str(path)) as conn:
            conn.execute("BEGIN TRANSACTION")
            # Closing the connection rolls back any uncommitted DDL, marker or cell change.
            conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{_JOURNAL_SCHEMA}"')
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {_JOURNAL} "
                "(batch_id VARCHAR PRIMARY KEY, digest VARCHAR NOT NULL, applied BOOLEAN NOT NULL)"
            )
            marker = conn.execute(
                f"SELECT digest, applied FROM {_JOURNAL} WHERE batch_id = ?", [batch_id]
            ).fetchone()
            if marker is None and undo:
                raise ValueError(f"No committed DuckDB batch with ID {batch_id!r} to undo.")
            if marker is not None:
                if marker[0] != digest:
                    raise ValueError(f"Batch ID {batch_id!r} belongs to different approved edits.")
                if not undo and not marker[1]:
                    raise ValueError(f"Batch {batch_id!r} was undone; fresh approval is required.")
                if marker[1] == (not undo):
                    _check_cells(conn, table, edits, cells, expect_new=not undo)
                    conn.execute("COMMIT")
                    return False

            _check_cells(conn, table, edits, cells, expect_new=undo)
            _write_rows(conn, table, edits, cells, undo=undo)
            _check_cells(conn, table, edits, cells, expect_new=not undo)
            if undo:
                conn.execute(
                    f"UPDATE {_JOURNAL} SET applied = false WHERE batch_id = ?", [batch_id]
                )
            else:
                conn.execute(f"INSERT INTO {_JOURNAL} VALUES (?, ?, true)", [batch_id, digest])
            try:
                conn.execute("COMMIT")
            except duckdb.Error as exc:
                raise BatchOutcomeUnknownError(
                    "DuckDB did not confirm the commit. Retry this approval to check its "
                    "transaction marker before making another change."
                ) from exc
            return True
    except duckdb.Error as exc:
        raise ValueError(f"DuckDB could not commit the approved batch: {exc}") from exc


def apply_approved_duckdb(
    target: str, relation: str, edits: tuple[ApprovedEdit, ...], batch_id: str
) -> bool:
    """Apply all approved edits, returning False for a consistent committed retry."""
    return _change_batch(target, relation, edits, batch_id, undo=False)


def undo_approved_duckdb(
    target: str, relation: str, edits: tuple[ApprovedEdit, ...], batch_id: str
) -> bool:
    """Restore the approved cells if they still hold the values this batch wrote."""
    return _change_batch(target, relation, edits, batch_id, undo=True)
