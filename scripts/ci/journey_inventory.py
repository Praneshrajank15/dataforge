"""Account for a checked-out Git revision using tree metadata and public package manifests."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import tempfile
import tomllib
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath

AREAS = {
    ".agents",
    ".cursor",
    ".dataforge",
    ".github",
    ".github_templates",
    "archive",
    "benchmark_results",
    "constitutions",
    "data",
    "dataforge",
    "dataforge-mcp",
    "docs",
    "documentation",
    "eval",
    "fixtures",
    "logs",
    "packages",
    "playground",
    "playground-model",
    "requirements",
    "scripts",
    "specs",
    "tests",
}
# Only these known public distribution manifests are opened for metadata.
PACKAGES = {
    "pyproject.toml": ("dataforge", "CLI and Python callers"),
    "dataforge-mcp/pyproject.toml": ("dataforge_mcp", "MCP stdio clients"),
    "packages/dataforge-dbt/pyproject.toml": ("dataforge_dbt", "dbt operators"),
    "packages/dataforge-evals/pyproject.toml": ("dataforge_evals", "evaluation report readers"),
    "packages/dataforge-agent-patterns/pyproject.toml": (
        "dataforge_agent_patterns",
        "Python callers",
    ),
}
APPLICATIONS = {
    "playground/web/src/main.tsx": ("web application bundle", "browser user"),
    "playground/api/app.py": ("ASGI playground application", "web application or HTTP client"),
    "playground/api/Dockerfile": ("playground container image", "container host"),
    "playground/web/worker.js": ("legacy Workers application", "Workers runtime"),
    "playground-model/app.py": ("Gradio application", "model demo user"),
    "openenv.yaml": ("OpenEnv environment declaration", "environment client"),
}
LANGUAGES = {
    ".py": "Python",
    ".pyi": "Python stub",
    ".ts": "TypeScript",
    ".mts": "TypeScript module or declaration",
    ".tsx": "TypeScript",
    ".js": "JavaScript",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".java": "Java",
    ".ps1": "PowerShell",
    ".sh": "shell",
    ".bash": "shell",
    ".sql": "SQL",
    ".css": "CSS",
    ".html": "HTML",
    ".j2": "template",
    ".jinja": "template",
}


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args])


def identifier(name):
    return hashlib.sha256(name.encode("utf-8", errors="surrogateescape")).hexdigest()


def classify(name, mode):
    p = PurePosixPath(name)
    root = p.parts[0]
    area = "root" if len(p.parts) == 1 else root if root in AREAS else "other"
    ext = p.suffix.lower()
    if mode == "160000":
        role = "gitlink"
    elif mode == "120000":
        role = "symlink"
    elif root in {"documentation", "archive"}:
        role = "historical material"
    elif (
        root == "docs"
        or ext in {".md", ".rst", ".pdf", ".docx"}
        or p.name in {"LICENSE", "llms.txt"}
    ):
        role = "documentation"
    elif root in {".agents", ".cursor", ".github_templates"}:
        role = "maintainer tooling"
    elif name.startswith(".github/workflows/"):
        role = "CI or deployment workflow"
    elif root == "tests" or {"tests", "test", "e2e"}.intersection(p.parts) or ".test." in p.name:
        role = "test or test support"
    elif "fixtures" in p.parts or root in {"data", "constitutions"}:
        role = "input data or rules"
    elif root in {"benchmark_results", "logs", ".dataforge"} or name.startswith("eval/results/"):
        role = "stored output"
    elif root == "scripts":
        role = "engineering script or support"
    elif root in {"specs", "eval"}:
        role = "specification or evaluation asset"
    elif p.name in {"Makefile", "MANIFEST.in"} or p.name.startswith("Dockerfile"):
        role = "build or distribution"
    elif (
        ext in {".toml", ".json", ".lock", ".yml", ".yaml", ".in"}
        or p.name.endswith("ignore")
        or p.name in {"requirements.txt", ".env.example", "_headers", "slowapi.env"}
        or "requirements" in p.parts
    ):
        role = "configuration or structured input"
    elif ext in LANGUAGES and root in {
        "dataforge",
        "dataforge-mcp",
        "packages",
        "playground",
        "playground-model",
    }:
        role = "runtime source"
    elif ext in {".svg", ".ico", ".png", ".webp", ".woff2", ".csv", ".typed"}:
        role = "static resource"
    else:
        role = "unknown"
    return area, role, LANGUAGES.get(ext, "unclassified")


def package_surfaces(repo, sha, names):
    surfaces = []
    for manifest, (module, consumer) in PACKAGES.items():
        manifest_id = identifier(manifest)
        if manifest not in names:
            surfaces.append(
                {"manifest_id": manifest_id, "consumer": consumer, "observed": "manifest missing"}
            )
            continue
        meta = tomllib.loads(git(repo, "show", f"{sha}:{manifest}").decode("utf-8"))
        root = PurePosixPath(manifest).parent
        where = meta["tool"]["setuptools"]["packages"]["find"].get("where", ["."])
        project = meta["project"]
        entries = [("Python import", module, module)]
        entries.extend(
            ("console script", label, target.partition(":")[0])
            for label, target in project.get("scripts", {}).items()
        )
        for kind, label, target in entries:
            module_path = target.replace(".", "/")
            candidates = [
                str(root / base / file)
                for base in where
                for file in (module_path + ".py", module_path + "/__init__.py")
            ]
            present = [path for path in candidates if path in names]
            surfaces.append(
                {
                    "kind": kind,
                    "name": label,
                    "distribution": project["name"],
                    "consumer": consumer,
                    "manifest_id": manifest_id,
                    "source_ids": [identifier(path) for path in present],
                    "observed": "manifest and module file"
                    if present
                    else "manifest only, module file missing",
                    "runtime_outcome": "unproven by inventory",
                }
            )
    for name, (kind, consumer) in APPLICATIONS.items():
        surfaces.append(
            {
                "kind": kind,
                "consumer": consumer,
                "source_ids": [identifier(name)] if name in names else [],
                "observed": "expected file present" if name in names else "expected file missing",
                "runtime_outcome": "unproven by inventory",
            }
        )
    return surfaces


def reconcile(rows, expected_ids):
    observed = Counter(row["path_id"] for row in rows)
    expected = Counter(expected_ids)
    if observed != expected or any(count != 1 for count in observed.values()):
        raise ValueError(
            f"Inventory mismatch: {sum((expected - observed).values())} missing, "
            f"{sum((observed - expected).values())} extra entries"
        )


def generate(repo, sha, output):
    if git(repo, "rev-parse", "HEAD").decode().strip() != sha:
        raise ValueError("The checkout HEAD differs from the requested revision")
    tree = git(repo, "ls-tree", "--full-tree", "-rz", sha)
    tracked = {}
    for record in tree.rstrip(b"\0").split(b"\0") if tree else ():
        header, raw_path = record.split(b"\t", 1)
        tracked[raw_path.decode("utf-8", "surrogateescape")] = header.split()[0].decode()
    surfaces = package_surfaces(repo, sha, tracked)
    consumers = defaultdict(set)
    for surface in surfaces:
        for file_id in surface.get("source_ids", []):
            consumers[file_id].add(surface["consumer"])
    rows = []
    for name, mode in tracked.items():
        file_id = identifier(name)
        area, role, language = classify(name, mode)
        rows.append(
            {
                "path_id": file_id,
                "area": area,
                "role": role,
                "git_mode": mode,
                "instrumentation_language": language,
                "runtime_evidence": "unmeasured",
                "declared_consumers": sorted(consumers.get(file_id, ())),
            }
        )
    output.mkdir(parents=True, exist_ok=True)
    ledger = output / "tracked-files.jsonl"
    with ledger.open("w", encoding="utf-8") as file:
        for row in rows:
            file.write(json.dumps(row, sort_keys=True) + "\n")
    # Independently compare the reopened artifact with the clean Git index.
    index = git(repo, "ls-files", "--cached", "-z").split(b"\0")
    expected_ids = [hashlib.sha256(path).hexdigest() for path in index if path]
    with ledger.open(encoding="utf-8") as file:
        delivered = [json.loads(line) for line in file]
    reconcile(delivered, expected_ids)
    if not delivered:
        raise ValueError("Cannot exercise the omission control on an empty repository")
    try:
        reconcile(delivered[1:], expected_ids)
    except ValueError:
        control = "rejected a copy with one tracked entry removed"
    else:
        raise ValueError("Omission control passed an incomplete inventory")
    summary = {
        "schema_version": 1,
        "revision": sha,
        "tracked_files": len(delivered),
        "by_area": Counter(row["area"] for row in delivered),
        "by_role": Counter(row["role"] for row in delivered),
        "by_instrumentation_language": Counter(
            row["instrumentation_language"] for row in delivered
        ),
        "unknown_role_files": sum(row["role"] == "unknown" for row in delivered),
        "runtime_observed_files": 0,
        "negative_control": control,
        "surfaces": surfaces,
        "path_id_encoding": "SHA-256 of exact repository-relative Git path bytes",
        "scope": "Tree and index reconciliation plus public manifest declarations. No line execution, wheel inspection or deployment observation.",
    }
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"Accounted for {len(delivered)} tracked paths at {sha}; {control}.")
    return summary


def self_test():
    with tempfile.TemporaryDirectory() as temp:
        repo = Path(temp) / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        private = "private-document-title"
        (repo / (private + ".md")).write_text("confidential fixture", encoding="utf-8")
        (repo / "uncategorized.zqq").write_bytes(b"sample")
        git(repo, "add", ".")
        git(
            repo,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "fixture",
        )
        sha = git(repo, "rev-parse", "HEAD").decode().strip()
        output = Path(temp) / "report"
        summary = generate(repo, sha, output)
        assert summary["tracked_files"] == 2 and summary["unknown_role_files"] == 1
        for report in output.iterdir():
            contents = report.read_text(encoding="utf-8")
            assert private not in contents and "confidential fixture" not in contents


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--revision")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.self_test:
        self_test()
    elif args.revision and args.output:
        generate(Path.cwd(), args.revision, args.output)
    else:
        parser.error("supply --self-test or both --revision and --output")
