"""Dispatch the hosted user journey checks and report the result."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import quote, urldefrag

WORKFLOW = "approved-batch.yml"
CORE = "dataforge-07"
WRITERS = (CORE, f"{CORE}-mcp", f"{CORE}-dbt")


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
                "Read the installed CLI and delivered attestation versions",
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


def release_targets(report: dict) -> dict[str, tuple[str, str, str]]:
    """Read one independently recorded PyPI identity per writer."""
    targets = {}
    for item in report["packages"]:
        package = item["name"].lower().replace("_", "-")
        if package not in WRITERS:
            continue
        wheel = item["pypi"]["wheel"]
        version, url, digest = item["version"], wheel["download_url"], wheel["sha256"]
        if (
            package in targets
            or not re.fullmatch(r"[a-zA-Z0-9.!+]+", version)
            or not url.startswith("https://files.pythonhosted.org/")
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise ValueError(f"Invalid PyPI target identity for {package}")
        targets[package] = (version, url, digest)
    if targets.keys() != set(WRITERS):
        raise ValueError("Release report must identify all three PyPI writer wheels")
    return targets


def release_errors(directory: Path, targets: dict[str, tuple[str, str, str]]) -> list[str]:
    """Check that ordinary installs and receiver evidence qualify a named release."""
    errors = []

    def read(path: Path) -> dict:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        return data

    def check_install(path: Path, expected: dict[str, tuple[str, str, str]]) -> list[str]:
        seen = set()
        mismatches = []
        for item in read(path)["install"]:
            name = item["metadata"]["name"].lower().replace("_", "-")
            if name not in expected:
                continue
            if name in seen:
                raise ValueError(f"pip reported {name} more than once")
            seen.add(name)
            origin = item["download_info"]
            observed = (
                item["metadata"]["version"],
                urldefrag(origin["url"]).url,
                origin["archive_info"]["hashes"]["sha256"],
            )
            if observed != expected[name]:
                version, _, digest = expected[name]
                mismatches.append(
                    f"{path.name} selected {name} {observed[0]} ({observed[2]}), "
                    f"expected {version} ({digest}) and its recorded URL"
                )
        if missing := expected.keys() - seen:
            mismatches.append(f"{path.name} missing {', '.join(sorted(missing))}")
        return mismatches

    for package in WRITERS:
        for repeat in (1, 2):
            label = f"{package} repeat {repeat}"
            folder = directory / f"registry-{package}-{repeat}"
            expected = {name: targets[name] for name in (CORE, package)}
            try:
                selection = check_install(folder / f"{package}-pypi-install.json", expected)
                if package != f"{CORE}-dbt":
                    selection.extend(
                        check_install(folder / f"{package}-plain-agent.json", expected)
                    )
                errors.extend(f"{label}: {error}" for error in selection)
                if selection:
                    continue
                runtime_path = folder / f"{package}-writer-versions.json"
                versions = {name: identity[0] for name, identity in expected.items()}
                if not runtime_path.is_file():
                    errors.append(f"{label}: missing installed writer versions")
                elif (runtime := read(runtime_path)) != versions:
                    errors.append(f"{label}: runtime versions {runtime} disagree with {versions}")
                version, _, digest = targets[package]
                name = package.replace("-", "_")
                receipt = read(folder / f"{name}-pypi-{version}-smoke.json")
                release = receipt["registry_release"]
                required = {
                    "index": "pypi",
                    "install_method": "unpinned",
                    "package": name,
                    "version": version,
                    "wheel_sha256": digest,
                    "core_version": targets[CORE][0],
                    "core_wheel_sha256": targets[CORE][2],
                    "approved_batch_smoke": True,
                }
                if package == f"{CORE}-dbt":
                    required["relation_binding_and_revert_smoke"] = True
                steps = receipt["steps"]
                if (
                    receipt.get("ok") is not True
                    or not required.items() <= release.items()
                    or not steps
                    or any(step["returncode"] != 0 for step in steps)
                ):
                    errors.append(f"{label}: receiver smoke disagrees with the requested wheels")
                if package == CORE:
                    console = [
                        step["stdout_tail"].strip()
                        for step in steps
                        if step["name"] == "version" and step["returncode"] == 0
                    ]
                    if console != [f"dataforge {version}"]:
                        errors.append(f"{label}: CLI reported {console!r}, expected {version}")
                    tool = read(folder / "attestation" / "attestation.json")["predicate"]["tool"]
                    if tool["version"] != version:
                        errors.append(
                            f"{label}: attestation reports {tool['version']}, expected {version}"
                        )
            except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
                errors.append(f"{label}: invalid or unavailable release evidence ({exc})")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default="praneshrajan15/dataforge")
    parser.add_argument("--ref", default="main", help="Published branch or tag with the workflow")
    parser.add_argument(
        "--release-report",
        type=Path,
        help="Also qualify the exact PyPI writer wheels in this validated publication report",
    )
    args = parser.parse_args()
    try:
        releases = (
            release_targets(json.loads(args.release_report.read_text(encoding="utf-8")))
            if args.release_report
            else None
        )
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
        parser.error(f"Invalid release publication report: {exc}")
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
    if releases and not errors and watched.returncode == 0:
        with tempfile.TemporaryDirectory() as directory:
            command = ["gh", "run", "download", run_id, *target, "--dir", directory]
            for package in WRITERS:
                for repeat in (1, 2):
                    command.extend(("--name", f"registry-{package}-{repeat}"))
            try:
                subprocess.run(command, check=True, timeout=120)
            except (subprocess.SubprocessError, OSError) as exc:
                errors.append(f"Could not obtain this run's PyPI writer evidence: {exc}")
            else:
                errors.extend(release_errors(Path(directory), releases))
                if not errors:
                    print("All six PyPI writer installs match the requested release and receivers.")
    for error in errors:
        print(f"FAIL  {error}", file=sys.stderr)
    return int(watched.returncode != 0 or bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
