"""Exercise installed exact-batch commands with independent receiver reads."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import importlib.metadata
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse

CSV = b"id,amount\nA,100\nB,40\nC,1000\n"
PACKAGES = {"dataforge-07", "dataforge-07-mcp", "dataforge-07-dbt"}
PUBLIC_HASHES = {
    "dataforge-07": "f30dc5d8da690dad41e596b14e7ec5b49567eed6288a6d8bed6ce31b9d19bbcf",
    "dataforge-07-mcp": "84062215ee32c80ff4bfa989ec3d30e50413ddebc11cfb7604fdb7676a973d32",
    "dataforge-07-dbt": "26f6ba9a1642ab8f8951321bb8c80ef63f85e239ce38f5d4a9011dc2a4a9955f",
}


def command(name, *args, response=None, success=True, interactive_input=None):
    binary = Path(sys.executable).parent / name
    result = subprocess.run(
        [str(binary), *map(str, args)],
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


def csv_values(path):
    with path.open(newline="") as handle:
        return {row["id"]: row["amount"] for row in csv.DictReader(handle)}


def check_core(tmp):
    target, state = tmp / "invoices.csv", tmp / "owner"
    target.write_bytes(CSV)
    command(
        "dataforge",
        "apply-batch",
        "b" * 64,
        "--state-root",
        state,
        success=False,
        response="held",
    )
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
        assert csv_values(target) == {"A": "100", "B": "45", "C": "1000"}
    target.write_bytes(CSV)
    digest = approve(csv_plan(target), state, tmp)
    command("dataforge", "apply-batch", digest, "--state-root", state, response="applied")
    assert csv_values(target) == {"A": "90", "B": "50", "C": "1000"}
    command("dataforge", "apply-batch", digest, "--state-root", state, response="already_applied")
    edited = target.read_bytes()
    target.write_bytes(edited.replace(b"C,1000", b"C,1001"))
    command(
        "dataforge",
        "undo-batch",
        digest,
        "--state-root",
        state,
        success=False,
        response="held",
    )
    assert csv_values(target)["C"] == "1001"
    target.write_bytes(edited)
    command("dataforge", "undo-batch", digest, "--state-root", state, response="reverted")
    assert target.read_bytes() == CSV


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
        command=str(Path(sys.executable).parent / "dataforge-mcp"),
        args=["serve", "--approval-root", str(state), "--allowed-root", str(tables)],
    )
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        names = {tool.name for tool in (await session.list_tools()).tools}
        assert "dataforge_apply_repairs" not in names
        assert "dataforge_verify_and_apply" not in names
        tool = "dataforge_apply_approved_batch"
        wrong = await session.call_tool(tool, {"path": str(other), "digest": digest})
        assert mcp_result(wrong)["status"] == "held" and other.read_bytes() == CSV
        target.write_bytes(CSV.replace(b"B,40", b"B,45"))
        stale = await session.call_tool(tool, {"path": str(target), "digest": digest})
        assert mcp_result(stale)["status"] == "held"
        assert csv_values(target)["A"] == "100"
        target.write_bytes(CSV)
        changed = await session.call_tool(tool, {"path": str(target), "digest": digest})
        assert mcp_result(changed)["status"] == "applied"
        assert csv_values(target) == {"A": "90", "B": "50", "C": "1000"}


def check_dbt(tmp):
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
    with duckdb.connect(str(target)) as connection:
        connection.execute("UPDATE invoices SET amount=45 WHERE id='B'")
    held = command("dataforge-dbt", *args, response="held", success=False)
    assert "40" in held["reason"] and "45" in held["reason"], held
    with duckdb.connect(str(target)) as connection:
        assert connection.execute("SELECT amount FROM invoices WHERE id='A'").fetchone() == (100,)
        connection.execute("UPDATE invoices SET amount=40 WHERE id='B'")
    command("dataforge-dbt", *args, response="applied")
    with duckdb.connect(str(target), read_only=True) as connection:
        assert connection.execute("SELECT amount FROM invoices ORDER BY id").fetchall() == [
            (90,),
            (50,),
            (1000,),
        ]
        assert connection.execute("SELECT id FROM invoices WHERE amount>=1000").fetchall() == [
            ("C",)
        ]
    command("dataforge-dbt", *args, response="already_applied")
    command("dataforge", "undo-batch", digest, "--state-root", state, response="reverted")
    with duckdb.connect(str(target), read_only=True) as connection:
        assert connection.execute("SELECT amount FROM invoices ORDER BY id").fetchall() == [
            (100,),
            (40,),
            (1000,),
        ]


def verify_install(report, expected_hashes, version, packages):
    entries = {}
    for entry in json.loads(Path(report).read_text(encoding="utf-8"))["install"]:
        name = entry["metadata"]["name"].lower().replace("_", "-")
        if name in packages:
            entries[name] = entry
    assert set(entries) == packages
    for name, entry in entries.items():
        origin = entry["download_info"]
        if isinstance(expected_hashes, dict):
            assert expected_hashes[name] == origin["archive_info"]["hashes"]["sha256"]
        else:
            assert origin["archive_info"]["hashes"]["sha256"] in expected_hashes
        assert importlib.metadata.version(name) == version
        assert entry["metadata"]["version"] == version
        print(name, version, urlparse(origin["url"]).path.rsplit("/", 1)[-1])


def main():
    kind, *args = sys.argv[1:]
    if kind == "published":
        verify_install(args[0], PUBLIC_HASHES, "0.1.0", PACKAGES)
        assert "approve-batch" not in command("dataforge", "--help").stdout
        return
    package, report, sums = args
    hashes = {line.split()[0] for line in Path(sums).read_text().splitlines()}
    verify_install(report, hashes, "0.1.1", {package, "dataforge-07"})
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory).resolve()
        os.chdir(tmp)
        if package == "dataforge-07":
            check_core(tmp)
        elif package == "dataforge-07-mcp":
            asyncio.run(check_mcp(tmp))
        else:
            check_dbt(tmp)
        os.chdir(Path(directory).parent)


if __name__ == "__main__":
    main()
