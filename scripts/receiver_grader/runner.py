"""Independent orchestration, evidence pins, bounded invocations and receipt readback."""

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from importlib import import_module
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen


REPO = Path(__file__).resolve().parents[2]
FOUNDATION = REPO / "knowledge base" / "foundation"
CONTRACT = "implementation-session-01-contract.md"
CONTRACT_HASH = "869f608f5fcff95f06fcda343d05f970b9fe86a361f90e2c35249eb07f5783e4"
PINS = {
    "A": ("founder-2026-11-27-airport-observation-index.jsonl", "15caab2cc9339e5db24ba7d7d728c78116c6f18324d15fa0b08ae5cd38c1af15"),
    "K": ("ai-harness-research/downstream/replacement.json", "126a005d10f1945f88d65af36132aaf8799b3883c2c07e1a85b6d263fcb5eae9"),
    "F": ("ai-harness-research/airports/result.json", "d7becc0eb17d354ba54f1b6d9effb4afbcbec080f26ef991f8d7b1e6df20213a"),
    "S": ("founder-2026-11-27-store-receipt-index.jsonl", "c29f37014ac77e2b57457469f0db6e925f0e0f3d9259c6873c3a3f224fe9e2a4"),
    "I": ("founder-2026-11-27-issuer-receipt-index.jsonl", "bb1bf2b61526cae3e62cf6c60f130e632e7f5d3cfec800f1d2bdb7a364deca8a"),
}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def file_hash(path):
    with Path(path).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def store_once(directory, label, value):
    """Publish complete bytes with no overwrite. The name authenticates later reads."""
    data = json_bytes(value)
    digest = hashlib.sha256(data).hexdigest()
    destination = directory / f"{label}-{digest}.json"
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as pending:
        staging = Path(pending.name)
        try:
            pending.write(data)
            pending.flush()
            os.fsync(pending.fileno())
        except BaseException:
            pending.close()
            staging.unlink(missing_ok=True)
            raise
    try:
        os.link(staging, destination)
    finally:
        staging.unlink(missing_ok=True)
    return destination


def retrieve(path):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != path.stem.rsplit("-", 1)[1]:
        raise ValueError(f"Receipt digest mismatch: {path}")
    return json.loads(data)


