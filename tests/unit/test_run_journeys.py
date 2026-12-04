"""The owner command must reject a green workflow that lost a receiver."""

from __future__ import annotations

import contextlib
import io
import json
import runpy
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

RUNNER = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/ci/run_journeys.py"))
SHA = "a" * 40
OPENENV = "Installed OpenEnv / real HTTP"
STATE = "Check state and cleanup across two episodes"


def success(name):
    return {"name": name, "status": "completed", "conclusion": "success"}


def complete_receipt():
    jobs = [
        {**success(name), "steps": [success(step) for step in steps]}
        for name, steps in RUNNER["required_jobs"]().items()
    ]
    return {"headSha": SHA, "url": "offline-run", "conclusion": "success", "jobs": jobs}


def owner_command(receipt):
    # Stub the gh transport only. Dispatch selection, verdict and exit code are real.
    listing = [{"displayTitle": "DataForge journeys fixed", "databaseId": 42, "url": "offline"}]
    with (
        patch.object(sys, "argv", ["run_journeys.py"]),
        patch.object(RUNNER["uuid"], "uuid4", return_value=SimpleNamespace(hex="fixed")),
        patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)),
        patch.object(
            subprocess,
            "check_output",
            side_effect=[SHA, json.dumps(listing), json.dumps(receipt)],
        ),
        contextlib.redirect_stdout(io.StringIO()),
        contextlib.redirect_stderr(io.StringIO()) as stderr,
    ):
        return RUNNER["main"](), stderr.getvalue()


class TestJourneyVerdict(unittest.TestCase):
    def test_complete_receipt_allows_an_intentionally_skipped_live_job(self):
        receipt = complete_receipt()
        receipt["jobs"].append({**success("Live demo"), "conclusion": "skipped", "steps": []})
        self.assertEqual(owner_command(receipt), (0, ""))

    def test_green_workflow_with_incomplete_evidence_fails(self):
        receipt = complete_receipt()
        others = [job for job in receipt["jobs"] if job["name"] != OPENENV]
        job = next(job for job in receipt["jobs"] if job["name"] == OPENENV)
        step = next(step for step in job["steps"] if step["name"] == STATE)
        for reason, changes, label in (
            ("empty", {"jobs": []}, OPENENV),
            ("missing job", {"jobs": others}, OPENENV),
            ("duplicate job", {"jobs": [*others, job, job]}, OPENENV),
            ("skipped job", {"jobs": [*others, {**job, "conclusion": "skipped"}]}, OPENENV),
            ("wrong revision", {"headSha": "b" * 40}, "Expected revision"),
            ("failed workflow", {"conclusion": "failure"}, "Workflow conclusion"),
        ):
            with self.subTest(reason=reason):
                exit_code, diagnostics = owner_command({**receipt, **changes})
                self.assertNotEqual(exit_code, 0)
                self.assertIn(label, diagnostics)

        for reason, steps in (
            ("missing step", []),
            ("duplicate step", [step, step]),
            ("skipped step", [{**step, "conclusion": "skipped"}]),
            ("unfinished step", [{**step, "status": "in_progress"}]),
        ):
            with self.subTest(reason=reason):
                jobs = [*others, {**job, "steps": steps}]
                exit_code, diagnostics = owner_command({**receipt, "jobs": jobs})
                self.assertNotEqual(exit_code, 0)
                self.assertIn(STATE, diagnostics)


if __name__ == "__main__":
    unittest.main()
