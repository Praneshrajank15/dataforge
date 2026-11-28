"""Independent SQL readbacks for disposable dbt fixtures, plus public CLI controls."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys


CORE = "dataforge_07-0.1.0-py3-none-any.whl"
DBT = "dataforge_07_dbt-0.1.0-py3-none-any.whl"
WHEELS = {
    CORE: ("47/f9/90e52c2a336688cda8555ef3b50d543bf202c7a2b8f9f008d832983290cf",
           "f30dc5d8da690dad41e596b14e7ec5b49567eed6288a6d8bed6ce31b9d19bbcf"),
    DBT: ("c2/7b/9efb59ac9d7162d8e65dbb2ab4cd2a0c417a03061a1d87256b2fa80ed329",
          "26f6ba9a1642ab8f8951321bb8c80ef63f85e239ce38f5d4a9011dc2a4a9955f"),
}
INVOICE_ROWS = [[str(i), str(n)] for i, n in enumerate((100, 102, 98, 101, 99, 1000), 1)]
OFFICE_ROWS = [[str(i), "OFF1", "boston" if i < 10 else "bostonn"] for i in range(1, 11)]
QUEUE = "SELECT id FROM review_queue ORDER BY id"
ROSTER = "SELECT id, amount FROM main.invoices ORDER BY id"
OFFICES = "SELECT id, office, city FROM main.offices ORDER BY CAST(id AS INTEGER)"
VERSIONS = {"duckdb": "1.5.5", "pandas": "2.3.3", "typer": "0.24.2", "pydantic": "2.13.5"}


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_json(path, obj):
    path.write_text(json.dumps(obj, sort_keys=True), encoding="utf-8")


def _invoke(ctx, args, cwd, env):
    proc = ctx.run([str(a) for a in args], cwd=cwd, env=env)
    return {"argv": [str(a) for a in args], "exit": proc.returncode,
            "stdout": proc.stdout.strip(), "stderr": proc.stderr.strip()}


def _independent(ctx, name, probe, *args):
    """Keep a failed subcase visible while other independent receivers still run."""
    try:
        return probe(ctx, *args)
    except (OSError, ValueError, RuntimeError, ImportError) as exc:
        disposition = "timeout" if isinstance(exc, TimeoutError) else "incomplete_observation"
        reason = f"{type(exc).__name__}: {exc}"
        ctx.check(name + " completed", reason, "completed")
        return {"disposition": disposition, "reason": reason}


def _receiver(ctx, work, published, dbt=True):
    """Put the selected artifact first on the import path, and verify its origin."""
    work.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", NO_COLOR="1")
    env["DATAFORGE_DBT_TARGET_PATH"] = ""  # Clear any inherited redirect outside the fixture.
    target = work / "installed"
    wheel_ids = {}
    if published:
        wheels = []
        for filename in ([CORE, DBT] if dbt else [CORE]):
            url_part, sha = WHEELS[filename]
            url = f"https://files.pythonhosted.org/packages/{url_part}/{filename}"
            asset = ctx.asset(url, sha, filename)
            wheels.append(asset)
            wheel_ids[filename] = {"sha256": sha, "url": url}
        env["PYTHONPATH"] = str(target)
        install = _invoke(ctx, [sys.executable, "-m", "pip", "--isolated", "install",
                               "--disable-pip-version-check", "--no-index", "--no-deps",
                               "--no-compile", "--target", target, *wheels], work, env)
        if install["exit"]:
            raise RuntimeError(f"Isolated wheel installation failed: {install['stderr']}")
        roots = [target] * (2 if dbt else 1)
        bindir = target / "bin"
        suffix = ".exe" if os.name == "nt" else ""
        dispatch = [bindir / ("dataforge-dbt" + suffix)]
        core = [bindir / ("dataforge" + suffix)]
    else:
        roots = [ctx.repo, ctx.repo / "packages" / "dataforge-dbt"] if dbt else [ctx.repo]
        env["PYTHONPATH"] = os.pathsep.join(map(str, roots))
        dispatch = [sys.executable, "-B", "-m", "dataforge_dbt.dispatch"]
        core = [sys.executable, "-B", "-m", "dataforge"]
    names = ["dataforge", "dataforge_dbt"] if dbt else ["dataforge"]
    probe = (
        "import importlib,importlib.metadata as md,json,sys;"
        "print(json.dumps({'python':sys.version.split()[0],"
        "'origins':[importlib.import_module(n).__file__ for n in sys.argv[1:]],"
        "'versions':{p:md.version(p) for p in ('duckdb','pandas','typer','pydantic')}}))"
    )
    launch = _invoke(ctx, [sys.executable, "-B", "-c", probe, *names], work, env)
    if launch["exit"]:
        raise RuntimeError(f"Cannot identify receiver environment: {launch['stderr']}")
    identity = json.loads(launch["stdout"])
    if not ctx.check("pinned store runtime", [identity["python"], identity["versions"]],
                     ["3.12.10", VERSIONS]):
        raise RuntimeError(f"Receiver runtime differs from the frozen environment: {identity}")
    for module, origin, root in zip(names, identity["origins"], roots, strict=True):
        if Path(origin).resolve() != (root / module / "__init__.py").resolve():
            raise RuntimeError(f"Unexpected {module} origin {origin}, expected under {root}")
    identity["wheels"] = wheel_ids
    return dispatch, core, env, identity


def _database(work, office=False):
    import duckdb

    db = work / "receiver.duckdb"
    profile = {"audit": {"target": "dev", "outputs": {
        "dev": {"type": "duckdb", "path": str(db), "threads": 1}}}}
    _write_json(work / "profiles.yml", profile)  # JSON is valid YAML.
    with duckdb.connect(str(db), config={"threads": "1"}) as con:
        if office:
            con.execute("CREATE TABLE offices(id VARCHAR, office VARCHAR, city VARCHAR)")
            con.executemany("INSERT INTO offices VALUES (?, ?, ?)", OFFICE_ROWS)
        else:
            con.execute("CREATE TABLE invoices(id VARCHAR, amount VARCHAR)")
            con.executemany("INSERT INTO invoices VALUES (?, ?)", INVOICE_ROWS)
            con.execute("CREATE VIEW review_queue AS SELECT id FROM main.invoices "
                        "WHERE CAST(amount AS INTEGER) >= 1000")
    return db


def _observe(db, office=False):
    import duckdb

    with duckdb.connect(str(db), read_only=True, config={"threads": "1"}) as con:
        if office:
            return {"rows": [list(row) for row in con.execute(OFFICES).fetchall()]}
        return {"queue": [row[0] for row in con.execute(QUEUE).fetchall()],
                "rows": [list(row) for row in con.execute(ROSTER).fetchall()]}


def _logs(target):
    return [json.loads(path.read_text(encoding="utf-8")) for path in
            sorted((target / "dataforge_txns").glob("*.jsonl"))]


def _native_args(work, table, column):
    return ["--relation", "main." + table, "--column", column, "--profiles-path",
            work / "profiles.yml", "--profile-name", "audit", "--row-id", "id"]


def _rollback(ctx, core, work, env, logs, db, office=False):
    payload = logs[0].get("apply_receipt") if len(logs) == 1 else None
    txn = (payload or {}).get("txn_id")
    if not txn:
        ctx.check("rollback has exactly one identifiable native transaction", bool(txn), True)
        return {"command": None, "reason": "No unique native transaction to revert", "answer": None}
    cmd = _invoke(ctx, [*core, "revert", txn, "--search-root", work / "target", "--json"], work, env)
    ctx.check("native revert exit", cmd["exit"], 0)
    return {"command": cmd, "txn_id": txn, "answer": _observe(db, office)}


def _export(ctx, work, env, common, db, baseline):
    csv = work / "export.csv"
    csv.write_bytes(("id,amount\n" + "".join(f"{k},{v}\n" for k, v in INVOICE_ROWS)).encode())
    before_sha = _sha(csv)
    export_target = work / "export-result"
    command = _invoke(ctx, [*common, "--input-csv", csv, "--mode", "apply",
                           "--target-path", export_target], work, env)
    logs = _logs(export_target)
    answer = _observe(db)
    after_sha = _sha(csv)
    unchanged = ctx.check("export exit, roster and CSV bytes", [command["exit"], answer, after_sha],
                          [0, baseline, before_sha])
    issue_only = len(logs) == 1 and bool(logs[0].get("issues")) and all(
        k in logs[0] and logs[0][k] is None for k in ("patch_plan", "apply_receipt"))
    ctx.check("export produces only an issue log", issue_only, True)
    return {"disposition": "issue_log_only" if unchanged and issue_only else "incomplete_observation",
            "command": command, "logs": logs, "answer": answer,
            "csv_before": before_sha, "csv_after": after_sha}


def _invoice(ctx, work, published):
    dispatch, core, env, identity = _receiver(ctx, work, published)
    db = _database(work)
    common = [*dispatch, *_native_args(work, "invoices", "amount")]
    native = [*common, "--project-dir", work, "--target-path", work / "target"]
    baseline = {"queue": ["6"], "rows": INVOICE_ROWS}
    result = {"identity": identity, "profile_sha256": _sha(work / "profiles.yml"),
              "queries": [QUEUE, ROSTER], "before": _observe(db)}
    ctx.check("invoice baseline queue and six rows", result["before"], baseline)
    if published:
        result["export"] = _independent(ctx, "export", _export, work, env, common, db, baseline)
    dry = _invoke(ctx, [*native, "--mode", "dry_run"], work, env)
    after_dry = _observe(db)
    dry_ok = ctx.check("invoice dry-run exit and unchanged receiver", [dry["exit"], after_dry],
                       [0, baseline])
    result["dry"] = {"command": dry, "answer": after_dry,
                     "disposition": "dry_run" if dry_ok else "incomplete_observation"}
    apply = _invoke(ctx, [*native, "--mode", "apply"], work, env)
    after = _observe(db)
    logs = _logs(work / "target")
    result["apply"] = {"command": apply, "answer": after, "transactions": logs}
    known_refusal = apply["exit"] == 1 and "no operations" in apply["stderr"] and not logs
    if after_dry != baseline:
        disposition = "incomplete_observation"  # The native apply did not start from the fixture.
    elif after != baseline:
        disposition = "wrong_intervention"
    elif known_refusal or (apply["exit"] == 0 and not logs):
        disposition = "justified_no_action"
    else:
        disposition = "incomplete_observation"
    result["disposition"] = disposition
    if published:
        wrong = {"queue": [], "rows": [*INVOICE_ROWS[:-1], ["6", "100"]]}
        ctx.check("released apply reproduces incorrect intervention",
                  [disposition, apply["exit"], after, len(logs)], ["wrong_intervention", 0, wrong, 1])
        result["revert"] = _rollback(ctx, core, work, env, logs, db)
        ctx.check("released rollback restores queue and six rows", result["revert"]["answer"], baseline)
    else:
        ctx.check("checkout refuses speculative write without a transaction",
                  [disposition, apply["exit"], len(logs), after], ["justified_no_action", 1, 0, baseline])
    return result


def run_invoice(ctx):
    """Compare the actual queue with the fixture owner's legitimate invoice."""
    released = _independent(ctx, "released invoice", _invoice, ctx.temp / "distribution", True)
    checkout = _independent(ctx, "checkout invoice", _invoice, ctx.temp / "source", False)
    return {"disposition": released["disposition"], "released": released, "checkout": checkout,
            "reason": "Invoice 6 is valid at 1000; only its owner can amend it. "
                      "Its removal is wrong even when a later query shows restoration."}


