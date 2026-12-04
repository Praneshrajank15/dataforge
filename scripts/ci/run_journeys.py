"""Dispatch the hosted user journey checks and report the result."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import uuid
from urllib.parse import quote

WORKFLOW = "approved-batch.yml"


def required_jobs() -> dict[str, tuple[str, ...]]:
    """Name the receiver steps the owner relies on independently of Actions."""
    jobs = {
        "Installed OpenEnv / real HTTP": ("Check state and cleanup across two episodes",),
        "Model demo contract and simulated remote provider": (
            "Check the journey verdict against incomplete evidence",
            "Check demo parser and remote transport with scripted responses",
            "Check browser readback of both Gradio accessibility roles",
        ),
        "Registry 0.1.0 receiver controls": (
            "Resolve registry 0.1.0 with its declared dependencies",
            "Replay registry receiver behavior with the compatible MCP SDK",
            "Retain registry installation evidence",
        ),
    }
    for os in ("ubuntu-latest", "windows-latest"):
        for version in ("3.11", "3.12"):
            steps = (
                "Build and stage candidate wheels and dependencies",
                "Resolve candidate packages by name and check receivers",
                "Run the installed deterministic CLI",
                "Run the installed deterministic MCP tool",
                "Check CSV state after terminating the writer",
                "Retain candidate installation evidence",
            )
            if os == "ubuntu-latest":
                steps += ("Check CSV access after apply and undo",)
            jobs[f"Candidate wheels / {os} / Python {version}"] = steps
    for repeat in (1, 2):
        jobs[f"Monitor to disposable alert recipient / repeat {repeat}"] = (
            "Check the operator-visible outcome of an unavailable site",
        )
        jobs[f"Browser / repeat {repeat} / Browser approval handoff / repeat {repeat}"] = (
            "Install the published CLI and check the API contract",
            "Build and test the browser download with the published CLI",
        )
        for suffix in ("", "-mcp", "-dbt", "-evals", "-agent-patterns"):
            steps = ("Resolve and exercise the installed package outside the checkout",)
            if suffix in ("", "-mcp"):
                steps += ("Exercise the plain installed agent",)
            if not suffix:
                steps += (
                    "Check CSV access after apply and undo",
                    "Check CSV state after terminating the writer",
                    "Verify the delivered attestation with an independent Python process",
                    "Read the private measurement report",
                    "Check warehouse dry-run and write refusal without credentials",
                    "Verify the delivered attestation with the TypeScript implementation",
                )
            jobs[f"dataforge-07{suffix} / unpinned / repeat {repeat}"] = steps
    return jobs


def proof_errors(summary: dict, expected_sha: str) -> list[str]:
    errors = []
    if summary.get("headSha") != expected_sha:
        errors.append(f"Expected revision {expected_sha}, received {summary.get('headSha')}")
    if summary.get("conclusion") != "success":
        errors.append(f"Workflow conclusion was {summary.get('conclusion')}")

    def require_success(records: list, name: str, label: str) -> dict | None:
        matches = [item for item in records if item.get("name") == name]
        if len(matches) != 1:
            errors.append(f"{label} expected once, found {len(matches)}")
            return None
        record = matches[0]
        if (record.get("status"), record.get("conclusion")) != ("completed", "success"):
            errors.append(f"{label} was {record.get('status')} / {record.get('conclusion')}")
        return record

    for name, steps in required_jobs().items():
        job = require_success(summary.get("jobs", []), name, name)
        if job is None:
            continue
        for step in steps:
            require_success(job.get("steps", []), step, f"{name} / {step}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default="praneshrajan15/dataforge")
    parser.add_argument("--ref", default="main", help="Published branch or tag with the workflow")
    args = parser.parse_args()
    target = ["--repo", args.repo]
    expected_sha = subprocess.check_output(
        ["gh", "api", f"repos/{args.repo}/commits/{quote(args.ref, safe='')}", "--jq", ".sha"],
        text=True,
        timeout=30,
    ).strip()
    title = f"DataForge journeys {uuid.uuid4().hex}"
    subprocess.run(
        [
            "gh",
            "workflow",
            "run",
            WORKFLOW,
            *target,
            "--ref",
            args.ref,
            "-f",
            "journey_proof=true",
            "-f",
            f"proof_id={title}",
        ],
        check=True,
        timeout=45,
    )
    for _ in range(24):
        data = subprocess.check_output(
            [
                "gh",
                "run",
                "list",
                *target,
                "--workflow",
                WORKFLOW,
                "--event",
                "workflow_dispatch",
                "--limit",
                "30",
                "--json",
                "displayTitle,databaseId,url",
            ],
            timeout=30,
        )
        run = next((run for run in json.loads(data) if run["displayTitle"] == title), None)
        if run is not None:
            break
        time.sleep(5)
    else:
        raise SystemExit(f"Dispatch submitted. No run found with title {title!r}.")
    print(run["url"], flush=True)
    run_id = str(run["databaseId"])
    watched = subprocess.run(
        [
            "gh",
            "run",
            "watch",
            run_id,
            *target,
            "--compact",
            "--exit-status",
            "--interval",
            "10",
        ],
        check=False,
        timeout=1800,
    )
    summary = json.loads(
        subprocess.check_output(
            ["gh", "run", "view", run_id, *target, "--json", "conclusion,headSha,jobs,url"],
            timeout=45,
        )
    )
    print(f"Revision {summary['headSha']}  {summary['url']}")
    for job in summary["jobs"]:
        print(f"{job['conclusion'] or job['status']:12s} {job['name']}")
        for step in job["steps"]:
            if not step["name"].startswith(("Set up", "Post ", "Complete job", "Run actions/")):
                print(f"  {step['conclusion'] or step['status']:12s} {step['name']}")
    errors = proof_errors(summary, expected_sha)
    for error in errors:
        print(f"FAIL  {error}", file=sys.stderr)
    return int(watched.returncode != 0 or bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
