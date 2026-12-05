"""The owner command must reject a green workflow that lost a receiver."""

from __future__ import annotations

import contextlib
import io
import json
import runpy
import shutil
import subprocess
import sys
import tempfile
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


def owner_command(receipt, *, args=(), download=None):
    # Stub the gh transport only. Dispatch selection, verdict and exit code are real.
    listing = [{"displayTitle": "DataForge journeys fixed", "databaseId": 42, "url": "offline"}]
    with (
        patch.object(sys, "argv", ["run_journeys.py", *args]),
        patch.object(RUNNER["uuid"], "uuid4", return_value=SimpleNamespace(hex="fixed")),
        patch.object(
            subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0),
            side_effect=download,
        ),
        patch.object(
            subprocess,
            "check_output",
            side_effect=[SHA, json.dumps(listing), json.dumps(receipt)],
        ),
        contextlib.redirect_stdout(io.StringIO()),
        contextlib.redirect_stderr(io.StringIO()) as stderr,
    ):
        return RUNNER["main"](), stderr.getvalue()


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def release_evidence(root):
    core = RUNNER["CORE"]
    packages = RUNNER["WRITERS"]
    report = {"packages": []}
    for number, package in enumerate(packages, 1):
        name = package.replace("-", "_")
        version = f"0.1.{number}"
        wheel = {
            "download_url": f"https://files.pythonhosted.org/{name}-{version}-py3-none-any.whl",
            "sha256": str(number) * 64,
        }
        report["packages"].append({"name": name, "version": version, "pypi": {"wheel": wheel}})
    targets = RUNNER["release_targets"](report)
    for package in packages:
        name, (version, _, digest) = package.replace("-", "_"), targets[package]
        expected = {item: targets[item] for item in (core, package)}
        installed = {
            "install": [
                {
                    "metadata": {"name": item, "version": item_version},
                    "download_info": {
                        "url": url,
                        "archive_info": {"hashes": {"sha256": item_hash}},
                    },
                }
                for item, (item_version, url, item_hash) in expected.items()
            ]
        }
        for repeat in (1, 2):
            folder = root / f"registry-{package}-{repeat}"
            write_json(folder / f"{package}-pypi-install.json", installed)
            if package != f"{core}-dbt":
                write_json(folder / f"{package}-plain-agent.json", installed)
            write_json(
                folder / f"{package}-writer-versions.json",
                {item: identity[0] for item, identity in expected.items()},
            )
            write_json(
                folder / f"{name}-pypi-{version}-smoke.json",
                {
                    "ok": True,
                    "registry_release": {
                        "index": "pypi",
                        "install_method": "unpinned",
                        "package": name,
                        "version": version,
                        "wheel_sha256": digest,
                        "core_version": targets[core][0],
                        "core_wheel_sha256": targets[core][2],
                        "approved_batch_smoke": True,
                        "relation_binding_and_revert_smoke": True,
                    },
                    "steps": [
                        {"name": "version", "stdout_tail": f"dataforge {version}", "returncode": 0},
                    ],
                },
            )
            if package == core:
                write_json(
                    folder / "attestation" / "attestation.json",
                    {"predicate": {"tool": {"version": version}}},
                )
    return report, targets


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

    def test_release_command_requires_the_receivers_from_its_own_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report, _ = release_evidence(root / "artifacts")
            report_path = root / "release.json"
            write_json(report_path, report)

            def download(command, **kwargs):
                if command[1:3] == ["run", "download"]:
                    self.assertEqual(command[3], "42")
                    self.assertEqual(command.count("--name"), 6)
                    destination = Path(command[command.index("--dir") + 1])
                    shutil.copytree(root / "artifacts", destination, dirs_exist_ok=True)
                return subprocess.CompletedProcess(command, 0)

            args = ("--release-report", str(report_path))
            self.assertEqual(
                owner_command(complete_receipt(), args=args, download=download), (0, "")
            )
            (root / "artifacts/registry-dataforge-07-1/attestation/attestation.json").unlink()
            code, diagnostics = owner_command(complete_receipt(), args=args, download=download)
            self.assertEqual(code, 1)
            self.assertIn(
                "dataforge-07 repeat 1: invalid or unavailable release evidence", diagnostics
            )
            self.assertEqual(owner_command(complete_receipt()), (0, ""))

    def test_release_verdict_rejects_mixed_writers_and_mislabeled_output(self):
        with tempfile.TemporaryDirectory() as directory:
            artifacts = Path(directory)
            _, targets = release_evidence(artifacts)
            mcp = artifacts / "registry-dataforge-07-mcp-1/dataforge-07-mcp-pypi-install.json"
            report = json.loads(mcp.read_text(encoding="utf-8"))
            report["install"][1]["metadata"]["version"] = "0.1.0"
            write_json(mcp, report)
            dbt = artifacts / "registry-dataforge-07-dbt-2/dataforge-07-dbt-pypi-install.json"
            report = json.loads(dbt.read_text(encoding="utf-8"))
            report["install"][0]["download_info"]["archive_info"]["hashes"]["sha256"] = "f" * 64
            write_json(dbt, report)
            core = artifacts / "registry-dataforge-07-2"
            write_json(core / "dataforge-07-writer-versions.json", {"dataforge-07": "0.1.0"})
            write_json(
                core / "attestation/attestation.json", {"predicate": {"tool": {"version": "0.1.0"}}}
            )
            errors = RUNNER["release_errors"](artifacts, targets)
            self.assertEqual(len(errors), 4, errors)
            for expected in (
                "dataforge-07-mcp repeat 1:",
                "dataforge-07-dbt repeat 2:",
                "runtime versions",
                "attestation reports 0.1.0",
            ):
                self.assertTrue(any(expected in error for error in errors), errors)


if __name__ == "__main__":
    unittest.main()
