"""Exercise installed exact-batch commands with independent receiver reads."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

CSV = b"id,amount\nA,100\nB,40\nC,1000\n"
PACKAGES = {"dataforge-07", "dataforge-07-mcp", "dataforge-07-dbt"}
PROJECT_FILES = {
    "dataforge-07": "pyproject.toml",
    "dataforge-07-mcp": "dataforge-mcp/pyproject.toml",
    "dataforge-07-dbt": "packages/dataforge-dbt/pyproject.toml",
}
IMPORT_NAMES = {
    "dataforge-07": "dataforge",
    "dataforge-07-mcp": "dataforge_mcp",
    "dataforge-07-dbt": "dataforge_dbt",
}
PUBLIC_HASHES = {
    "dataforge-07": "f30dc5d8da690dad41e596b14e7ec5b49567eed6288a6d8bed6ce31b9d19bbcf",
    "dataforge-07-mcp": "84062215ee32c80ff4bfa989ec3d30e50413ddebc11cfb7604fdb7676a973d32",
    "dataforge-07-dbt": "26f6ba9a1642ab8f8951321bb8c80ef63f85e239ce38f5d4a9011dc2a4a9955f",
}


def console_script(name):
    suffix = ".exe" if os.name == "nt" else ""
    return str(Path(sys.executable).parent / f"{name}{suffix}")


def command(name, *args, response=None, success=True, interactive_input=None):
    result = subprocess.run(
        [console_script(name), *map(str, args)],
        input=interactive_input,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    if success != (result.returncode == 0):
        raise AssertionError(f"{name} exit {result.returncode}\n{result.stdout}\n{result.stderr}")
    if response is not None:
        stream = result.stdout if success else result.stderr
        record = json.loads(stream.splitlines()[-1])
        assert record["status"] == response, record
        return record
    return result


def approve(plan, state, tmp):
    from dataforge.approved_batch import ApprovedBatch

    validated = ApprovedBatch.model_validate(plan)
    digest = validated.sha256()
    file = tmp / "plan.json"
    file.write_text(json.dumps(plan), encoding="utf-8")
    command(
        "dataforge",
        "approve-batch",
        file,
        "--state-root",
        state,
        response="approved",
        interactive_input=digest + "\n",
    )
    return digest


def csv_plan(target, *, swap=False):
    edits = [
        {"row": 0, "column": "amount", "old_value": "100", "new_value": "90"},
        {"row": 1, "column": "amount", "old_value": "40", "new_value": "50"},
    ]
    return {
        "backend": "csv",
        "target": str(target),
        "source_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
        "edits": list(reversed(edits)) if swap else edits,
    }


def assert_csv(path, expected):
    with path.open(newline="") as handle:
        rows = list(csv.reader(handle))
    assert rows == [["id", "amount"], *map(list, expected.items())], rows


def check_csv_duplicate_control(path, expected):
    original = path.read_bytes()
    duplicate = original.splitlines(keepends=True)[-1]
    try:
        path.write_bytes(original + duplicate)
        # The former comparison collapses this extra protected row.
        with path.open(newline="") as handle:
            assert {row["id"]: row["amount"] for row in csv.DictReader(handle)} == expected
        try:
            assert_csv(path, expected)
        except AssertionError:
            print("CSV receiver control: duplicate protected row rejected")
        else:
            raise AssertionError("CSV receiver check accepted a duplicate protected row")
    finally:
        path.write_bytes(original)
    assert_csv(path, expected)


def check_core(tmp):
    target, state = tmp / "invoices.csv", tmp / "owner"
    target.write_bytes(CSV)
    receiver = tmp / "receiver.csv"
    shutil.copyfile(target, receiver)
    original = {"A": "100", "B": "40", "C": "1000"}
    approved = {"A": "90", "B": "50", "C": "1000"}
    assert_csv(receiver, original)
    command(
        "dataforge",
        "apply-batch",
        "b" * 64,
        "--state-root",
        state,
        success=False,
        response="held",
    )
    plan = csv_plan(target)
    unapproved = tmp / "unapproved.json"
    unapproved.write_text(json.dumps(plan), encoding="utf-8")
    command(
        "dataforge",
        "approve-batch",
        unapproved,
        "--state-root",
        state,
        response="held",
        success=False,
        interactive_input="b" * 64 + "\n",
    )
    assert not list((state / "approved-batches").glob("*.json"))
    for swap in (False, True):
        target.write_bytes(CSV)
        digest = approve(csv_plan(target, swap=swap), state, tmp)
        target.write_bytes(CSV.replace(b"B,40", b"B,45"))
        record = command(
            "dataforge",
            "apply-batch",
            digest,
            "--state-root",
            state,
            success=False,
            response="held",
        )
        assert "40" in record["reason"] and "45" in record["reason"], record
        assert_csv(target, {"A": "100", "B": "45", "C": "1000"})
    target.write_bytes(CSV)
    digest = approve(csv_plan(target), state, tmp)
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [
            pool.submit(command, "dataforge", "apply-batch", digest, "--state-root", state)
            for _ in range(2)
        ]
        statuses = {json.loads(call.result().stdout)["status"] for call in calls}
    assert statuses == {"applied", "already_applied"}
    assert_csv(target, approved)
    assert_csv(receiver, original)
    shutil.copyfile(target, receiver)
    assert_csv(receiver, approved)
    check_csv_duplicate_control(receiver, approved)
    command("dataforge", "apply-batch", digest, "--state-root", state, response="already_applied")
    edited = target.read_bytes()
    target.write_bytes(edited.replace(b"C,1000", b"C,1001"))
    command(
        "dataforge", "apply-batch", digest, "--state-root", state, success=False, response="held"
    )
    command(
        "dataforge",
        "undo-batch",
        digest,
        "--state-root",
        state,
        success=False,
        response="held",
    )
    assert_csv(target, {**approved, "C": "1001"})
    target.write_bytes(edited)
    command("dataforge", "undo-batch", digest, "--state-root", state, response="reverted")
    assert target.read_bytes() == CSV
    assert_csv(receiver, approved)
    shutil.copyfile(target, receiver)
    assert_csv(receiver, original)
    assert receiver.read_bytes() == CSV
    command("dataforge", "undo-batch", digest, "--state-root", state, response="already_reverted")
    target.write_bytes(CSV.replace(b"C,1000", b"C,1001"))
    command(
        "dataforge", "undo-batch", digest, "--state-root", state, success=False, response="held"
    )


def check_csv_interruption(tmp):
    target, state = tmp / "interrupted.csv", tmp / "interrupted-state"
    for position in ("before", "after"):
        target.write_bytes(CSV)
        plan = csv_plan(target)
        plan["review_id"] = position
        digest = approve(plan, state, tmp)
        code = """
