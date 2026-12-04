"""Exercise a plain installation's deterministic repair and undo through CLI or stdio."""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from importlib import resources
from importlib.util import find_spec
from pathlib import Path


def executable(name: str) -> str:
    path = shutil.which(name, path=str(Path(sys.executable).parent))
    if path is None:
        raise RuntimeError(f"Missing installed executable: {name}")
    return path


def check_preview(result: dict, target: Path, original: bytes) -> None:
    assert result["policy_name"] == "deterministic", result
    assert result["floor_fix_count"] == 1 and result["agent_fix_count"] == 0, result
    assert result["applied"] is False and result["txn_id"] is None, result
    assert target.read_bytes() == original
    assert not list((target.parent / ".dataforge" / "transactions").glob("*.jsonl"))
    assert not list((target.parent / ".dataforge" / "snapshots").glob("*.bin"))


def check_applied(result: dict, target: Path, original: bytes) -> str:
    assert result["policy_name"] == "deterministic" and result["applied"] is True, result
    with target.open(encoding="utf-8", newline="") as source:
        expected = [["id", "state", "city"], *[[str(i), "MA", "boston"] for i in range(1, 11)]]
        assert list(csv.reader(source)) == expected
    assert result["source_sha256"] == hashlib.sha256(original).hexdigest()
    assert result["post_sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()
    txn_id = result["txn_id"]
    assert isinstance(txn_id, str) and txn_id
    state = target.parent / ".dataforge"
    journal = state / "transactions" / f"{txn_id}.jsonl"
    assert list(journal.parent.glob("*.jsonl")) == [journal]
    assert journal_events(journal) == ["created", "applied"]
    snapshot = state / "snapshots" / f"{txn_id}.bin"
    assert list(snapshot.parent.glob("*.bin")) == [snapshot]
    assert snapshot.read_bytes() == original
    if os.name == "posix":
        for path in (snapshot, journal):
            mode = stat.S_IMODE(path.stat().st_mode)
            assert mode == 0o600, (path.name, oct(mode))
    return txn_id


def journal_events(journal: Path) -> list[str]:
    return [json.loads(line)["event_type"] for line in journal.read_text("utf-8").splitlines()]


def check_cli(target: Path, schema: Path, original: bytes) -> str:
    def run(*args: str) -> dict:
        result = subprocess.run(
            [executable("dataforge"), *args, "--json"],
            cwd=target.parent,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
        return json.loads(result.stdout)

    args = ("repair", str(target), "--schema", str(schema), "--agent", "--policy", "deterministic")
    check_preview(run(*args, "--dry-run"), target, original)
    txn_id = check_applied(run(*args, "--apply"), target, original)
    assert run("revert", txn_id, "--search-root", str(target.parent))["ok"] is True
    return txn_id


async def check_mcp(target: Path, schema: Path, original: bytes) -> str:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=executable("dataforge-mcp"),
        args=["serve", "--allowed-root", str(target.parent), "--enable-apply"],
        cwd=str(target.parent),
    )
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        names = {tool.name for tool in (await session.list_tools()).tools}
        assert {"dataforge_agent_repair", "dataforge_revert"} <= names, names

        async def call(name: str, **arguments: str) -> dict:
            result = await session.call_tool(name, arguments)
            assert not result.isError, result.content
            if result.structuredContent is not None:
                return result.structuredContent
            return json.loads(result.content[0].text)

        args = {"path": str(target), "schema_path": str(schema), "policy": "deterministic"}
        tool = "dataforge_agent_repair"
        check_preview(await call(tool, mode="dry_run", **args), target, original)
        txn_id = check_applied(await call(tool, mode="apply", **args), target, original)
        assert (await call("dataforge_revert", txn_id=txn_id))["restored"] is True
        return txn_id


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("interface", choices=("cli", "mcp"))
    interface = parser.parse_args().interface
    print(
        f"Installed {interface}, tenacity present: {find_spec('tenacity') is not None}", flush=True
    )
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        target = root / "premised_fd_10rows.csv"
        schema = root / "premised_fd_10rows.schema.yaml"
        fixtures = resources.files("dataforge").joinpath("fixtures")
        for path in (target, schema):
            path.write_bytes(fixtures.joinpath(path.name).read_bytes())
        original = target.read_bytes()
        assert b"10,MA,bostonn" in original
        if interface == "cli":
            txn_id = check_cli(target, schema, original)
        else:
            txn_id = asyncio.run(check_mcp(target, schema, original))
        assert target.read_bytes() == original
        journal = root / ".dataforge" / "transactions" / f"{txn_id}.jsonl"
        assert journal_events(journal) == ["created", "applied", "reverted"]
        print(f"{interface}: ten rows checked, one journal and snapshot, original bytes restored")


if __name__ == "__main__":
    main()
