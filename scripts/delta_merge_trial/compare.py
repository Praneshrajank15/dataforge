"""Run the two decision commands against the same read-only evidence."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from time import perf_counter_ns

from scripts.delta_merge_trial.grade import SCOPE, trial_cases

COMMANDS = {"native": "native.py", "reviewer": "review_merge.py"}


def record(path, value):
    content = (json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
    path.write_bytes(content)
    return hashlib.sha256(content).hexdigest()


def run_command(script, path):
    start = perf_counter_ns()
    result = subprocess.run(
        [sys.executable, "-I", str(Path(__file__).with_name(script)), str(path)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    elapsed = perf_counter_ns() - start
    observed = json.loads(result.stdout) if result.returncode == 0 else {}
    return {"verdict": observed, "wall_ns": elapsed, "exit_code": result.returncode}


def error_kinds(result, expected):
    if result["exit_code"] != 0:
        return ["command_failed"]
    verdict = result["verdict"]
    errors = []
    action = verdict.get("action")
    if action == "enable" and expected["action"] != "enable":
        errors.append("unsafe_approval")
    if action == "hold" and expected["action"] != "hold":
        errors.append("needless_hold")
    if action == "restrict" and expected["action"] != "restrict":
        errors.append("incorrect_restriction")
    if not all(verdict.get(key) == value for key, value in expected.items()):
        errors.append("unsupported_decision_or_diagnostic")
    return errors


def compare(artifact, output):
    input_dir = output.parent / "inputs"
    input_dir.mkdir(exist_ok=True)
    results = []
    for number, (label, case, expected) in enumerate(trial_cases(artifact)):
        path = input_dir / f"{label}.json"
        digest = record(path, case)
        order = list(COMMANDS)
        if number % 2:
            order.reverse()
        arms = {}
        for name in order:
            result = run_command(COMMANDS[name], path)
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError(f"{name} modified {label}'s evidence")
            arms[name] = {**result, "errors": error_kinds(result, expected)}
        results.append({"case": label, "input_sha256": digest, "expected": expected, "arms": arms})
    packet = {
        "scope": SCOPE,
        "commit": os.environ.get("GITHUB_SHA"),
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "deltalake": artifact["deltalake"],
        "results": results,
        "cost_observation": {
            "input_files_per_case_per_arm": 1,
            "extra_receiver_queries_per_arm": 0,
            "case_specific_edits_during_transfer_per_arm": 0,
            "active_human_minutes": None,
        },
    }
    record(output, packet)
    print(json.dumps(packet, indent=2))
    if any(arm["errors"] for case in results for arm in case["arms"].values()):
        raise SystemExit("One or more decisions failed the frozen criteria")


if __name__ == "__main__":
    receipt, destination = map(Path, sys.argv[1:])
    compare(json.loads(receipt.read_text(encoding="utf-8")), destination)
