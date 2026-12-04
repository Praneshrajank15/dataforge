"""Reopen an installed CLI's approved CSV and its journal after each write."""

from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.metadata
import json
import os
import runpy
import stat
import subprocess
import sys
import tempfile
from importlib import resources
from pathlib import Path


def access(path: Path) -> dict[str, object]:
    metadata = path.stat()
    acl = "system.posix_acl_access"
    return {
        "mode": oct(stat.S_IMODE(metadata.st_mode)),
        "uid": metadata.st_uid,
        "gid": metadata.st_gid,
        "acl": os.getxattr(path, acl).hex() if acl in os.listxattr(path) else None,
    }


def check_repair_snapshot(directory: Path) -> dict[str, object]:
    """Read back the other CLI writer's durable copies of the source."""
    directory.mkdir()
    fixtures = resources.files("dataforge").joinpath("fixtures")
    source = directory / "premised_fd_10rows.csv"
    schema = directory / "premised_fd_10rows.schema.yaml"
    for path in (source, schema):
        path.write_bytes(fixtures.joinpath(path.name).read_bytes())
    source.chmod(0o600)
    before = source.read_bytes()
    cli = runpy.run_path(str(Path(__file__).with_name("installed_csv_delivery.py")))["cli"]
    result = json.loads(
        cli(directory, "repair", source.name, "--schema", schema.name, "--apply", "--json")
    )
    txn = result["receipt"]["txn_id"]
    state = directory / ".dataforge"
    snapshot = state / "snapshots" / f"{txn}.bin"
    journal = state / "transactions" / f"{txn}.jsonl"
    assert snapshot.read_bytes() == before
    assert source.read_bytes() != before
    modes = {p.name: access(p)["mode"] for p in (source, snapshot, journal)}
    cli(directory, "revert", txn, "--search-root", str(directory), "--json")
    assert source.read_bytes() == before
    events = [json.loads(line)["event_type"] for line in journal.read_text().splitlines()]
    assert events == ["created", "applied", "reverted"]
    return {
        "case": "repair-snapshot-and-journal",
        "modes": modes,
        "pass": set(modes.values()) == {"0o600"},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--observe", action="store_true", help="Report the installed release's verdict."
    )
    parser.add_argument("--acl", action="store_true", help="Exercise Linux ACLs using setfacl.")
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("This receiver check requires Linux.")
    helpers = runpy.run_path(str(Path(__file__).with_name("installed_approved_batch.py")))
    original = helpers["CSV"]
    cases = [("owner-only", 0o600), ("group-readable", 0o640)]
    if args.acl:
        cases.extend([("named-acl", 0o640), ("parent-default-acl", 0o640)])
    observations = []
    old_umask = os.umask(0o022)
    try:
        with tempfile.TemporaryDirectory() as temp:
            observations.append(check_repair_snapshot(Path(temp).resolve() / "ordinary-repair"))
            for name, mode in cases:
                directory = Path(temp).resolve() / name
                directory.mkdir()
                target = directory / "invoices.csv"
                target.write_bytes(original)
                target.chmod(mode)
                if name == "named-acl":
                    subprocess.run(["setfacl", "-m", "u:42424:r--", target], check=True)
                if name == "parent-default-acl":
                    subprocess.run(["setfacl", "-m", "d:u:42424:rw", directory], check=True)
                expected = access(target)
                state = directory / "operator"
                digest = helpers["approve"](helpers["csv_plan"](target), state, directory)
                record_dir = state / "approved-batches"
                journal = record_dir / f"{digest}.json"
                for command, phase in (
                    (None, "approved"),
                    ("apply-batch", "applied"),
                    ("undo-batch", "reverted"),
                ):
                    if command:
                        helpers["command"](
                            "dataforge", command, digest, "--state-root", state, response=phase
                        )
                    recorded = json.loads(journal.read_bytes())
                    assert recorded["status"] == phase
                    assert list(record_dir.glob("*.json")) == [journal]
                    expected_rows = [["id", "amount"], ["A", "100"], ["B", "40"], ["C", "1000"]]
                    if phase == "applied":
                        expected_rows[1][1], expected_rows[2][1] = "90", "50"
                    else:
                        assert target.read_bytes() == original
                    with target.open(newline="", encoding="utf-8") as reader:
                        assert list(csv.reader(reader)) == expected_rows
                    actual = access(target)
                    journal_access = access(journal)
                    observations.append(
                        {
                            "case": name,
                            "phase": phase,
                            "expected": expected,
                            "actual": actual,
                            "journal_access": journal_access,
                            "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                            "pass": actual == expected
                            and journal_access["mode"] == "0o600"
                            and journal_access["acl"] is None,
                        }
                    )
    finally:
        os.umask(old_umask)
    passed = all(item["pass"] for item in observations)
    print(
        json.dumps(
            {
                "distribution": importlib.metadata.version("dataforge-07"),
                "observations": observations,
                "verdict": "pass" if passed else "fail",
            },
            indent=2,
        )
    )
    return 0 if passed or args.observe else 1


if __name__ == "__main__":
    sys.exit(main())
