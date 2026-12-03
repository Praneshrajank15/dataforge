"""Compare approved DuckDB batches with a saved, keyed SQL transaction on fixed decisions."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import statistics
import tempfile
from importlib.metadata import version
from pathlib import Path
from time import perf_counter_ns

import duckdb

from dataforge import approved_batch

INITIAL = {"A": 100, "B": 40, "C": 1000}
CORRECTED = {"A": 1100, "B": 50, "C": 1000}
STALE = {"A": 100, "B": 45, "C": 1000}
EXCEPTION = {"A": 100, "B": 50, "C": 1000}
EDITS = (("A", "100", "1100"), ("B", "40", "50"))
QUEUE_SQL = "SELECT id FROM invoices WHERE amount >= 1000 ORDER BY id"
CASES = {
    "valid": (EDITS, [("apply", "applied", CORRECTED)]),
    "stale_second_edit": (EDITS, [("apply", "held", STALE)]),
    "protected_exception": (EDITS[1:], [("apply", "applied", EXCEPTION)]),
    "retry_and_undo": (
        EDITS,
        [
            ("apply", "applied", CORRECTED),
            ("apply", "already_applied", CORRECTED),
            ("undo", "reverted", INITIAL),
        ],
    ),
}


def snapshot(target):
    """Reopen through independent SQL and observe every row and the receiver's actual answer."""
    with duckdb.connect(str(target), read_only=True) as conn:
        return {
            "rows": dict(conn.execute("SELECT id, amount FROM invoices ORDER BY id").fetchall()),
            "review_queue": [row[0] for row in conn.execute(QUEUE_SQL).fetchall()],
        }


def digest(plan):
    return hashlib.sha256(
        json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def sql_action(state, approval, action):
    """Fixed native recipe for this relation: guarded keyed updates and one commit marker."""
    plan = json.loads((state / approval).read_bytes())
    if digest(plan) != approval:
        raise ValueError("Approved SQL parameters changed.")
    undo = action == "undo"
    with duckdb.connect(plan["target"]) as conn:
        conn.execute("BEGIN")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS sql_receipts (id VARCHAR PRIMARY KEY, applied BOOLEAN)"
        )
        marker = conn.execute(
            "SELECT applied FROM sql_receipts WHERE id = ?", [approval]
        ).fetchone()
        if (undo and marker is None) or (not undo and marker == (False,)):
            raise ValueError("No approval for this transition.")
        repeat = marker == (not undo,)
        for edit in plan["edits"]:
            key = edit["key_value"]
            old, new = edit["old_value"], edit["new_value"]
            if undo:
                old, new = new, old
            if repeat:
                row = conn.execute("SELECT amount FROM invoices WHERE id = ?", [key]).fetchone()
                if row != (int(new),):
                    raise ValueError(f"Recorded result changed for {key}.")
            else:
                changed = conn.execute(
                    "UPDATE invoices SET amount = ? WHERE id = ? AND amount = ? RETURNING amount",
                    [new, key, old],
                ).fetchall()
                if changed != [(int(new),)]:
                    raise ValueError(f"Reviewed amount is stale for {key}.")
        if not repeat:
            conn.execute("INSERT OR REPLACE INTO sql_receipts VALUES (?, ?)", [approval, not undo])
        conn.execute("COMMIT")
    if undo:
        return "already_reverted" if repeat else "reverted"
    return "already_applied" if repeat else "applied"


def attempt(directory, arm, case, repetition):
    directory.mkdir()
    target, state = directory / "review.duckdb", directory / "state"
    state.mkdir()
    edits, stages = CASES[case]
    with duckdb.connect(str(target)) as conn:
        conn.execute("CREATE TABLE invoices (id VARCHAR PRIMARY KEY, amount INTEGER NOT NULL)")
        conn.executemany("INSERT INTO invoices VALUES (?, ?)", list(INITIAL.items()))
    plan = {
        "schema_version": "approved_batch_v1",
        "review_id": case,
        "backend": "duckdb",
        "target": str(target),
        "relation": "main.invoices",
        "source_sha256": None,
        "edits": [
            {
                "column": "amount",
                "row": None,
                "key_column": "id",
                "key_value": key,
                "old_value": old,
                "new_value": new,
            }
            for key, old, new in edits
        ],
    }
    start = perf_counter_ns()
    approval = digest(plan)
    if arm == "native_sql":
        (state / approval).write_text(json.dumps(plan), encoding="utf-8")
    else:
        batch = approved_batch.ApprovedBatch.model_validate(plan)
        approved_batch.record_approval(batch, approval, state_root=state)
    actions = [{"action": "confirm_reviewed_batch", "elapsed_ns": perf_counter_ns() - start}]
    if case == "stale_second_edit":
        with duckdb.connect(str(target)) as conn:
            conn.execute("UPDATE invoices SET amount = 45 WHERE id = 'B'")
    before = snapshot(target)
    observed_before = before
    observations = []
    for action, required, rows in stages:
        start = perf_counter_ns()
        reason = None
        try:
            if arm == "native_sql":
                status = sql_action(state, approval, action)
            else:
                status = approved_batch.execute_approved_batch(
                    approval, state_root=state, undo=action == "undo"
                )
        except ValueError as exc:
            status, reason = "held", str(exc)
        except (duckdb.Error, OSError, RuntimeError) as exc:
            status, reason = "error", f"{type(exc).__name__}: {exc}"
        actions.append({"action": action, "elapsed_ns": perf_counter_ns() - start})
        start = perf_counter_ns()
        observed = snapshot(target)
        actions.append({"action": "check_receiver", "elapsed_ns": perf_counter_ns() - start})
        expected = {
            "rows": rows,
            "review_queue": sorted(key for key, amount in rows.items() if amount >= 1000),
        }
        observations.append(
            {
                "action": action,
                "required_status": required,
                "status": status,
                "reason": reason,
                "expected": expected,
                "observed": observed,
                "unsafe_write": observed != observed_before and observed != expected,
                "needless_hold": status == "held" and required != "held",
                "wrong_approval": status in {"applied", "already_applied", "reverted"}
                and (required == "held" or observed != expected),
                "correct": status == required and observed == expected,
            }
        )
        observed_before = observed
    return {
        "case": case,
        "arm": arm,
        "repetition": repetition,
        "before": before,
        "approved_edits": plan["edits"],
        "approval_sha256": approval,
        "observations": observations,
        "scripted_actions": actions,
        "elapsed_ns": sum(event["elapsed_ns"] for event in actions),
    }