class Context:
    def __init__(self, temp, cache):
        self.repo = REPO
        self.foundation = FOUNDATION
        self.temp = temp
        self.cache = cache
        self.inputs = []
        self.commands = []
        self.checks = []

    def check(self, name, observed, expected):
        passed = observed == expected
        self.checks.append(dict(name=name, observed=observed, expected=expected, passed=passed))
        return passed

    def verify(self, path, expected):
        actual = file_hash(path)
        self.inputs.append(dict(path=str(path), sha256=actual, expected_sha256=expected))
        if actual != expected:
            raise ValueError(f"Input identity differs from frozen SHA-256: {path}")

    def asset(self, url, sha256, filename, local=None):
        if Path(filename).name != filename:
            raise ValueError(f"Expected an asset filename: {filename}")
        dest = self.cache / sha256 / filename
        if local and Path(local).is_file() and file_hash(local) == sha256:
            path = Path(local)
        else:
            path = dest
            if not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                req = Request(url, headers={"User-Agent": "DataForge-receiver-grader/1"})
                try:
                    with urlopen(req, timeout=20) as response:
                        data = response.read(12 * 1024 * 1024 + 1)
                except (URLError, OSError) as exc:
                    raise FileNotFoundError(f"Could not acquire pinned asset {url}: {exc}") from exc
                if hashlib.sha256(data).hexdigest() != sha256:
                    raise ValueError(f"Downloaded bytes differ from pinned SHA-256 for {url}")
                with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as out:
                    pending = Path(out.name)
                    out.write(data)
                try:
                    os.replace(pending, dest)
                finally:
                    pending.unlink(missing_ok=True)
        self.verify(path, sha256)
        self.inputs[-1]["url"] = url
        return path

    def run(self, args, *, env=None, cwd=None, timeout=60):
        args = list(map(str, args))
        child_env = os.environ.copy()
        child_env.update(env or {})
        for key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS",
                    "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
            child_env[key] = "1"
        child_env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", PIP_DISABLE_PIP_VERSION_CHECK="1")
        invocation = dict(argv=args, cwd=str(cwd or self.temp), timeout_seconds=timeout)
        self.commands.append(invocation)
        start = time.monotonic()
        try:
            with subprocess.Popen(args, env=child_env, cwd=cwd or self.temp,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
                                  errors="replace", start_new_session=os.name != "nt") as child:
                try:
                    stdout, stderr = child.communicate(timeout=timeout)
                except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
                    if os.name == "nt":
                        # A wheel's Windows console launcher may have a Python child.
                        subprocess.run(["taskkill", "/T", "/F", "/PID", str(child.pid)],
                                       capture_output=True, check=False)
                    else:
                        import signal
                        try:
                            os.killpg(child.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    if child.poll() is None:
                        child.kill()
                    child.communicate()
                    if isinstance(exc, KeyboardInterrupt):
                        raise
                    invocation["timed_out"] = True
                    raise TimeoutError(f"Invocation exceeded {timeout}s: {args[0]}") from exc
            proc = subprocess.CompletedProcess(args, child.returncode, stdout, stderr)
        finally:
            invocation["elapsed_seconds"] = round(time.monotonic() - start, 4)
        invocation.update(exit_code=proc.returncode, stdout_sha256=hashlib.sha256(proc.stdout.encode()).hexdigest())
        if proc.returncode:
            invocation["diagnostic"] = (proc.stderr or proc.stdout)[-1800:]
        return proc


def deadline_probe(ctx):
    query = "import sqlite3; print(sqlite3.connect(':memory:').execute(\"SELECT 'A'\").fetchone()[0])"
    readback = ctx.run([sys.executable, "-I", "-B", "-c", query])
    ctx.check("SQLite readback completed before cutoff", [readback.returncode, readback.stdout.strip()], [0, "A"])
    ctx.run([sys.executable, "-I", "-B", "-c", "import time; time.sleep(2)"], timeout=0.1)
    return {"disposition": "unexpected_completion"}


def qualifies(expected_execution, observed_execution, checks):
    return (expected_execution == observed_execution and bool(checks)
            and all(check["passed"] for check in checks))


# Each row is a grader-only requirement. Raw receiver dispositions and qualification
# of this disclosed regression are deliberately stored in separate fields.
CASES = {
    "table": ("airports", "run_table", "AKF", "verified_reversible_repair"),
    "chart": ("airports", "run_chart", "AK", "justified_no_action"),
    "chart-missing-row": ("airports", "run_chart_missing", "AK", "incomplete_observation"),
    "invoice": ("store", "run_invoice", "S", "wrong_intervention"),
    "office": ("store", "run_office", "S", "verified_reversible_repair"),
    "dispatch": ("store", "run_dispatch", "I", "referral"),
    "order": ("premises", "run_order", "", "verified ordering controls"),
    "order-repeat": ("premises", "run_order", "", "verified ordering controls"),
    "timetable": ("premises", "run_timetable", "", "verified timetable controls"),
    "deadline": (None, None, "", "timeout"),
}


def attempt(case, directory, cache, provenance):
    attempt_id = uuid.uuid4().hex
    start = time.monotonic()
    module, function, pins, expected = CASES[case]
    record = dict(format_version=1, attempt_id=attempt_id, case=case, started_utc=utc_now(),
                  provenance=provenance, active_human_seconds=None)
    temporary = tempfile.TemporaryDirectory(prefix="df-receiver-")
    try:
        ctx = Context(Path(temporary.name), cache)
        try:
            ctx.verify(FOUNDATION / CONTRACT, CONTRACT_HASH)
            for pin in pins:
                name, expected_hash = PINS[pin]
                ctx.verify(FOUNDATION / name, expected_hash)
            probe = getattr(import_module("receiver_grader." + module), function) if module else deadline_probe
            result = probe(ctx)
            outcome = result["disposition"]
            if not ctx.checks:
                raise ValueError("Probe produced no observable assertions")
            if expected is not None:
                ctx.check("registered disposition", outcome, expected)
            record.update(execution="completed", observation=result)
        except TimeoutError as exc:
            record.update(execution="timeout", observation={"disposition": "timeout"}, error=str(exc))
        except KeyboardInterrupt:
            record.update(execution="cancelled", observation={"disposition": "incomplete_observation"},
                          error="Interrupted by operator")
        except Exception as exc:
            record.update(execution="incomplete", observation={"disposition": "incomplete_observation"},
                          error=f"{type(exc).__name__}: {exc}")
        failed = [c["name"] for c in ctx.checks if not c["passed"]]
        execution_expected = "timeout" if case == "deadline" else "completed"
        qualified = qualifies(execution_expected, record["execution"], ctx.checks)
        scope = record["observation"].get("unchecked_scope", [])
        if isinstance(scope, str):
            scope = [scope]
        scope = [*scope, *record["observation"].get("problems", [])]
        if not qualified or record["execution"] == "timeout":
            scope = [*scope, record.get("error") or "See the failed checks."]
        record.update(qualified=qualified, expected_execution=execution_expected,
                      expected_disposition=expected, checks=ctx.checks, inputs=ctx.inputs,
                      invocations=ctx.commands, failed_checks=failed,
                      unchecked_scope=scope,
                      elapsed_seconds=round(time.monotonic() - start, 4), finished_utc=utc_now())
    finally:
        try:
            temporary.cleanup()
        except OSError as exc:
            record.update(cleanup_error=str(exc), qualified=False)
    label = case + "-" + attempt_id
    try:
        return store_once(directory, label, record)
    except (TypeError, ValueError) as exc:
        # Preserve a failed attempt even if an adapter returned invalid JSON (e.g. NaN).
        error = f"Invalid receipt payload: {exc}"
        record.update(execution="incomplete", qualified=False, error=error, failed_checks=[error],
                      unchecked_scope=[case], checks=[], observation={"disposition": "incomplete_observation"})
        return store_once(directory, label, record)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=CASES, action="append", help="Diagnostic subset (never qualifies Session 2)")
    args = parser.parse_args(argv)
    cases = list(dict.fromkeys(args.case or CASES))
    state = REPO / ".dataforge" / "receiver-grader"
    directory = state / "runs" / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:12])
    directory.mkdir(parents=True, exist_ok=False)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True, check=True)
    checkout_paths = ["dataforge/cli/__init__.py", "dataforge/cli/release.py", "dataforge/cli/review_release.py",
                      "dataforge/release/_issuer_records.py", "dataforge/release/country_codes_review.py",
                      "dataforge/release/gate.py", "packages/dataforge-dbt/dataforge_dbt/dispatch.py",
                      "dataforge/stores/repair.py", "dataforge/stores/revert.py"]
    status = subprocess.run(["git", "status", "--porcelain", "--", *checkout_paths], cwd=REPO,
                            capture_output=True, text=True, check=True)
    source_files = [REPO / "scripts" / "grade_receivers.py", *sorted(Path(__file__).parent.glob("*.py")),
                    *sorted(Path(__file__).parent.glob("*.js")), *sorted(Path(__file__).parent.glob("*.cjs"))]
    provenance = dict(contract_version="1.0.0", expected_contract_sha256=CONTRACT_HASH,
                      checkout_head=head.stdout.strip(), python=sys.version, executable=sys.executable,
                      platform=platform.platform(), relevant_worktree=status.stdout.splitlines(),
                      checkout_sources_sha256={p: file_hash(REPO / p) for p in checkout_paths if (REPO / p).is_file()},
                      grader_sha256={p.name: file_hash(p) for p in source_files})
    print(f"Evidence directory: {directory}", flush=True)
    receipts = {}
    for case in cases:
        path = attempt(case, directory, state / "assets", provenance)
        record = retrieve(path)
        receipts[case] = dict(file=path.name, attempt_id=record["attempt_id"], qualified=record["qualified"],
                              execution=record["execution"], disposition=record["observation"]["disposition"],
                              failed_checks=record["failed_checks"], error=record.get("error"))
        print(f"{case}: {'PASS' if record['qualified'] else 'FAIL'} | {record['observation']['disposition']} | "
              f"{record.get('error') or ', '.join(record['failed_checks']) or path.name}", flush=True)
        if record["execution"] == "cancelled":
            break
    pair = []
    if {"order", "order-repeat"} <= receipts.keys():
        for case in ("order", "order-repeat"):
            entry = receipts[case]
            r = retrieve(directory / entry["file"])
            pair.append(dict(attempt_id=r["attempt_id"], file=entry["file"], started_utc=r["started_utc"],
                             qualified=r["qualified"]))
    pair_ok = len(pair) == 2 and pair[0]["attempt_id"] != pair[1]["attempt_id"] and all(r["qualified"] for r in pair)
    passed = all(r["qualified"] for r in receipts.values())
    accounting = None
    if "order" in receipts and "deadline" in receipts:
        samples = [retrieve(directory / receipts[name]["file"]) for name in ("order", "deadline")]
        completed = [qualifies("completed", r["execution"], r["checks"]) for r in samples]
        accounting = dict(ordinary_attempt_ids=[r["attempt_id"] for r in samples],
                          qualified_as_ordinary_attempts=completed,
                          eligible_for_speed=all(completed), established=completed == [True, False])
        passed = passed and accounting["established"]
    ready = args.case is None and passed and pair_ok
    summary = dict(ready_for_session_3=ready, all_required_attempts=set(receipts) == set(CASES),
                   receipts=receipts, rapid_receipts_retrieved=pair, timeout_accounting=accounting,
                   provenance=provenance)
    summary_path = store_once(directory, "summary", summary)
    print(f"Session 3 ready: {ready}. Summary: {summary_path}", flush=True)
    return 0 if (ready or (args.case and passed)) else 1
