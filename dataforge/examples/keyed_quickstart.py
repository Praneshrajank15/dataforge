"""Exercise the installed commands and inspect an independent recipient copy."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from dataforge.examples.check_invoices import matches_delivery

_INVOICES = b"invoice_id,amount\n004,100\n4,1000\n"
_CORRECTIONS = [
    {
        "where": {"invoice_id": "004"},
        "column": "amount",
        "expected_old_value": "100",
        "new_value": "90",
    }
]


def _command(root: Path, *args: str, confirmation: str = "") -> dict[str, str]:
    run = subprocess.run(
        [sys.executable, "-I", "-m", "dataforge", *args],
        cwd=root,
        input=confirmation,
        text=True,
        capture_output=True,
        check=False,
    )
    if run.returncode:
        raise ValueError(f"{args[0]} failed: {run.stderr.strip()}")
    return json.loads(run.stdout)


def run_example() -> dict[str, object]:
    with TemporaryDirectory() as directory:
        root = Path(directory)
        before, source, receiver = (
            root / name for name in ("original.csv", "invoices.csv", "recipient.csv")
        )
        before.write_bytes(_INVOICES)
        shutil.copyfile(before, source)
        shutil.copyfile(before, receiver)
        (root / "corrections.json").write_text(json.dumps(_CORRECTIONS), encoding="utf-8")
        digest = _command(
            root,
            "plan-batch",
            "invoices.csv",
            "--changes",
            "corrections.json",
            "--out",
            "plan.json",
        )["digest"]
        if source.read_bytes() != _INVOICES:
            raise ValueError("Planning changed the invoice file.")
        approved = _command(root, "approve-batch", "plan.json", confirmation=digest + "\n")
        if approved["status"] != "approved" or approved["digest"] != digest:
            raise ValueError("Approval did not match the reviewed plan.")
        _command(root, "apply-batch", digest)
        observations = {
            "source_after_apply": matches_delivery(before, source, corrected=True),
            "recipient_after_apply": matches_delivery(before, receiver, corrected=True),
        }
        shutil.copyfile(source, receiver)
        observations["recipient_after_refresh"] = matches_delivery(before, receiver, corrected=True)
        _command(root, "undo-batch", digest)
        observations["source_restored_byte_for_byte"] = source.read_bytes() == before.read_bytes()
        observations["recipient_after_undo_matches_original"] = matches_delivery(
            before, receiver, corrected=False
        )
        shutil.copyfile(source, receiver)
        observations["recipient_after_undo_refresh_matches_original"] = matches_delivery(
            before, receiver, corrected=False
        )
        expected = {
            "source_after_apply": True,
            "recipient_after_apply": False,
            "recipient_after_refresh": True,
            "source_restored_byte_for_byte": True,
            "recipient_after_undo_matches_original": False,
            "recipient_after_undo_refresh_matches_original": True,
        }
        if observations != expected:
            raise ValueError(f"Unexpected delivery or recovery: {observations}")
        return {"digest": digest, "approved_changes": _CORRECTIONS, "observations": observations}
