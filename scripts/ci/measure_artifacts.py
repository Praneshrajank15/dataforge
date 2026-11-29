"""Measure pinned engineering artifacts without executing the target during inspection."""

import ast
import collections
import csv
import hashlib
import io
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path, PurePosixPath

import tree_sitter_bash
import tree_sitter_css
import tree_sitter_html
import tree_sitter_java
import tree_sitter_javascript
import tree_sitter_typescript
import yaml
from tree_sitter import Language, Parser

PARSERS = {
    ".ts": tree_sitter_typescript.language_typescript,
    ".mts": tree_sitter_typescript.language_typescript,
    ".tsx": tree_sitter_typescript.language_tsx,
    ".js": tree_sitter_javascript.language,
    ".mjs": tree_sitter_javascript.language,
    ".cjs": tree_sitter_javascript.language,
    ".java": tree_sitter_java.language,
    ".html": tree_sitter_html.language,
    ".css": tree_sitter_css.language,
    ".sh": tree_sitter_bash.language,
}
PARSERS = {k: Parser(Language(v())) for k, v in PARSERS.items()}
ALLOWED = {
    "dataforge",
    "dataforge-mcp",
    "packages",
    "scripts",
    "tests",
    "eval",
    "data",
    "fixtures",
    "requirements",
    "archive",
    "playground",
    "playground-model",
    "benchmark_results",
    ".github",
    "docs",
    "specs",
    "constitutions",
}
CODE = {".py", ".ps1", ".sql", ".jinja", ".j2", ".ipynb", *PARSERS}
DATA = {".toml", ".yaml", ".yml", ".json", ".jsonl", ".csv", ".tsv", ".in", ".lock", ".typed"}
ROOT = {
    "README.md",
    "LICENSE",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "pyproject.toml",
    "Makefile",
    "Dockerfile.env",
    "MANIFEST.in",
    "uv.lock",
    "openenv.yaml",
    "wrangler.toml",
    "test_map.json",
    "cliff.toml",
    ".dockerignore",
    ".gitignore",
    ".pre-commit-config.yaml",
}


def eligible(name):
    p = PurePosixPath(name)
    if p.name.startswith(".env") or any(
        v in name.lower()
        for v in (
            "knowledge base",
            "research",
            "dossier",
            "preregistr",
            "/protocol",
            "private_key",
            "credentials",
            "secret_key",
        )
    ):
        return False
    if len(p.parts) == 1:
        return name in ROOT
    if p.parts[0] not in ALLOWED:
        return False
    if p.suffix.lower() == ".ipynb":
        return False
    if p.suffix.lower() in CODE | DATA:
        return True
    if p.name in {"README.md", "LICENSE", "Dockerfile", "Makefile", "requirements.txt"}:
        return p.parts[0] in {
            "packages",
            "dataforge-mcp",
            "playground",
            "playground-model",
            "docs",
            "requirements",
        }
    return name.startswith("docs/docs/") and p.suffix.lower() == ".md"


def parse_blob(path, blob):
    row = {"sha256": hashlib.sha256(blob).hexdigest(), "bytes": len(blob)}
    try:
        text = blob.decode("utf-8-sig")
    except UnicodeError:
        return dict(row, method="binary-bytes")
    row["lines"] = len(text.splitlines())
    ext = path.suffix.lower()
    row["method"] = "whole-text"
    try:
        if ext == ".py":
            row["method"] = "python-ast"
            root = ast.parse(text)
            nodes = list(ast.walk(root))
            count = collections.Counter(type(n).__name__ for n in nodes)
            row["semantics"] = {
                k: count[k]
                for k in (
                    "FunctionDef",
                    "AsyncFunctionDef",
                    "ClassDef",
                    "Call",
                    "Return",
                    "Raise",
                    "Assert",
                    "If",
                    "With",
                    "Try",
                    "Yield",
                    "Await",
                    "Import",
                    "ImportFrom",
                )
                if count[k]
            }
            row["test_defs"] = sum(
                isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                and n.name.startswith("test_")
                for n in nodes
            )
            callsites = collections.defaultdict(list)
            for n in nodes:
                if not isinstance(n, ast.Call):
                    continue
                f = n.func
                method = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
                if method in {
                    "execute",
                    "executemany",
                    "commit",
                    "rollback",
                    "write_text",
                    "write_bytes",
                    "replace",
                    "unlink",
                    "run",
                    "urlopen",
                    "predict",
                    "fit",
                    "assert_frame_equal",
                    "assert_array_equal",
                }:
                    callsites[method].append(n.lineno)
            if callsites:
                row["call_sites"] = dict(callsites)
        elif ext in PARSERS:
            row["method"] = "syntax-tree"
            root = PARSERS[ext].parse(blob).root_node
            row["parser_error"] = root.has_error
            todo = [root]
            types = collections.Counter()
            while todo:
                n = todo.pop()
                types[n.type] += 1
                todo.extend(n.named_children)
            row["syntax_counts"] = {
                k: v
                for k, v in types.items()
                if k
                in {
                    "function_declaration",
                    "method_definition",
                    "function_definition",
                    "return_statement",
                    "if_statement",
                    "try_statement",
                    "call_expression",
                    "throw_statement",
                    "class_declaration",
                    "jsx_element",
                    "declaration",
                    "element",
                    "command",
                    "method_declaration",
                }
            }
        elif ext in {".json", ".toml", ".yaml", ".yml"}:
            row["method"] = ext[1:] + "-parse"
            if ext == ".json":
                obj = json.loads(text)
            elif ext == ".toml":
                obj = tomllib.loads(text)
            else:
                docs = list(yaml.safe_load_all(text))
                obj = docs[0] if len(docs) == 1 else docs
            row["root_type"] = type(obj).__name__
            row["entries"] = len(obj) if isinstance(obj, (dict, list)) else None
        elif ext == ".jsonl":
            row["method"] = "jsonl-parse"
            row["records"] = sum(
                1 for line in text.splitlines() if line.strip() and (json.loads(line) is not ...)
            )
        elif ext in {".csv", ".tsv"}:
            row["method"] = "delimited-records"
            rows = csv.reader(io.StringIO(text), delimiter="\t" if ext == ".tsv" else ",")
            row["widths"] = dict(collections.Counter(len(rec) for rec in rows))
        elif ext == ".md":
            row["method"] = "manual-structure"
            row["headings"] = sum(line.startswith("#") for line in text.splitlines())
    except (ValueError, TypeError, yaml.YAMLError, SyntaxError, csv.Error, RecursionError) as exc:
        row["parse_exception"] = type(exc).__name__
    return row


