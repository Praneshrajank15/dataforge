"""Read back exact approved writes from an independent DuckDB connection."""

from pathlib import Path

import duckdb
import pytest

from dataforge.approved_batch import (
    ApprovedBatch,
    ApprovedEdit,
    execute_approved_batch,
    record_approval,
)


def test_keyed_batch_holds_on_drift_and_replays_without_extra_writes(tmp_path: Path) -> None:
    database = tmp_path / "accounts.duckdb"
    state = tmp_path / "approvals"
    with duckdb.connect(str(database)) as conn:
        conn.execute(
            "CREATE TABLE accounts (id VARCHAR PRIMARY KEY, balance INTEGER, reserved INTEGER, "
            "CHECK (balance + reserved = 100))"
        )
        conn.execute("INSERT INTO accounts VALUES ('A', 100, 0), ('B', 40, 60), ('C', 5, 95)")

    def read_balances() -> list[tuple[str, int, int]]:
        with duckdb.connect(str(database), read_only=True) as conn:
            return conn.execute("SELECT id, balance, reserved FROM accounts ORDER BY id").fetchall()

    plan = ApprovedBatch(
        backend="duckdb",
        target=str(database.resolve()),
        relation="accounts",
        edits=(
            ApprovedEdit(
                key_column="id", key_value="A", column="balance", old_value="100", new_value="90"
            ),
            ApprovedEdit(
                key_column="id", key_value="A", column="reserved", old_value="0", new_value="10"
            ),
            ApprovedEdit(
                key_column="id", key_value="B", column="balance", old_value="40", new_value="50"
            ),
            ApprovedEdit(
                key_column="id", key_value="B", column="reserved", old_value="60", new_value="50"
            ),
        ),
    )
    original = read_balances()
    digest = record_approval(plan, plan.sha256(), state_root=state)

    with pytest.raises(ValueError, match="No committed DuckDB batch"):
        execute_approved_batch(digest, state_root=state, undo=True)
    with duckdb.connect(str(database)) as conn:
        conn.execute("UPDATE accounts SET balance = 45, reserved = 55 WHERE id = 'B'")
    with pytest.raises(ValueError, match="id='B'.*expected '40', found '45'"):
        execute_approved_batch(digest, state_root=state)
    assert read_balances() == [("A", 100, 0), ("B", 45, 55), ("C", 5, 95)]

    with duckdb.connect(str(database)) as conn:
        conn.execute("UPDATE accounts SET balance = 40, reserved = 60 WHERE id = 'B'")
    assert execute_approved_batch(digest, state_root=state) == "applied"
    assert execute_approved_batch(digest, state_root=state) == "already_applied"
    assert read_balances() == [("A", 90, 10), ("B", 50, 50), ("C", 5, 95)]

    assert execute_approved_batch(digest, state_root=state, undo=True) == "reverted"
    assert execute_approved_batch(digest, state_root=state, undo=True) == "already_reverted"
    assert read_balances() == original
    with pytest.raises(ValueError, match="fresh approval is required"):
        execute_approved_batch(digest, state_root=state)