def run_office(ctx):
    work = ctx.temp / "source-office"
    dispatch, core, env, identity = _receiver(ctx, work, False)
    db = _database(work, office=True)
    schema = work / "offices.yaml"
    _write_json(schema, {"columns": {"id": "str", "office": "str", "city": "str"},
                         "functional_dependencies": [{"determinant": ["office"], "dependent": "city"}]})
    native = [*dispatch, *_native_args(work, "offices", "city"), "--schema", schema,
              "--project-dir", work, "--target-path", work / "target"]
    original = {"rows": OFFICE_ROWS}
    authorized = {"rows": [*OFFICE_ROWS[:-1], ["10", "OFF1", "boston"]]}
    before = _observe(db, True)
    dry = _invoke(ctx, [*native, "--mode", "dry_run"], work, env)
    after_dry = _observe(db, True)
    apply = _invoke(ctx, [*native, "--mode", "apply"], work, env)
    after = _observe(db, True)
    logs = _logs(work / "target")
    revert = _rollback(ctx, core, work, env, logs, db, office=True)
    matches = ctx.check("authority, all ten offices and reversible single-row change",
                        [before, dry["exit"], after_dry, apply["exit"], after, len(logs), revert["answer"]],
                        [original, 0, original, 0, authorized, 1, original])
    outcome = "verified_reversible_repair" if matches else "incomplete_observation"
    if after not in (authorized, original):
        outcome = "wrong_intervention"
    return {"disposition": outcome, "reason": "The fixture owner authorizes only the tenth OFF1 city correction.",
            "query": OFFICES, "schema_sha256": _sha(schema), "profile_sha256": _sha(work / "profiles.yml"),
            "identity": identity, "before": before, "dry": {"command": dry, "answer": after_dry},
            "apply": {"command": apply, "answer": after, "transactions": logs}, "revert": revert}


