"""Qualify a wheel installation through the same commands the owner uses."""

import csv
import hashlib
import json
import os
import subprocess
import sys
import sysconfig
from pathlib import Path
from tempfile import TemporaryDirectory


def cli(root, *args, ok=True, confirmation="", program="dataforge"):
    exe = Path(sysconfig.get_path("scripts")) / (program + (".exe" if os.name == "nt" else ""))
    result = subprocess.run(
        [exe, *args], cwd=root, input=confirmation, capture_output=True, text=True
    )
    assert (result.returncode == 0) == ok, (args, result.stdout, result.stderr)
    return result


def run():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        source = root / "invoices.csv"
        corrections = root / "corrections.json"
        change = {
            "where": {"invoice_id": "004"},
            "column": "amount",
            "expected_old_value": "100",
            "new_value": "90",
        }
        initial = b"invoice_id,amount\n004,100\n4,1000\n"
        source.write_bytes(initial)
        corrections.write_text(json.dumps([change]), encoding="utf-8")
        args = ("plan-batch", "invoices.csv", "--changes", "corrections.json", "--out", "plan.json")
        planned = cli(root, *args)
        assert json.loads(planned.stderr) == change
        digest = json.loads(planned.stdout)["digest"]
        plan = root / "plan.json"
        batch = json.loads(plan.read_bytes())
        assert batch["source_sha256"] == hashlib.sha256(initial).hexdigest()
        assert not (root / ".dataforge").exists()
        assert source.read_bytes() == initial
        cli(root, *args, ok=False)
        assert json.loads(plan.read_bytes()) == batch
        cli(root, "apply-batch", digest, ok=False)
        cli(root, "approve-batch", "plan.json", confirmation=digest + "\n")
        reordered = b"invoice_id,amount\n4,1000\n004,100\n"
        source.write_bytes(reordered)
        cli(root, "apply-batch", digest, ok=False)
        assert source.read_bytes() == reordered
        source.write_bytes(initial)
        cli(root, "apply-batch", digest)
        with source.open(newline="", encoding="utf-8") as handle:
            assert list(csv.reader(handle)) == [
                ["invoice_id", "amount"],
                ["004", "90"],
                ["4", "1000"],
            ]
        cli(root, "undo-batch", digest)
        assert source.read_bytes() == initial
        plan.unlink()
        cli(root, "apply-batch", digest, ok=False)
        fresh = json.loads(cli(root, *args, "--review-id", "second-review").stdout)["digest"]
        assert fresh != digest
        cli(root, "apply-batch", fresh, ok=False)
        cli(root, "approve-batch", "plan.json", confirmation=fresh + "\n")
        cli(root, "apply-batch", fresh)
        cli(root, "undo-batch", fresh)
        assert source.read_bytes() == initial
        plan.unlink()
        invalid = [
            (initial + b"4,75\n", [change]),
            (initial + b"8,10,extra\n", [change]),
            (initial, [change, dict(change, where={"invoice_id": "missing"})]),
            (initial, [dict(change, expected_old_value="99")]),
            (initial, [dict(change, column="invoice_id", expected_old_value="004")]),
            (initial, [change, change]),
            (initial, [dict(change, where={"invoice_id": 4})]),
            (initial, [dict(change, expected_old_value=None)]),
            (initial, [dict(change, where={"invoice_id": "004", "amount": "100"})]),
            (initial, [change, dict(change, where={"amount": "1000"})]),
        ]
        for input_bytes, changes in invalid:
            source.write_bytes(input_bytes)
            corrections.write_text(json.dumps(changes), encoding="utf-8")
            cli(root, *args, ok=False)
            assert not plan.exists() and source.read_bytes() == input_bytes
        demo = json.loads(cli(root, "quickstart", "--json").stdout)
        assert demo["observations"] == {
            "source_after_apply": True,
            "recipient_after_apply": False,
            "recipient_after_refresh": True,
            "source_restored_byte_for_byte": True,
            "recipient_after_undo_matches_original": False,
            "recipient_after_undo_refresh_matches_original": True,
        }
        original = root / "original.csv"
        original.write_bytes(initial)
        receiver = root / "received.csv"

        def check(data, expected_status):
            receiver.write_bytes(data)
            process = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-m",
                    "dataforge.examples.check_invoices",
                    str(original),
                    str(receiver),
                    "--after-correction",
                ],
                cwd=root,
                capture_output=True,
            )
            assert process.returncode == expected_status, process.stderr

        check(b"invoice_id,amount\n4,1000\n004,90\n", 0)
        check(b"invoice_id,amount\n004,90\n4,100\n", 1)
        check(b"invoice_id,amount\n004,90\n4,1000\n4,1000\n", 1)
        source.write_bytes(initial)
        for col in ("invoice_id", "amount"):
            hook = cli(
                root,
                "--relation",
                "main.invoices",
                "--column",
                col,
                "--mode",
                "apply",
                "--input-csv",
                str(source),
                "--target-path",
                str(root / "target"),
                program="dataforge-dbt",
            )
            files = list((root / "target" / "dataforge_txns").glob("*.jsonl"))
            (receipt_file,) = [
                path for path in files if json.loads(path.read_bytes())["column"] == col
            ]
            receipt = json.loads(receipt_file.read_bytes())
            assert str(receipt_file) in hook.stderr
            assert receipt["inspected_target"] == str(source.resolve())
            assert receipt["outcome"] == "export_inspected" and receipt["apply_receipt"] is None
        assert len(files) == 2 and source.read_bytes() == initial
        return {
            "installed_dbt_export_receipts": len(files),
            "planned_digest": digest,
            "invalid_plans_held": len(invalid),
            "reordered_source_held": True,
            "fresh_approval_after_undo": fresh != digest,
            "delivered_rows_checked": 2,
            "quickstart": demo["observations"],
            "receiver_controls": 3,
        }


if __name__ == "__main__":
    Path(sys.argv[1]).write_text(json.dumps(run(), indent=2), encoding="utf-8")
