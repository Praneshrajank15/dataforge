"""Release decisions through the installed command's Typer entry point."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from dataforge.cli import app


def _artifact(directory: Path, name: str, revision: str, value: str) -> dict[str, str]:
    raw = f"country,settlement_currency\nTR,{value}\n".encode()
    return _csv_artifact(directory, name, revision, raw)


def _csv_artifact(directory: Path, name: str, revision: str, raw: bytes) -> dict[str, str]:
    (directory / name).write_bytes(raw)
    return {
        "url": f"https://example.org/catalog/{revision}/export.csv",
        "revision": revision,
        "path": name,
        "sha256": sha256(raw).hexdigest(),
    }


def _write_packet(directory: Path, candidate_value: str) -> tuple[Path, Path]:
    # GBP is present in the genuine file, but belongs to a different key.
    source = b"jurisdiction,code\nGB,GBP\nTR,TRY\n"
    (directory / "issuer.csv").write_bytes(source)
    edition = {
        "url": "https://example.org/issuer/2026-11/codes.csv",
        "edition": "2026-11",
        "sha256": sha256(source).hexdigest(),
    }
    parent = _artifact(directory, "parent.csv", "a" * 40, "TRL")
    candidate = _artifact(directory, "generated.csv", "b" * 40, candidate_value)
    delivered = _artifact(directory, "delivered.csv", "b" * 40, candidate_value)
    packet = {
        "dataset": "example/catalog",
        "edition": "2026-11",
        "key": "country",
        "parent": parent,
        "generated": candidate,
        "delivered": delivered,
        "evidence": [
            {
                **edition,
                "key": "TR",
                "field": "settlement_currency",
                "value": candidate_value,
                "path": "issuer.csv",
            }
        ],
    }
    lock = {
        "dataset": "example/catalog",
        "key": "country",
        "parent_sha256": parent["sha256"],
        "sources": [
            {
                **edition,
                "kind": "keyed-csv",
                "keys": ["TR"],
                "source_key": "jurisdiction",
                "columns": {"settlement_currency": "code"},
            }
        ],
    }
    packet_path = directory / "packet.json"
    lock_path = directory / "trusted-lock.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    return packet_path, lock_path


def _assert_decision(packet_path: Path, lock_path: Path, action: str, code: int) -> dict[str, Any]:
    result = CliRunner().invoke(
        app, ["review-release", str(packet_path), "--authority-lock", str(lock_path)]
    )
    assert result.exit_code == code, (result.output, result.exception)
    report: dict[str, Any] = json.loads(result.output)
    assert report["action"] == action
    if action != "release":
        assert report["findings"]
    return report


def _compound_packet(directory: Path, rows: bytes, issuer_rows: bytes) -> tuple[Path, Path]:
    header = b"site,bin,fee\n"
    parent = _csv_artifact(directory, "parent.csv", "v1", header + b"a,c,3\na,b|c,2\na|b,c,0\n")
    generated = _csv_artifact(directory, "generated.csv", "v2", header + rows)
    delivered = _csv_artifact(directory, "delivered.csv", "v2", header + rows)
    raw = b"bin_id,site_id,price\n" + issuer_rows
    (directory / "issuer.csv").write_bytes(raw)
    pin = {
        "url": "https://example.org/inventory/v2.csv",
        "edition": "v2",
        "sha256": sha256(raw).hexdigest(),
        "path": "issuer.csv",
    }
    shared = {"dataset": "example/inventory", "key": ["site", "bin"]}
    packet = {
        **shared,
        "edition": "v2",
        "parent": parent,
        "generated": generated,
        "delivered": delivered,
        "evidence": [{**pin, "key": ["a|b", "c"], "field": "fee"}],
    }
    lock = {
        **shared,
        "parent_sha256": parent["sha256"],
        "sources": [
            {
                **pin,
                "kind": "keyed-csv",
                "source_key": ["site_id", "bin_id"],
                "keys": [["a|b", "c"], ["a", "b|c"]],
                "columns": {"fee": "price"},
            }
        ],
    }
    packet_path = directory / "packet.json"
    lock_path = directory / "lock.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    return packet_path, lock_path


@pytest.mark.parametrize(
    ("rows", "action", "code"),
    [
        (b"a|b,c,1\na,b|c,2\na,c,3\n", "release", 0),
        (b"a|b,c,2\na,b|c,2\na,c,3\n", "hold", 1),
        (b"a|b,c,1\na,b|c,2\na,c,4\n", "refer", 2),
    ],
)
def test_review_composite_identity(tmp_path: Path, rows: bytes, action: str, code: int) -> None:
    # The first two pairs would collide if joined by '|'. The third pair has no grant.
    packet, lock = _compound_packet(tmp_path, rows, b"c,a,4\nb|c,a,2\nc,a|b,1\n")
    report = _assert_decision(packet, lock, action, code)
    first = next(field for field in report["fields"] if field["key"] == ["a|b", "c"])
    assert first["sources"][0]["issuer_key"] == ["a|b", "c"]
    assert first["expected"] == "1"
    assert report["scope"]["disputed_cells"] == 1
    assert report["scope"]["required_cells"] == 2
    if action == "refer":
        assert any(
            f["code"] == "unresolved_cell" and f["key"] == ["a", "c"] for f in report["findings"]
        )


@pytest.mark.parametrize("duplicate", ["release", "issuer"])
def test_duplicate_composite_identity_refers(tmp_path: Path, duplicate: str) -> None:
    rows = b"a|b,c,1\na,b|c,2\na,c,3\n"
    issuer_rows = b"c,a|b,1\nb|c,a,2\n"
    if duplicate == "release":
        rows += b"a|b,c,1\n"
    else:
        issuer_rows += b"c,a|b,1\n"
    packet, lock = _compound_packet(tmp_path, rows, issuer_rows)
    report = _assert_decision(packet, lock, "refer", 2)
    assert any("duplicate" in finding["detail"] for finding in report["findings"])


def test_check_all_issuer_keys_without_a_suspect_list(tmp_path: Path) -> None:
    packet, lock = _compound_packet(
        tmp_path, b"a,c,3\na,b|c,2\na|b,c,0\n", b"c,a,3\nb|c,a,2\nc,a|b,1\n"
    )
    trusted = json.loads(lock.read_text(encoding="utf-8"))
    trusted["sources"][0]["keys"] = "all-source"
    lock.write_text(json.dumps(trusted), encoding="utf-8")
    release = json.loads(packet.read_text(encoding="utf-8"))
    release["evidence"] = []
    packet.write_text(json.dumps(release), encoding="utf-8")
    report = _assert_decision(packet, lock, "hold", 1)
    assert report["scope"]["changed_cells"] == 0
    assert report["scope"]["disputed_cells"] == 0
    assert report["scope"]["required_cells"] == 3
    failures = [entry for entry in report["fields"] if entry["action"] == "hold"]
    assert [(entry["key"], entry["delivered"], entry["expected"]) for entry in failures] == [
        (["a|b", "c"], "0", "1")
    ]


def test_all_source_finds_a_missing_issuer_key(tmp_path: Path) -> None:
    packet, lock = _compound_packet(
        tmp_path, b"a,c,3\na,b|c,2\na|b,c,1\n", b"c,a,3\nb|c,a,2\nc,a|b,1\nz,x,9\n"
    )
    trusted = json.loads(lock.read_text(encoding="utf-8"))
    trusted["sources"][0]["keys"] = "all-source"
    lock.write_text(json.dumps(trusted), encoding="utf-8")
    report = _assert_decision(packet, lock, "hold", 1)
    absent = next(entry for entry in report["fields"] if entry["key"] == ["x", "z"])
    assert (absent["action"], absent["delivered"], absent["expected"]) == ("hold", None, "9")


@pytest.mark.parametrize(
    ("currency", "action", "code"), [("GBP", "hold", 1), ("TRY", "release", 0)]
)
def test_checks_currency_inside_pinned_source(
    tmp_path: Path, currency: str, action: str, code: int
) -> None:
    packet_path, lock_path = _write_packet(tmp_path, currency)
    _assert_decision(packet_path, lock_path, action, code)


def test_missing_issuer_evidence_refers(tmp_path: Path) -> None:
    packet_path, lock_path = _write_packet(tmp_path, "TRY")
    (tmp_path / "issuer.csv").unlink()
    _assert_decision(packet_path, lock_path, "refer", 2)


def test_failed_delivery_then_retry(tmp_path: Path) -> None:
    packet_path, lock_path = _write_packet(tmp_path, "TRY")
    packet = json.loads(packet_path.read_text(encoding="utf-8"))
    packet["delivered"] = _artifact(tmp_path, "delivered.csv", "a" * 40, "TRL")
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    _assert_decision(packet_path, lock_path, "hold", 1)

    packet["delivered"] = _artifact(tmp_path, "delivered.csv", "b" * 40, "TRY")
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    _assert_decision(packet_path, lock_path, "release", 0)