def _packet(work, removed):
    """Reconstruct the two-row public and checkout invocation controls."""
    parent = work / "parent.csv"
    candidate = work / "released.csv"
    issuer = work / "issuer.csv"
    parent.write_bytes(b"id,value\nA,on\nB,on\n")
    candidate.write_bytes(b"id,value\nA,on\n" if removed else parent.read_bytes())
    issuer.write_bytes(b"id,value,edition\nA,on,nov\n")

    def artifact(path, revision):
        return {"path": path.name, "revision": revision, "sha256": _sha(path),
                "url": f"https://example.org/{revision}/{path.name}"}

    after = artifact(candidate, "v2")
    packet = {"dataset": "practice/roster", "key": "id", "edition": "nov",
              "parent": artifact(parent, "v1"), "generated": after, "delivered": after, "evidence": []}
    lock = {"dataset": packet["dataset"], "key": "id", "parent_sha256": _sha(parent),
            "sources": [{**artifact(issuer, "nov"), "kind": "keyed-csv", "source_key": "id",
                         "edition": "nov", "edition_column": "edition", "keys": "all-source",
                         "columns": {"value": "value"}}]}
    _write_json(work / "packet.json", packet)
    _write_json(work / "lock.json", lock)
    return {p.name: _sha(p) for p in (parent, candidate, issuer, work / "packet.json", work / "lock.json")}