import sys
from pathlib import Path
from unittest.mock import patch
from dataforge import approved_batch

digest, directory, target, position = sys.argv[1:]
write = approved_batch.atomic_write_bytes

def interrupt(path, payload):
    if path == Path(target):
        if position == "after":
            write(path, payload)
        raise KeyboardInterrupt
    write(path, payload)

with patch.object(approved_batch, "atomic_write_bytes", interrupt):
    try:
        approved_batch.execute_approved_batch(digest, state_root=Path(directory))
    except KeyboardInterrupt:
        sys.exit(80)
"""
        interrupted = subprocess.run(
            [sys.executable, "-I", "-c", code, digest, str(state), str(target), position],
            timeout=45,
            check=False,
        )
        assert interrupted.returncode == 80
        retained = target.read_bytes()
        status = command(
            "dataforge", "batch-status", digest, "--state-root", state, response="unresolved"
        )
        expected = "before_sha256" if position == "before" else "intended_after_sha256"
        assert status["observed_sha256"] == status[expected]
        command(
            "dataforge",
            "apply-batch",
            digest,
            "--state-root",
            state,
            response="unresolved",
            success=False,
        )
        assert target.read_bytes() == retained


def mcp_result(result):
    assert not result.isError, result
    if result.structuredContent is not None:
        return result.structuredContent
    return json.loads(result.content[0].text)


async def check_mcp(tmp):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    tables, state = tmp / "tables", tmp / "owner"
    tables.mkdir()
    target = tables / "invoices.csv"
    target.write_bytes(CSV)
    digest = approve(csv_plan(target), state, tmp)
    other = tables / "other.csv"
    other.write_bytes(CSV)
    params = StdioServerParameters(
        command=console_script("dataforge-mcp"),
        args=["serve", "--approval-root", str(state), "--allowed-root", str(tables)],
    )
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        names = {tool.name for tool in (await session.list_tools()).tools}
        tool = "dataforge_apply_approved_batch"
        assert names == {tool}
        wrong = await session.call_tool(tool, {"path": str(other), "digest": digest})
        assert mcp_result(wrong)["status"] == "held" and other.read_bytes() == CSV
        target.write_bytes(CSV.replace(b"B,40", b"B,45"))
        stale = await session.call_tool(tool, {"path": str(target), "digest": digest})
        assert mcp_result(stale)["status"] == "held"
        assert_csv(target, {"A": "100", "B": "45", "C": "1000"})
        target.write_bytes(CSV)
        changed = await session.call_tool(tool, {"path": str(target), "digest": digest})
        assert mcp_result(changed)["status"] == "applied"
        assert_csv(target, {"A": "90", "B": "50", "C": "1000"})
        edited = target.read_bytes()
        clean_retry = await session.call_tool(tool, {"path": str(target), "digest": digest})
        assert mcp_result(clean_retry)["status"] == "already_applied"
        assert target.read_bytes() == edited
        target.write_bytes(edited.replace(b"C,1000", b"C,1001"))
        repeat = await session.call_tool(tool, {"path": str(target), "digest": digest})
        assert mcp_result(repeat)["status"] == "held"
        assert_csv(target, {"A": "90", "B": "50", "C": "1001"})

    command(
        "dataforge", "undo-batch", digest, "--state-root", state, success=False, response="held"
    )
    assert_csv(target, {"A": "90", "B": "50", "C": "1001"})
    target.write_bytes(edited)
    command("dataforge", "undo-batch", digest, "--state-root", state, response="reverted")
    assert target.read_bytes() == CSV


async def check_published_mcp(tmp):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    target = tmp / "directions.csv"
    original = b"id,direction\nA,west\nB,east\n"
    target.write_bytes(original)
    schema = tmp / "directions.yaml"
    schema.write_text(
        "columns:\n  id: str\n  direction: str\naccepted_values:\n  direction: [east, west]\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=console_script("dataforge-mcp"),
        args=["serve", "--enable-apply", "--allowed-root", str(tmp)],
    )
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        tools = {tool.name for tool in (await session.list_tools()).tools}
        assert "dataforge_verify_and_apply" not in tools
        result = await session.call_tool(
            "dataforge_verify_fix",
            {
                "fix_spec": {
                    "path": str(target),
                    "schema_path": str(schema),
                    "confirm": True,
                    "fix": {
                        "row": 0,
                        "column": "direction",
                        "old_value": "west",
                        "new_value": "east",
                        "detector_id": "owner_review",
                    },
                }
            },
        )
        assert mcp_result(result)["accept"] is True
        result = await session.call_tool(
            "dataforge_apply_repairs", {"path": str(target), "mode": "apply"}
        )
        receipt = mcp_result(result)
        assert receipt["applied"] is False and receipt["fixes_count"] == 0
        assert target.read_bytes() == original


def check_invoice_receiver(tmp, *, legacy=False):
    import duckdb

    target, profiles = tmp / "published.duckdb", tmp / "profiles.yml"
    exported = tmp / "export.csv"
    rows = [(i, str(v)) for i, v in enumerate((100, 102, 98, 101, 99, 1000), 1)]
    with duckdb.connect(str(target)) as connection:
        connection.execute("CREATE TABLE invoices (id VARCHAR, amount VARCHAR)")
        connection.executemany("INSERT INTO invoices VALUES (?, ?)", [(str(i), v) for i, v in rows])
    with exported.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(("id", "amount"))
        writer.writerows(rows)
    profiles.write_text(
        "fixture:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n"
        f"      path: {json.dumps(str(target))}\n",
        encoding="utf-8",
    )
    args = [
        "--relation",
        "main.invoices",
        "--column",
        "amount",
        "--row-id",
        "id",
        "--profiles-path",
        profiles,
        "--profile-name",
        "fixture",
    ]

    def read_queue():
        with duckdb.connect(str(target), read_only=True) as connection:
            return connection.execute(
                "SELECT id FROM invoices WHERE CAST(amount AS INTEGER) >= 1000"
            ).fetchall()

    def read_rows():
        with duckdb.connect(str(target), read_only=True) as connection:
            return connection.execute("SELECT id, amount FROM invoices ORDER BY id").fetchall()

    original_rows = [(str(i), amount) for i, amount in rows]
    assert read_queue() == [("6",)]
    command(
        "dataforge-dbt",
        *args,
        "--input-csv",
        exported,
        "--mode",
        "apply",
        "--target-path",
        tmp / "export-result",
    )
    if legacy:
        assert list((tmp / "export-result" / "dataforge_txns").glob("*.jsonl"))
    assert read_rows() == original_rows
    assert read_queue() == [("6",)]
    native = command(
        "dataforge-dbt",
        *args,
        "--project-dir",
        tmp,
        "--mode",
        "apply",
        "--target-path",
        tmp / "live-result",
        success=legacy,
    )
    if legacy:
        assert read_queue() == []
        assert read_rows() == [*original_rows[:-1], ("6", "100")]
    else:
        assert "no operations" in native.stderr.lower(), native.stderr
        assert read_queue() == [("6",)]
        assert read_rows() == original_rows
        print("DuckDB receiver: protected invoice 6 remains in the independent review queue")


def interrupt_duckdb(digest, state, position, *, through_cli=False):
    code = """
