"""Verify installed registry wheels and exercise their receivers in a fresh environment."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urldefrag
from urllib.request import urlopen

CORE = "dataforge-07"
PACKAGES = (CORE, "dataforge-07-mcp", "dataforge-07-dbt")
LIBRARIES = ("dataforge-07-evals", "dataforge-07-agent-patterns")
REGISTRIES = {"pypi": "pypi.org", "testpypi": "test.pypi.org"}
PROJECT_FILES = {
    CORE: "pyproject.toml",
    "dataforge-07-mcp": "dataforge-mcp/pyproject.toml",
    "dataforge-07-dbt": "packages/dataforge-dbt/pyproject.toml",
    "dataforge-07-evals": "packages/dataforge-evals/pyproject.toml",
    "dataforge-07-agent-patterns": "packages/dataforge-agent-patterns/pyproject.toml",
}


def _wheel(index: str, name: str, version: str) -> tuple[str, str]:
    url = f"https://{REGISTRIES[index]}/pypi/{name}/{version}/json"
    with urlopen(url, timeout=25) as response:
        release = json.load(response)
    files = [
        item
        for item in release["urls"]
        if item["packagetype"] == "bdist_wheel" and item["yanked"] is False
    ]
    if release["info"]["version"] != version or len(files) != 1:
        raise ValueError(f"{index} {name} requires one active {version} wheel")
    return files[0]["url"], files[0]["digests"]["sha256"]


def _await_wheel(index: str, name: str, version: str, attempts: int) -> tuple[str, str]:
    for attempt in range(1, attempts):
        try:
            return _wheel(index, name, version)
        except HTTPError as exc:
            if exc.code != 404:
                raise
            print(
                f"Awaiting {index} metadata for {name} {version} ({attempt}/{attempts})", flush=True
            )
            time.sleep(10)
    return _wheel(index, name, version)


def _verify(
    index: str,
    package: str,
    evidence: Path,
    *,
    by_name: bool,
    unpinned: bool = False,
    wait: bool = False,
) -> None:
    python = Path(sys.executable)
    scripts = Path(__file__).resolve().parent
    evidence.mkdir(parents=True, exist_ok=True)
    writer = package in PACKAGES
    names = (CORE, package) if writer and package != CORE else (package,)
    versions: dict[str, str] = {}
    wheels: dict[str, tuple[str, str]] = {}
    if not unpinned:
        root = scripts.parents[1]
        for name in names:
            project = tomllib.loads((root / PROJECT_FILES[name]).read_text(encoding="utf-8"))
            versions[name] = project["project"]["version"]
            wheels[name] = _await_wheel(
                index, name, versions[name], 12 if wait and name == package else 1
            )
    report = evidence / f"{package}-{index}-install.json"
    if unpinned:
        requirements = [package]
    elif by_name:
        requirements = [f"{package}=={versions[package]}"]
    else:
        requirements = [f"{name} @ {url}#sha256={digest}" for name, (url, digest) in wheels.items()]
    install_command = [
        str(python),
        "-m",
        "pip",
        "--isolated",
        "install",
        "--no-cache-dir",
        "--index-url",
        "https://pypi.org/simple/",
        "--report",
        str(report),
        *requirements,
    ]
    started = time.monotonic()
    subprocess.run(install_command, check=True)
    install_seconds = time.monotonic() - started
    subprocess.run([str(python), "-m", "pip", "check"], check=True)
    installed = {}
    for entry in json.loads(report.read_text(encoding="utf-8"))["install"]:
        name = entry["metadata"]["name"].lower().replace("_", "-")
        if name not in names:
            continue
        if name in installed:
            raise ValueError(f"Fresh install reported {name} more than once")
        version = entry["metadata"]["version"]
        if unpinned:
            # Query registry metadata for the actual package and dependency selected by pip.
            versions[name] = version
            wheels[name] = _await_wheel(index, name, version, 1)
        origin = entry["download_info"]
        observed = (urldefrag(origin["url"]).url, origin["archive_info"]["hashes"]["sha256"])
        if version != versions[name] or observed != wheels[name]:
            raise ValueError(f"Installed {name} does not match the requested registry artifact")
        installed[name] = wheels[name][1]
    if set(installed) != set(names):
        raise ValueError("Fresh install did not report every requested wheel")

    with tempfile.TemporaryDirectory() as directory:
        cwd = Path(directory)
        if writer:
            runtime_path = evidence / f"{package}-writer-versions.json"
            hashes = cwd / "installed-wheels.txt"
            hashes.write_text("\n".join(installed.values()) + "\n", encoding="utf-8")
            subprocess.run(
                [
                    str(python),
                    "-I",
                    str(scripts / "installed_approved_batch.py"),
                    "registry",
                    package,
                    str(report),
                    str(hashes),
                    versions[CORE],
                    versions[package],
                    str(runtime_path),
                ],
                cwd=cwd,
                check=True,
            )
        if package == "dataforge-07-dbt":
            subprocess.run(
                [str(python), "-I", str(scripts / "installed_dbt_binding.py")],
                cwd=cwd,
                check=True,
            )
        log = evidence / f"{package.replace('-', '_')}-{index}-{versions[package]}-smoke.json"
        if package == CORE:
            url, digest = wheels[CORE]
            subprocess.run(
                [str(python), "-m", "pip", "install", f"{CORE}[bench] @ {url}#sha256={digest}"],
                cwd=cwd,
                check=True,
            )
            smoke = [str(scripts / "installed_cli_smoke.py")]
        else:
            smoke = [
                str(scripts / "installed_package_smoke.py"),
                "--package",
                package.replace("-", "_"),
            ]
        subprocess.run(
            [str(python), *smoke, "--output", str(log)],
            cwd=cwd,
            env={**os.environ, "PATH": f"{python.parent}{os.pathsep}{os.environ['PATH']}"},
            check=True,
        )
    payload = json.loads(log.read_text(encoding="utf-8"))
    if payload.get("ok") is not True:
        raise ValueError("Smoke script did not record success")
    payload["registry_release"] = {
        "index": index,
        "package": package.replace("-", "_"),
        "version": versions[package],
        "wheel_sha256": installed[package],
        "install_method": "unpinned"
        if unpinned
        else "by_name"
        if by_name
        else "exact_registry_url",
    }
    if writer:
        payload["registry_release"].update(
            core_version=versions[CORE],
            core_wheel_sha256=installed[CORE],
            approved_batch_smoke=True,
        )
    if unpinned:
        payload["install_command"] = install_command
        payload["install_seconds"] = round(install_seconds, 3)
    if package == "dataforge-07-dbt":
        payload["registry_release"]["relation_binding_and_revert_smoke"] = True
    identity_errors = []
    if writer and not unpinned:
        runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
        if runtime != versions:
            identity_errors.append(f"Writer runtime versions {runtime} disagree with {versions}")
        if package == CORE:
            console_versions = [
                step["stdout_tail"].strip()
                for step in payload["steps"]
                if step["name"] == "version"
            ]
            if console_versions != [f"dataforge {versions[CORE]}"]:
                identity_errors.append(f"Unexpected CLI version output: {console_versions}")
    if identity_errors:
        payload.update(ok=False, writer_identity_errors=identity_errors)
    log.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if identity_errors:
        raise ValueError(" / ".join(identity_errors))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("index", choices=REGISTRIES)
    parser.add_argument("package", choices=(*PACKAGES, *LIBRARIES))
    parser.add_argument("--output-dir", required=True, type=Path)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--by-name", action="store_true", help="Resolve an exact version on PyPI."
    )
    selection.add_argument("--unpinned", action="store_true", help="Install by name without a pin.")
    parser.add_argument(
        "--wait-for-index", action="store_true", help="Wait for a new release's metadata."
    )
    args = parser.parse_args()
    if (args.by_name or args.unpinned) and args.index != "pypi":
        parser.error("Name-based resolution requires the production PyPI index.")
    if args.package in LIBRARIES and not args.unpinned:
        parser.error("The ancillary packages support only the unpinned proof.")
    _verify(
        args.index,
        args.package,
        args.output_dir.resolve(),
        by_name=args.by_name,
        unpinned=args.unpinned,
        wait=args.wait_for_index,
    )


if __name__ == "__main__":
    main()
