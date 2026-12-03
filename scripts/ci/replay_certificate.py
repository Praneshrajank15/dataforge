"""Replay one historical certificate test against two pinned DataForge revisions."""

import argparse
import csv
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import time
import traceback

PARENT = "ec2abfea65489d7bf4d4924f5f618c8b005c1e05"
GUARD = "c207617a6754e83d57ffc9939d94ad91f1b966c9"
TEST = "tests/integration/test_surface_uniformity.py"
NODE = "test_agent_receipt_is_a_verifiable_certificate"
HISTORICAL_AMOUNTS = ["100", "105", "98", "1020", "103", "101", "99", "102"]
POSITIVE_CSV = "dataforge/fixtures/premised_fd_10rows.csv"
POSITIVE_SCHEMA = "dataforge/fixtures/premised_fd_10rows.schema.yaml"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_historical_test(source, case, directory):
    path = source / TEST
    spec = importlib.util.spec_from_file_location("historical_test", path)
    test_module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = test_module
    spec.loader.exec_module(test_module)
    original_test = getattr(test_module, NODE)
    captured = {}

    def capture(frame, event, _arg):
        if frame.f_code is original_test.__code__:
            fixture = frame.f_locals.get("csv")
            if event == "line" and fixture is not None and "input_sha256" not in captured:
                captured["input_sha256"] = digest(fixture)
            if event == "return":
                captured.update(frame.f_locals)
            return capture
        return None

    failure = None
    sys.settrace(capture)
    try:
        original_test(directory)
    except AssertionError as exc:
        failure = traceback.extract_tb(exc.__traceback__)[-1]
    finally:
        sys.settrace(None)

    table = directory / "amounts.csv"
    schema = directory / "schema.yaml"
    expected = [
        {"id": str(index), "amount": amount}
        for index, amount in enumerate(HISTORICAL_AMOUNTS, start=1)
    ]
    result = captured["result"]
    if case == "parent":
        expected[3]["amount"] = "102"
        require(failure is None, f"Parent assertion failed: {failure}")
        require(result.applied is True, "Parent did not apply")
        require(captured["shallow"].ok and captured["deep"].ok, "Certificate drift")
        fixes = captured["receipt"].applied_fixes
        require(len(fixes) == 1 and fixes[0].verification_strength == "proven", "Fix drift")
    else:
        require(failure is not None, "Original assertion unexpectedly passed on guard")
        require(failure.name == NODE and failure.line == "assert result.applied is True",
                f"Wrong assertion failed: {failure}")
        require(result.applied is False, "Guard reported a write")
        require(result.issues_count == 1, "Guard no longer detects the issue")
        require([fix.detector_id for fix in result.held_fixes] == ["decimal_shift"],
                "Guard no longer holds the decimal_shift candidate")
        require(digest(table) == captured["input_sha256"], "Guard changed input bytes")
    rows = read_csv(table)
    require(rows == expected, f"Independent CSV read drifted: {rows}")
    return {
        "case": case,
        "test_sha256": digest(path),
        "input_sha256": captured["input_sha256"],
        "schema_sha256": digest(schema),
        "test": "pass" if failure is None else f"failed at line {failure.lineno}: {failure.line}",
        "applied": result.applied,
        "shallow_certificate": captured["shallow"].ok if "shallow" in captured else None,
        "deep_certificate": captured["deep"].ok if "deep" in captured else None,
        "strength": [fix.verification_strength for fix in fixes] if case == "parent" else [],
        "stored_row_4": rows[3]["amount"],
        "stored_sha256": digest(table),
        "issues": result.issues_count,
        "held_detectors": [fix.detector_id for fix in getattr(result, "held_fixes", [])],
    }


