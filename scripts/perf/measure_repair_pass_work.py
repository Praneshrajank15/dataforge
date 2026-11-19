"""Count work in the full hospital oracle dry run through the shipped Table path.

Index scans count fallback lookups reported by DeterminantGroupIndex across the pipeline.
The detector builds its own partitions, and Direct uses an independent grouping implementation.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from contextlib import nullcontext
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Final
from unittest.mock import patch

from measure_verifier_work import count_solver_work  # type: ignore[import-not-found]
from receipt_equality import (  # type: ignore[import-not-found]
    PROJECT_ROOT,
    oracle_request,
    select_project,
)

# Rounded up from 20% headroom above the observed 9,410 grounds, 1,034 Z3 values,
# 3,027 tracked assertions, and 2,694 vote computations after scoped grounding.
BUDGETS: Final[dict[str, int]] = {
    "ground_assertions": 11292,
    "z3_value_constructions": 1241,
    "tracked_assertions": 3633,
    "vote_computations": 3233,
    "index_scans": 0,
}

# A smaller or silently bypassed workload can pass any upper bound. Pin the observable work
# population so a different premise, skipped checks, or a default-mode change fails explicitly.
EXPECTED_WORKLOAD: Final[dict[str, int]] = {
    "rows": 1000,
    "columns": 20,
    "functional_dependencies": 53,
    "fd_proposal_calls": 8244,
    "solver_checks": 397,
    "planned_fixes": 54,
}


def measure() -> dict[str, Any]:
    """Run the native repair pipeline and collect solver, vote, and determinant-index counts."""
    from dataforge import run_repair_pipeline
    from dataforge.datasets.real_world import load_real_world_dataset
    from dataforge.fd_index import DeterminantGroupIndex
    from dataforge.repairers.fd_violation import FDViolationRepairer
    from dataforge.table import Table

    oracle = load_real_world_dataset("hospital")
    propose = FDViolationRepairer.propose
    table_vote = getattr(FDViolationRepairer, "_table_vote", None)
    rows_for_key = DeterminantGroupIndex.rows_for_key
    index_counts: Counter[str] = Counter()
    vote_inputs: set[tuple[int, tuple[str, ...], str, int, tuple[int, ...]]] = set()
    votes: int | None = None
    proposal_calls = 0

    def count_proposal(repairer: Any, issue: Any, df: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal votes, proposal_calls
        if not isinstance(df, Table):
            raise RuntimeError("FD proposals must use dataforge.table.Table.")
        prior = getattr(repairer, "vote_computations", None)
        result = propose(repairer, issue, df, *args, **kwargs)
        if prior is not None:
            votes = (votes or 0) + repairer.vote_computations - prior
        proposal_calls += 1
        return result

    def count_vote_input(repairer: Any, df: Any, row: int, fd: Any) -> Any:
        assert table_vote is not None
        vote = table_vote(repairer, df, row, fd)
        if vote is not None:
            # Within one determinant revision, the first row uniquely identifies its group.
            vote_inputs.add((id(df), tuple(fd.determinant), fd.dependent, vote.rows[0], vote.stamp))
        return vote

    def count_index_lookup(index: Any, df: Any, *args: Any, **kwargs: Any) -> Any:
        if not isinstance(df, Table):
            raise RuntimeError("The determinant index must use dataforge.table.Table.")
        builds, hits, scans = index.builds, index.hits, index.scans
        rows = rows_for_key(index, df, *args, **kwargs)
        index_counts["index_builds"] += index.builds - builds
        index_counts["index_hits"] += index.hits - hits
        index_counts["index_scans"] += index.scans - scans
        return rows

    with TemporaryDirectory(prefix="dataforge-repair-pass-") as tmp:
        source = Path(tmp) / "hospital.csv"
        request = oracle_request(oracle, source)
        schema = request.repair_schema
        if request.mode != "dry_run" or schema is None or not request.require_independent_agreement:
            raise RuntimeError(
                "The counted workload requires an oracle-premise differential dry run."
            )
        original_source = source.read_bytes()
        observe_votes = (
            patch.object(FDViolationRepairer, "_table_vote", count_vote_input)
            if table_vote is not None
            else nullcontext()
        )
        with (
            count_solver_work() as solver_counts,
            patch.object(FDViolationRepairer, "propose", count_proposal),
            patch.object(DeterminantGroupIndex, "rows_for_key", count_index_lookup),
            observe_votes,
        ):
            result = run_repair_pipeline(request)
        if (
            source.read_bytes() != original_source
            or result.transaction is not None
            or result.receipt.txn_id is not None
        ):
            raise RuntimeError("The dry run changed transaction state or the source.")

    workload = {
        "rows": len(oracle.dirty_df),
        "columns": len(oracle.dirty_df.columns),
        "functional_dependencies": len(schema.functional_dependencies),
        "fd_proposal_calls": proposal_calls,
        "solver_checks": solver_counts["solver_checks"],
        "planned_fixes": len(result.fixes),
    }
    if workload != EXPECTED_WORKLOAD:
        differences = ", ".join(
            f"{name} expected {expected}, got {workload[name]}"
            for name, expected in EXPECTED_WORKLOAD.items()
            if workload[name] != expected
        )
        raise RuntimeError(
            f"Workload changed ({differences}). "
            f"Receipt safety={result.receipt.safety_verdict}, reason={result.receipt.reason}."
        )

    value_counts = {name: solver_counts[name] for name in ("StringVal", "IntVal", "RealVal")}
    totals = {
        "ground_assertions": solver_counts["ground_assertions"],
        "z3_value_constructions": sum(value_counts.values()),
        "tracked_assertions": solver_counts["tracked_assertions"],
        "vote_computations": votes,
        "index_scans": index_counts["index_scans"],
    }
    for name, count in totals.items():
        if name != "index_scans" and count == 0:
            raise RuntimeError(f"No {name} was recorded for this workload.")
    if not index_counts["index_builds"] or not index_counts["index_hits"]:
        raise RuntimeError("No determinant index builds or hits were recorded for this workload.")
    if votes is not None and votes > len(vote_inputs):
        raise RuntimeError(
            f"Computed {votes:,} votes for only {len(vote_inputs):,} distinct inputs."
        )

    return {
        "schema": 1,
        "corpus": "hospital",
        "premise": "oracle",
        "table_type": "dataforge.table.Table",
        "z3_version": version("z3-solver"),
        "workload": workload,
        "receipt_safety_verdict": result.receipt.safety_verdict,
        "receipt_reason": result.receipt.reason,
        "index_builds": index_counts["index_builds"],
        "index_hits": index_counts["index_hits"],
        "distinct_vote_inputs": len(vote_inputs) if table_vote is not None else None,
        "value_constructions_by_type": value_counts,
        "totals": totals,
        "budgets": dict(BUDGETS),
    }


def _check(totals: dict[str, int | None]) -> list[str]:
    failures = []
    for name, ceiling in BUDGETS.items():
        observed = totals.get(name)
        if observed is None:
            failures.append(f"{name}: work was not measured in this checkout.")
        elif observed > ceiling:
            failures.append(f"{name}: {observed:,} exceeds the budget of {ceiling:,}.")
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=PROJECT_ROOT, help="DataForge checkout.")
    parser.add_argument("--artifact", type=Path, help="Write the measured counts as JSON.")
    parser.add_argument("--check", action="store_true", help="Enforce the counted-work budgets.")
    args = parser.parse_args()
    select_project(args.project.resolve())
    payload = measure()
    if args.artifact is not None:
        args.artifact.parent.mkdir(parents=True, exist_ok=True)
        args.artifact.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

    print(f"Full hospital oracle repair pass, {payload['workload']['solver_checks']} solver checks")
    for name, count in payload["totals"].items():
        observed = f"{count:,}" if count is not None else "unmeasured"
        print(f"  {name:24} {observed:>10} (budget {BUDGETS[name]:,})")
    print(f"  {'index_builds':24} {payload['index_builds']:>10,}")
    print(f"  {'index_hits':24} {payload['index_hits']:>10,}")
    failures = _check(payload["totals"]) if args.check else []
    if failures:
        print("\nCounted-work budget FAILED:")
        print("\n".join(f"  - {failure}" for failure in failures))
        return 1
    if args.check:
        print("\nCounted-work budgets held.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