def git(*args, data=None):
    return subprocess.run(
        ["git", "-C", "objects", *args], input=data, stdout=subprocess.PIPE, check=True
    ).stdout


if len(sys.argv) != 2 or not re.fullmatch(r"[0-9a-f]{40}", sys.argv[1]):
    raise SystemExit("Specify a full published commit SHA")
sha = sys.argv[1]
out = Path("metrics")
out.mkdir(exist_ok=True)
Path("project").mkdir(exist_ok=True)
subprocess.run(["git", "init", "-q", "objects"], check=True)
git(
    "remote",
    "add",
    "origin",
    subprocess.check_output(["git", "remote", "get-url", "origin"], text=True).strip(),
)
git("config", "remote.origin.promisor", "true")
git("config", "remote.origin.partialclonefilter", "blob:none")
git("fetch", "--depth=1", "--filter=blob:none", "--no-tags", "origin", sha)
assert git("rev-parse", "FETCH_HEAD").decode().strip() == sha
entries = []
blobs = set()
for line in git("ls-tree", "-rz", "-t", sha).split(b"\0"):
    if not line:
        continue
    head, name = line.split(b"\t", 1)
    mode, kind, oid = head.decode().split()
    name = name.decode("utf8")
    read = kind == "blob" and mode in ("100644", "100755") and eligible(name)
    entries.append((name, kind, oid, mode, read))
    if read:
        blobs.add(oid)
ids = ("\n".join(sorted(blobs)) + "\n").encode()
git(
    "fetch",
    "--no-tags",
    "--no-write-fetch-head",
    "--filter=blob:none",
    "--stdin",
    "origin",
    data=ids,
)
batch = subprocess.Popen(
    ["git", "-C", "objects", "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
)
counts = collections.Counter()
with (out / "paths.jsonl").open("w") as stream:
    for name, kind, oid, mode, read in entries:
        row = {"path_id": hashlib.sha256(name.encode()).hexdigest(), "oid": oid, "kind": kind}
        if read:
            batch.stdin.write((oid + "\n").encode())
            batch.stdin.flush()
            hdr = batch.stdout.readline().decode().split()
            assert hdr[0] == oid and hdr[1] == "blob"
            blob = batch.stdout.read(int(hdr[2]))
            assert batch.stdout.read(1) == b"\n"
            rel = PurePosixPath(name)
            assert not rel.is_absolute() and ".." not in rel.parts
            dst = Path("project", *rel.parts)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(blob)
            if mode == "100755":
                dst.chmod(0o755)
            row.update(parse_blob(rel, blob))
        else:
            row["method"] = "tree-metadata" if kind == "tree" else "metadata-only"
        counts[row["method"]] += 1
        stream.write(json.dumps(row, separators=(",", ":")) + "\n")
batch.stdin.close()
assert batch.wait() == 0
(out / "summary.json").write_text(
    json.dumps(
        {
            "commit": sha,
            "counts": counts,
            "files": sum(e[1] == "blob" for e in entries),
            "folders": sum(e[1] == "tree" for e in entries),
        },
        indent=2,
    )
)
print((out / "summary.json").read_text())