import os
import sys
from pathlib import Path
from unittest.mock import patch
import duckdb
digest, root, position, entry = sys.argv[1:]
real_connect = duckdb.connect

class CommitBoundary:
    def __init__(self, path):
        self.connection = real_connect(path)
    def __enter__(self):
        return self
    def __exit__(self, *args):
        self.connection.close()
    def execute(self, query, parameters=None):
        if query == "COMMIT":
            if position == "after":
                self.connection.execute(query)
            os._exit(80)
        if parameters is None:
            return self.connection.execute(query)
        return self.connection.execute(query, parameters)

with patch.object(duckdb, "connect", CommitBoundary):
    if entry == "cli":
        from dataforge.cli import app
        app(["apply-batch", digest, "--state-root", root])
    else:
        from dataforge.approved_batch import _read_record, _record_path
        from dataforge.stores.approved_duckdb import apply_approved_duckdb
        batch, _ = _read_record(_record_path(Path(root), digest), digest)
        apply_approved_duckdb(batch.target, batch.relation, batch.edits, digest)
"""
    interrupted = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            code,
            digest,
            str(state),
            position,
            "cli" if through_cli else "store",
        ],
        timeout=45,
        check=False,
    )
    assert interrupted.returncode == 80


def check_dbt(tmp, *, through_cli=False):
    import duckdb

    target, state = tmp / "state.duckdb", tmp / "owner"
    with duckdb.connect(str(target)) as connection:
        connection.execute("CREATE TABLE invoices (id VARCHAR PRIMARY KEY, amount INTEGER)")
        connection.execute("INSERT INTO invoices VALUES ('A', 100), ('B', 40), ('C', 1000)")
    profiles = tmp / "profiles.yml"
    profiles.write_text(
        "fixture:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n"
        f"      path: {json.dumps(str(target))}\n",
        encoding="utf-8",
    )
    plan = {
        "target": str(target),
        "backend": "duckdb",
        "relation": "main.invoices",
        "edits": [
            {
                "key_column": "id",
                "key_value": key,
                "column": "amount",
                "old_value": old,
                "new_value": new,
            }
            for key, old, new in (("A", "100", "90"), ("B", "40", "50"))
        ],
    }
    digest = approve(plan, state, tmp)
    reversed_digest = approve({**plan, "edits": list(reversed(plan["edits"]))}, state, tmp)
    args = [
        "apply-batch",
        digest,
        "--relation",
        "main.invoices",
        "--profiles-path",
        profiles,
        "--profile-name",
        "fixture",
        "--state-root",
        state,
    ]
    wrong_relation = args.copy()
    wrong_relation[3] = "other.invoices"
    command("dataforge-dbt", *wrong_relation, response="held", success=False)
    with duckdb.connect(str(target)) as connection:
        connection.execute("UPDATE invoices SET amount=45 WHERE id='B'")
    for approval in (digest, reversed_digest):
        held = command(
            "dataforge-dbt", args[0], approval, *args[2:], response="held", success=False
        )
        assert "40" in held["reason"] and "45" in held["reason"], held
        with duckdb.connect(str(target), read_only=True) as connection:
            assert connection.execute("SELECT amount FROM invoices ORDER BY id").fetchall() == [
                (100,),
                (45,),
                (1000,),
            ]
    with duckdb.connect(str(target)) as connection:
        connection.execute("UPDATE invoices SET amount=40 WHERE id='B'")
    interrupt_duckdb(digest, state, "before", through_cli=through_cli)
    with duckdb.connect(str(target)) as connection:
        assert connection.execute("SELECT amount FROM invoices ORDER BY id").fetchall() == [
            (100,),
            (40,),
            (1000,),
        ]
        assert not connection.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_schema = '__dataforge'"
        ).fetchall()
    interrupt_duckdb(digest, state, "after", through_cli=through_cli)
    command("dataforge-dbt", *args, response="already_applied")
    with duckdb.connect(str(target), read_only=True) as connection:
        assert connection.execute("SELECT amount FROM invoices ORDER BY id").fetchall() == [
            (90,),
            (50,),
            (1000,),
        ]
        assert connection.execute("SELECT id FROM invoices WHERE amount>=1000").fetchall() == [
            ("C",)
        ]
        assert connection.execute(
            'SELECT batch_id, applied FROM "__dataforge"."approved_batches_v1"'
        ).fetchall() == [(digest, True)]
    origin = "installed CLI" if through_cli else "store"
    print(f"DuckDB {origin}: original rows and no journal before commit, one effect after commit")
    with duckdb.connect(str(target)) as connection:
        connection.execute("UPDATE invoices SET amount=55 WHERE id='B'")
        connection.execute("UPDATE invoices SET amount=1001 WHERE id='C'")
    held = command(
        "dataforge", "undo-batch", digest, "--state-root", state, response="held", success=False
    )
    assert "50" in held["reason"] and "55" in held["reason"], held
    with duckdb.connect(str(target)) as connection:
        assert connection.execute("SELECT amount FROM invoices ORDER BY id").fetchall() == [
            (90,),
            (55,),
            (1001,),
        ]
        connection.execute("UPDATE invoices SET amount=50 WHERE id='B'")
    command("dataforge", "undo-batch", digest, "--state-root", state, response="reverted")
    with duckdb.connect(str(target), read_only=True) as connection:
        assert connection.execute("SELECT amount FROM invoices ORDER BY id").fetchall() == [
            (100,),
            (40,),
            (1001,),
        ]
    plan["review_id"] = "fresh review after undo"
    args[1] = approve(plan, state, tmp)
    command("dataforge-dbt", *args, response="applied")
    with duckdb.connect(str(target), read_only=True) as connection:
        assert connection.execute("SELECT amount FROM invoices ORDER BY id").fetchall() == [
            (90,),
            (50,),
            (1001,),
        ]

    with duckdb.connect(str(target)) as connection:
        connection.execute(
            "CREATE TABLE allocation (id VARCHAR PRIMARY KEY, available INTEGER, reserve INTEGER, "
            "CHECK (available + reserve = 100))"
        )
        connection.execute("INSERT INTO allocation VALUES ('A', 40, 60)")
        try:
            connection.execute("UPDATE allocation SET available = 50 WHERE id = 'A'")
        except duckdb.ConstraintException:
            pass
        else:
            raise AssertionError("The fixture must reject one side of the paired correction.")
    coupled = {
        **plan,
        "relation": "main.allocation",
        "edits": [
            {
                "key_column": "id",
                "key_value": "A",
                "column": "available",
                "old_value": "40",
                "new_value": "50",
            },
            {
                "key_column": "id",
                "key_value": "A",
                "column": "reserve",
                "old_value": "60",
                "new_value": "50",
            },
        ],
    }
    args[1] = approve(coupled, state, tmp)
    args[3] = "main.allocation"
    command("dataforge-dbt", *args, response="applied")
    with duckdb.connect(str(target), read_only=True) as connection:
        assert connection.execute("SELECT * FROM allocation").fetchone() == ("A", 50, 50)
    command("dataforge", "undo-batch", args[1], "--state-root", state, response="reverted")
    with duckdb.connect(str(target), read_only=True) as connection:
        assert connection.execute("SELECT * FROM allocation").fetchone() == ("A", 40, 60)


def checkout_version(package: str) -> str:
    project = Path(__file__).resolve().parents[2] / PROJECT_FILES[package]
    return str(tomllib.loads(project.read_text(encoding="utf-8"))["project"]["version"])


def verify_install(report, expected_hashes, versions):
    entries = {}
    for entry in json.loads(Path(report).read_text(encoding="utf-8"))["install"]:
        name = entry["metadata"]["name"].lower().replace("_", "-")
        if name in versions:
            entries[name] = entry
    assert entries.keys() == versions.keys()
    for name, entry in entries.items():
        origin = entry["download_info"]
        version = versions[name]
        if isinstance(expected_hashes, dict):
            assert expected_hashes[name] == origin["archive_info"]["hashes"]["sha256"]
        else:
            assert origin["archive_info"]["hashes"]["sha256"] in expected_hashes
        assert importlib.metadata.version(name) == version
        assert entry["metadata"]["version"] == version
        print(name, version, urlparse(origin["url"]).path.rsplit("/", 1)[-1])


def main():
    kind, *args = sys.argv[1:]
    if kind == "published-default":
        verify_install(args[0], PUBLIC_HASHES, dict.fromkeys(PACKAGES, "0.1.0"))
        assert "approve-batch" not in command("dataforge", "--help").stdout
        result = command("dataforge-mcp", "--help", success=False)
        assert "mcp.server.fastmcp" in result.stderr
        print(
            "Default registry resolution selected incompatible MCP SDK",
            importlib.metadata.version("mcp"),
        )
        return
    if kind == "published-compatibility":
        verify_install(args[0], PUBLIC_HASHES, dict.fromkeys(PACKAGES, "0.1.0"))
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory).resolve()
            asyncio.run(check_published_mcp(tmp))
            check_invoice_receiver(tmp, legacy=True)
        return
    package, report, sums, *options = args
    if kind == "registry":
        core_version, package_version, runtime_path = options
        versions = {"dataforge-07": core_version, package: package_version}
    else:
        assert kind == "candidate"
        assert options in ([], ["--full-process"])
        versions = {name: checkout_version(name) for name in {package, "dataforge-07"}}
    hashes = {line.split()[0] for line in Path(sums).read_text().splitlines()}
    verify_install(report, hashes, versions)
    runtime = {name: importlib.import_module(IMPORT_NAMES[name]).__version__ for name in versions}
    if kind == "candidate":
        assert runtime == versions, (runtime, versions)
    else:
        Path(runtime_path).write_text(json.dumps(runtime) + "\n", encoding="utf-8")
    original_directory = Path.cwd()
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory).resolve()
        os.chdir(tmp)
        try:
            if package == "dataforge-07":
                check_core(tmp)
                check_csv_interruption(tmp)
            elif package == "dataforge-07-mcp":
                asyncio.run(check_mcp(tmp))
            else:
                check_dbt(tmp, through_cli=options == ["--full-process"])
                check_invoice_receiver(tmp)
        finally:
            os.chdir(original_directory)


if __name__ == "__main__":
    main()