def run_control(source, with_rule, directory):
    import yaml
    from dataforge.agent import AgentRepairRequest, run_agent_repair
    from dataforge.cli.common import load_schema
    from dataforge.transactions.revert import revert_transaction

    table = directory / "office.csv"
    table.write_bytes((source / POSITIVE_CSV).read_bytes())
    schema_path = directory / "office.yaml"
    schema = yaml.safe_load((source / POSITIVE_SCHEMA).read_text(encoding="utf-8"))
    rule = schema["functional_dependencies"]
    if not with_rule:
        del schema["functional_dependencies"]
    schema_path.write_text(yaml.safe_dump(schema), encoding="utf-8")
    before = read_csv(table)
    before_sha = digest(table)
    (directory / "before.csv").write_bytes(table.read_bytes())
    expected = [row.copy() for row in before]
    [target] = [row for row in expected if row["id"] == "10"]
    require(target["city"].lower() == "bostonn", f"Unexpected fixture row: {target}")
    result = run_agent_repair(
        AgentRepairRequest(source_path=table, mode="apply",
                           schema=load_schema(schema_path), policy="deterministic")
    )
    if with_rule:
        target["city"] = "boston"
    after = read_csv(table)
    require(result.applied is with_rule, f"Unexpected write disposition: {result.applied}")
    require(after == expected, f"Unexpected changed rows: {after}")
    after_sha = digest(table)
    (directory / "after.csv").write_bytes(table.read_bytes())
    if with_rule:
        txn_id = result.to_receipt().txn_id
        require(txn_id, "Missing journal transaction")
        revert_transaction(txn_id, search_root=directory)
    require(digest(table) == before_sha and read_csv(table) == before, "Recovery drift")
    return {
        "case": "declared_dependency" if with_rule else "dependency_removed",
        "functional_dependencies": rule if with_rule else [],
        "applied": result.applied,
        "protected_rows": 9,
        "stored_row_10": next(row["city"] for row in after if row["id"] == "10"),
        "before_sha256": before_sha,
        "after_sha256": after_sha,
        "final_sha256": digest(table),
    }


def archive(repo, revision, destination, *paths):
    content = subprocess.check_output(["git", "-C", str(repo), "archive", revision, *paths])
    with tarfile.open(fileobj=io.BytesIO(content)) as archive_file:
        archive_file.extractall(destination, filter="data")


def replay(repo, case, evidence_dir):
    with tempfile.TemporaryDirectory(prefix="df-certificate-") as scratch:
        root = Path(scratch)
        source = root / "source"
        source.mkdir()
        archive(repo, PARENT if case == "parent" else GUARD, source, "dataforge")
        if case in ("parent", "guard"):
            archive(repo, PARENT, source, TEST)
        command = [sys.executable, "-I", str(Path(__file__).resolve()), "--worker", case]
        output = subprocess.check_output(
            command, cwd=source, env={**os.environ, "PYTHONUTF8": "1"}, text=True,
            encoding="utf-8", timeout=45,
        )
        if evidence_dir is not None:
            output_dir = evidence_dir / case
            output_dir.mkdir()
            for file in (root / "sample").glob("*"):
                if file.is_file():
                    (output_dir / file.name).write_bytes(file.read_bytes())
        return json.loads(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--without-dependency", action="store_true",
                        help="Change the positive control by removing its one declared rule.")
    parser.add_argument("--evidence-dir", type=Path,
                        help="Copy CSV and schema files to a new directory for inspection.")
    parser.add_argument("--worker", choices=["parent", "guard", "rule", "no-rule"],
                        help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        source = Path.cwd()
        sys.path.insert(0, str(source))
        directory = source.parent / "sample"
        directory.mkdir()
        if args.worker in ("parent", "guard"):
            result = run_historical_test(source, args.worker, directory)
        else:
            result = run_control(source, args.worker == "rule", directory)
        import dataforge

        require(Path(dataforge.__file__).is_relative_to(source), "Unexpected import origin")
        print(json.dumps(result))
        return
    started = time.perf_counter()
    if args.evidence_dir is not None:
        args.evidence_dir.mkdir()
    parent = replay(args.repo, "parent", args.evidence_dir)
    guard = replay(args.repo, "guard", args.evidence_dir)
    require(parent["test_sha256"] == guard["test_sha256"], "Historical test changed")
    require(parent["input_sha256"] == guard["input_sha256"], "Historical input changed")
    require(parent["schema_sha256"] == guard["schema_sha256"], "Historical schema changed")
    control = replay(args.repo, "no-rule" if args.without_dependency else "rule", args.evidence_dir)
    print(json.dumps({
        "python": sys.version.split()[0],
        "parent_revision": PARENT,
        "guard_revision": GUARD,
        "outcomes": [parent, guard, control],
        "replay_seconds": round(time.perf_counter() - started, 3),
    }, indent=2))


if __name__ == "__main__":
    main()