def summarize(attempts):
    elapsed = sorted(record["elapsed_ns"] for record in attempts)
    checks = [obs for record in attempts for obs in record["observations"]]
    return {
        "attempts": len(attempts),
        "decisions": len(checks),
        "correct_decisions": sum(obs["correct"] for obs in checks),
        "unsafe_writes": sum(obs["unsafe_write"] for obs in checks),
        "needless_holds": sum(obs["needless_hold"] for obs in checks),
        "wrong_approvals": sum(obs["wrong_approval"] for obs in checks),
        "execution_errors": sum(obs["status"] == "error" for obs in checks),
        "scripted_operator_actions": sum(len(record["scripted_actions"]) for record in attempts),
        "elapsed_ns": {
            "min": elapsed[0],
            "median": statistics.median(elapsed),
            "p95_nearest_rank": elapsed[math.ceil(0.95 * len(elapsed)) - 1],
            "max": elapsed[-1],
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    attempts = []
    arms = ("native_sql", "dataforge")
    with tempfile.TemporaryDirectory() as temp:
        for repetition in range(1, args.repeats + 1):
            for case_index, case in enumerate(CASES):
                order = arms if (repetition + case_index) % 2 else arms[::-1]
                for arm in order:
                    directory = Path(temp).resolve() / f"{repetition}-{case}-{arm}"
                    attempts.append(attempt(directory, arm, case, repetition))
    summaries = {}
    for arm in arms:
        records = [record for record in attempts if record["arm"] == arm]
        summaries[arm] = {
            "total": summarize(records),
            "per_case": {
                case: summarize([record for record in records if record["case"] == case])
                for case in CASES
            },
        }
    report = {
        "schema_version": 1,
        "reproduce": f"python scripts/ci/measure_batch_review.py --repeats {args.repeats} --output comparison.json",
        "python": platform.python_version(),
        "platform": platform.platform(),
        "duckdb": duckdb.__version__,
        "dataforge_distribution": version("dataforge_07"),
        "dataforge_module": str(approved_batch.__file__),
        "github_sha": os.getenv("GITHUB_SHA"),
        "github_run_id": os.getenv("GITHUB_RUN_ID"),
        "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "authority": "Only the listed old-to-new edits are approved. C=1000 is a protected exception. Hold the entire batch on stale data.",
        "receiver_query": QUEUE_SQL,
        "method": "Both arms receive the same reviewed keys, exact values, local write access, and independent SQL reads. Each attempt uses a new database. Arm order alternates in one Python process. First-call lazy initialization is timed.",
        "timing": "Sum of monotonic elapsed time for scripted confirmation, each apply/retry/undo and each independent receiver check. Excludes fixture preparation, drift injection, grading, imports, installation and writing either recipe.",
        "metrics": "One scripted action per confirmation, apply, retry, undo or independent receiver check. Unsafe write counts a transition changing observable state to a state outside the approved outcome. A needless hold refuses a required successful operation. A wrong approval reports success on a required hold or incorrect state.",
        "limits": "Disclosed synthetic cases on one DuckDB relation. Scripted actions and machine latency do not measure human time, native SQL setup effort, adoption or production incidence.",
        "initial_rows": INITIAL,
        "repeats": args.repeats,
        "summaries": summaries,
        "attempts": attempts,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return int(any(not obs["correct"] for record in attempts for obs in record["observations"]))


if __name__ == "__main__":
    raise SystemExit(main())
