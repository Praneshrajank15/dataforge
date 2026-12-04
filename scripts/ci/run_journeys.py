"""Dispatch the hosted user journey checks and report the result."""

from __future__ import annotations

import argparse
import json
import subprocess
import time
import uuid

WORKFLOW = "approved-batch.yml"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default="praneshrajan15/dataforge")
    parser.add_argument("--ref", default="main", help="Published branch or tag with the workflow")
    args = parser.parse_args()
    target = ["--repo", args.repo]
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
    return int(watched.returncode != 0 or summary["conclusion"] != "success")


if __name__ == "__main__":
    raise SystemExit(main())