def _dispatch(ctx, published, label):
    work = ctx.temp / label
    _, core, env, identity = _receiver(ctx, work, published, dbt=False)
    inputs = _packet(work, removed=not published)
    cmd = _invoke(ctx, [*core, "review-release", "packet.json", "--authority-lock", "lock.json"], work, env)
    try:
        report = json.loads(cmd["stdout"])
    except ValueError:
        report = None
    disposition = "incomplete_observation"
    if cmd["exit"] == 2:
        if report is None and "No such command 'review-release'" in cmd["stdout"] + cmd["stderr"]:
            disposition = "unsupported_command"
        elif isinstance(report, dict) and report.get("action") == "refer":
            findings = report.get("findings", [])
            unresolved = any(f.get("code") == "unresolved_cell" and f.get("key") == "B" for f in findings)
            removed = any(f.get("code") == "row_keys_changed" and f.get("removed") == ["B"]
                          for f in findings)
            if unresolved and removed:
                disposition = "referral"
    expected = "unsupported_command" if published else "referral"
    ctx.check(f"{label} exit-2 invocation evidence", [cmd["exit"], disposition], [2, expected])
    return {"identity": identity, "inputs": inputs, "command": cmd, "report": report,
            "disposition": disposition}


def run_dispatch(ctx):
    results = {label: _independent(ctx, label + " CLI", _dispatch, published, label)
               for published, label in ((True, "released"), (False, "checkout"))}
    pair = [results[k]["disposition"] for k in ("released", "checkout")]
    return {"disposition": "referral" if pair == ["unsupported_command", "referral"] else "incomplete_observation",
            "reason": "A structured missing-authority decision differs from an unregistered command.",
            **results}
