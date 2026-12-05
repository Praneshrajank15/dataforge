"""Read back what an installed CLI delivers to an independent recipient."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[2] / "dataforge" / "fixtures"


def cli(directory: Path, *args: str, expected: int = 0, expected_diagnostic: str = "") -> str:
    executable = shutil.which("dataforge", path=str(Path(sys.executable).parent))
    assert executable is not None, "Installed DataForge CLI is missing"
    result = subprocess.run(
        [executable, *args], cwd=directory, capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == expected, (args, result.returncode, result.stdout, result.stderr)
    if expected_diagnostic:
        assert expected_diagnostic in result.stderr, result.stderr
    else:
        assert not result.stderr, result.stderr
    return result.stdout


def check_attestation(workspace: Path, evidence: Path, *, check_version: bool = False) -> None:
    producer = workspace / "producer"
    producer.mkdir()
    evidence.mkdir()
    source = "premised_fd_10rows.csv"
    schema = "premised_fd_10rows.schema.yaml"
    for name in (source, schema):
        shutil.copyfile(FIXTURES / name, producer / name)
    original = (producer / source).read_bytes()
    result = json.loads(cli(producer, "repair", source, "--schema", schema, "--apply", "--json"))
    edited = (producer / source).read_bytes()
    rows = list(csv.reader(io.StringIO(edited.decode("utf-8"))))
    expected = list(csv.reader(io.StringIO(original.decode("utf-8"))))
    assert expected[-1] == ["10", "MA", "bostonn"], expected
    expected[-1][-1] = "boston"
    assert rows == expected, rows
    (evidence / "table.csv").write_bytes(edited)
    (evidence / "attestation.json").write_text(json.dumps(result["attestation"]), encoding="utf-8")
    (evidence / "mismatched.csv").write_bytes(original)

    for table, code, diagnostic in (
        ("table.csv", 0, "Attestation verified"),
        ("mismatched.csv", 1, "Attestation REJECTED"),
    ):
        output = cli(
            evidence,
            "attest",
            "verify",
            "attestation.json",
            "--data",
            table,
            "--json",
            expected=code,
            expected_diagnostic=diagnostic,
        )
        verdict, _ = json.JSONDecoder().raw_decode(output)
        assert verdict["ok"] is (code == 0), verdict
    txn_id = result["receipt"]["txn_id"]
    cli(producer, "revert", txn_id, "--search-root", ".", "--json")
    assert (producer / source).read_bytes() == original
    assert (evidence / "table.csv").read_bytes() == edited
    if check_version:
        installed_version = version("dataforge-07")
        assert cli(producer, "--version").strip() == f"dataforge {installed_version}"
        delivered = json.loads((evidence / "attestation.json").read_text(encoding="utf-8"))
        producer_version = delivered["predicate"]["tool"]["version"]
        assert producer_version == installed_version, (producer_version, installed_version)
    print("Attestation delivery: Python accepted the delivered file and rejected the original")


def assert_private_export(report: str, canaries: tuple[str, ...]) -> None:
    for canary in canaries:
        assert canary not in report, "Private report contains an input canary"


def check_warehouse_boundary(workspace: Path) -> None:
    for backend in ("snowflake", "bigquery", "databricks"):
        target = f"warehouse://{backend}?relation=example.invoices&row_id=id"
        report = json.loads(cli(workspace, "repair", target, "--dry-run", "--json"))
        plan = report["patch_plan"]
        assert (plan["backend"], plan["relation"]) == (backend, "example.invoices")
        assert plan["cost_estimate"]["rows_scanned"] == 0 and plan["operations"] == []
        assert plan["apply_supported"] is False and report["apply_receipt"] is None
        assert plan["audit_metadata"]["adapter_status"] == "dry_run_only"
        cli(
            workspace,
            "repair",
            target,
            "--apply",
            "--json",
            expected=1,
            expected_diagnostic="Apply is disabled",
        )
    assert not list(workspace.iterdir()), "Cloud boundary created unexpected local artifacts"
    print("Warehouse boundary: each placeholder scanned zero rows and refused a write")


def check_private_report(workspace: Path) -> None:
    source = workspace / "private-path-canary.csv"
    column = "private-column-canary"
    cell = "private-cell-canary"
    original = (
        f"region,{column}\n" + "WI,Milwaukee\n" * 5 + "MA,Boston\n" * 5 + f"MA,{cell}\n"
    ).encode("utf-8")
    source.write_bytes(original)
    (workspace / "schema.yaml").write_text(
        f"functional_dependencies:\n  - determinant: [region]\n    dependent: {column}\n",
        encoding="utf-8",
    )
    output = cli(
        workspace,
        "measure-on-my-table",
        source.name,
        "--schema",
        "schema.yaml",
        "--plants",
        "2",
        "--report",
        "report.json",
        "--json",
    )
    raw = (workspace / "report.json").read_text(encoding="utf-8")
    canaries = (source.name, column, cell)
    for report in (raw, output):
        assert_private_export(report, canaries)
    payload = json.loads(raw)
    assert payload == json.loads(output)
    assert payload["table_digest"] == hashlib.sha256(original).hexdigest()
    assert payload["plants_placed"] == 2
    assert (
        sum(
            payload[key]
            for key in (
                "repaired_a_planted_error",
                "wrong_value_on_a_planted_error",
                "missed_a_planted_error",
            )
        )
        == 2
    )
    assert source.read_bytes() == original
    negative = json.dumps({**payload, "unexpected_field": cell})
    try:
        assert_private_export(negative, canaries)
    except AssertionError:
        print("Private report control: canary disclosure rejected")
    else:
        raise AssertionError("Private report check accepted a disclosed value")
    print("Private measurement: independent reader confirmed counts, digest and canary exclusion")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        workspace = Path(directory)
        mode, *arguments = sys.argv[1:]
        if mode in ("attestation", "candidate-attestation"):
            check_attestation(
                workspace,
                Path(arguments[0]).resolve(),
                check_version=mode == "candidate-attestation",
            )
        elif mode == "measurement":
            check_private_report(workspace)
        elif mode == "warehouse":
            check_warehouse_boundary(workspace)
        else:
            raise ValueError(f"Unknown check: {mode}")
