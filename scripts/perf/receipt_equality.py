"""Snapshot and compare receipts and ordered traces from DataForge checkouts."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import statistics
import sys
from importlib.metadata import version
from pathlib import Path
from time import perf_counter
from typing import Any
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CASES = (
    "hospital_zero_config",
    "hospital_fixture",
    "hospital_oracle",
    "hospital_mined_proxy",
    "hospital_reviewed",
    "tax_2000_oracle",
    "tax_5000_oracle",
)


def select_project(project: Path) -> None:
    for directory in (project, project / "scripts" / "bench"):
        sys.path.insert(0, str(directory))


def oracle_request(dataset: Any, path: Path, rows: int | None = None) -> Any:
    from measure_deductive_coverage import (  # type: ignore[import-not-found]
        _schema_for,
        discover_oracle_fds,
    )

    from dataforge import RepairPipelineRequest

    dirty = dataset.dirty_df
    columns = tuple(str(column) for column in dirty.columns)
    fds = discover_oracle_fds(dataset.clean_df, columns=columns)
    schema = _schema_for(dirty, fds)
    _write_subject(path, dirty if rows is None else dirty.head(rows))
    return RepairPipelineRequest(source_path=path, schema=schema)


def _write_subject(path: Path, frame: Any) -> None:
    expected = frame.to_csv(index=False, lineterminator="\n").encode()
    if not path.exists():
        path.write_bytes(expected)
    elif path.read_bytes() != expected:
        raise ValueError(f"Existing input differs from pinned benchmark data: {path}")


def _requests(project: Path, inputs: Path, cases: list[str]) -> dict[str, Any]:
    from dataforge import RepairPipelineRequest
    from dataforge.cli.common import load_schema
    from dataforge.datasets.real_world import load_real_world_dataset
    from dataforge.schema_inference import (
        build_constraint_review_artifact,
        dump_constraint_review_artifact,
        infer_schema,
        infer_verification_schema,
        update_constraint_review_artifact,
    )
    from dataforge.table import read_csv

    inputs.mkdir(parents=True, exist_ok=True)
    requests = {}
    if any(case.startswith("hospital_") for case in cases):
        hospital = load_real_world_dataset("hospital")
        path = inputs / "hospital.csv"
        _write_subject(path, hospital.dirty_df)
        if "hospital_zero_config" in cases:
            requests["hospital_zero_config"] = RepairPipelineRequest(source_path=path)
        if "hospital_fixture" in cases:
            requests["hospital_fixture"] = RepairPipelineRequest(
                source_path=path, schema=load_schema(project / "fixtures" / "hospital_schema.yaml")
            )
        if "hospital_oracle" in cases:
            requests["hospital_oracle"] = oracle_request(hospital, path)
        if "hospital_mined_proxy" in cases:
            requests["hospital_mined_proxy"] = RepairPipelineRequest(
                source_path=path, schema=infer_verification_schema(read_csv(path))
            )
        if "hospital_reviewed" in cases:
            artifact = build_constraint_review_artifact(
                infer_schema(read_csv(path)),
                source_path=path,
                source_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            )
            reviewed = update_constraint_review_artifact(
                artifact,
                accept_ids=[
                    item.candidate_id
                    for item in artifact.candidates
                    if item.candidate.kind == "functional_dependency"
                ],
            )
            requests["hospital_reviewed"] = RepairPipelineRequest(
                source_path=path,
                constraints=reviewed,
                constraints_artifact_sha256=hashlib.sha256(
                    dump_constraint_review_artifact(reviewed).encode()
                ).hexdigest(),
            )
    if any(case.startswith("tax_") for case in cases):
        tax = load_real_world_dataset("tax")
        for rows in (2000, 5000):
            key = f"tax_{rows}_oracle"
            if key in cases:
                requests[key] = oracle_request(tax, inputs / f"tax_{rows}.csv", rows)
    return requests


def _run(request: Any, *, trace: bool) -> tuple[Any, dict[str, Any]]:
    from dataforge import run_repair_pipeline
    from dataforge.repairers.fd_violation import FDViolationRepairer
    from dataforge.verifier.smt import SMTVerifier

    propose = FDViolationRepairer.propose
    verify = SMTVerifier.verify
    stats: dict[str, Any] = {
        "fd": [],
        "smt": [],
        "fd_calls": 0,
        "smt_calls": 0,
        "fd_ms": 0.0,
        "smt_ms": 0.0,
    }

    def record_proposal(self: Any, issue: Any, *args: Any, **kwargs: Any) -> Any:
        started = perf_counter()
        result = propose(self, issue, *args, **kwargs)
        stats["fd_ms"] += (perf_counter() - started) * 1000
        stats["fd_calls"] += 1
        if trace:
            retry = kwargs.get("retry_context")
            stats["fd"].append(
                {
                    "issue": issue.model_dump(mode="json"),
                    "rejected_values": sorted(retry.rejected_values) if retry is not None else [],
                    "proposal": result.model_dump(mode="json") if result is not None else None,
                }
            )
        return result

    def record_verification(self: Any, df: Any, fixes: Any, *args: Any, **kwargs: Any) -> Any:
        started = perf_counter()
        result = verify(self, df, fixes, *args, **kwargs)
        stats["smt_ms"] += (perf_counter() - started) * 1000
        stats["smt_calls"] += 1
        if trace:
            stats["smt"].append(
                {
                    "proposals": [fix.model_dump(mode="json") for fix in fixes],
                    "result": result.model_dump(mode="json"),
                }
            )
        return result

    with (
        patch.object(FDViolationRepairer, "propose", record_proposal),
        patch.object(SMTVerifier, "verify", record_verification),
    ):
        started = perf_counter()
        result = run_repair_pipeline(request)
        stats["wall_ms"] = (perf_counter() - started) * 1000
    return result, stats


def _summary(samples: list[float]) -> dict[str, float]:
    return {
        "p50": round(statistics.median(samples), 3),
        "p95": round(sorted(samples)[math.ceil(0.95 * len(samples)) - 1], 3),
        "min": round(min(samples), 3),
        "max": round(max(samples), 3),
    }


def _canonical(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def _first_difference(before: Any, after: Any, at: str) -> str:
    if isinstance(before, dict) and isinstance(after, dict) and before.keys() == after.keys():
        for key in sorted(before):
            if _canonical(before[key]) != _canonical(after[key]):
                return _first_difference(before[key], after[key], f"{at}.{key}")
    if isinstance(before, list) and isinstance(after, list):
        for index, (left, right) in enumerate(zip(before, after, strict=False)):
            if _canonical(left) != _canonical(right):
                return _first_difference(left, right, f"{at}[{index}]")
        return f"{at}: length {len(before)} -> {len(after)}"
    return f"{at}: {repr(before)[:300]} -> {repr(after)[:300]}"


def _snapshot(requests: dict[str, Any]) -> dict[str, Any]:
    receipts, traces, metrics = {}, {}, {}
    for name, request in requests.items():
        result, stats = _run(request, trace=True)
        receipt = result.model_dump(mode="json")
        if receipt["receipt"]["txn_id"] is not None or receipt["transaction"] is not None:
            raise ValueError("Receipt comparison requires dry runs without transaction creation.")
        receipts[name] = receipt
        traces[name] = {key: stats.pop(key) for key in ("fd", "smt")}
        metrics[name] = stats
        print(
            f"{name} | issues={len(result.issues)} fixes={len(result.fixes)} "
            f"failures={len(result.failures)} FD calls={stats['fd_calls']} "
            f"SMT calls={stats['smt_calls']} safety={result.receipt.safety_verdict} "
            f"reason={result.receipt.reason}",
            flush=True,
        )
    return {
        "versions": {
            "python": sys.version.split()[0],
            "z3": version("z3-solver"),
            "smt_timeout_ms": os.environ.get("DATAFORGE_SMT_TIMEOUT_MS", "default"),
        },
        "receipts": receipts,
        "traces": traces,
        "metrics": metrics,
    }


def _compare(before_path: Path, after_path: Path) -> int:
    before = json.loads(before_path.read_text(encoding="utf-8"))
    after = json.loads(after_path.read_text(encoding="utf-8"))
    failures = []
    for key in ("versions", "receipts", "traces"):
        if _canonical(before[key]) != _canonical(after[key]):
            failures.append(_first_difference(before[key], after[key], f"$.{key}"))
    if failures:
        print("\n".join(failures))
        return 1
    print(f"Matched {len(before['receipts'])} results and their ordered proposal/SMT traces.")
    return 0


def _benchmark(requests: dict[str, Any], runs: int) -> dict[str, Any]:
    records = {}
    fields = ("wall_ms", "fd_ms", "smt_ms")
    for name, request in requests.items():
        _run(request, trace=False)
        samples = [_run(request, trace=False)[1] for _ in range(runs)]
        records[name] = {
            "samples": [{field: sample[field] for field in fields} for sample in samples],
            **{field: _summary([sample[field] for sample in samples]) for field in fields},
        }
        print(name, records[name], flush=True)
    return records


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run both checkouts with the same interpreter and shared external inputs."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("snapshot", "benchmark"):
        subject = commands.add_parser(command)
        subject.add_argument("--project", type=Path, default=PROJECT_ROOT)
        subject.add_argument("--inputs", type=Path, required=True)
        subject.add_argument("--artifact", type=Path, required=True)
        subject.add_argument("--case", action="append", choices=CASES)
        if command == "benchmark":
            subject.add_argument("--runs", type=int, default=7)
    compare = commands.add_parser("compare")
    compare.add_argument("before", type=Path)
    compare.add_argument("after", type=Path)
    args = parser.parse_args()
    if args.command == "compare":
        return _compare(args.before, args.after)
    if args.command == "benchmark" and args.runs < 1:
        parser.error("--runs must be positive")
    project = args.project.resolve()
    select_project(project)
    requests = _requests(project, args.inputs.resolve(), args.case or list(CASES))
    payload = _snapshot(requests) if args.command == "snapshot" else _benchmark(requests, args.runs)
    args.artifact.parent.mkdir(parents=True, exist_ok=True)
    args.artifact.write_text(_canonical(payload) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
