"""Exercise trusted issuer comparisons and their release scope through the CLI."""

import json
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from dataforge.cli import app


def _review(
    directory: Path,
    delivered: str,
    issuer_values: list[str | None],
    *,
    rule: dict[str, Any] | None = None,
    issuer_keys: str | list[str] = "all-source",
    note: str = "old",
    packet_rule: dict[str, Any] | None = None,
) -> dict[str, Any]:
    def artifact(filename: str, revision: str, content: str) -> dict[str, str]:
        raw = content.encode()
        (directory / filename).write_bytes(raw)
        return {
            "url": f"https://example.org/{revision}/{filename}",
            "revision": revision,
            "path": filename,
            "sha256": sha256(raw).hexdigest(),
        }

    parent = artifact("old.csv", "v1", "id,item,note\n1,old,old\n")
    current = artifact("new.csv", "v2", f"id,item,note\n1,{delivered},{note}\n")
    packet = {
        "dataset": "example/products",
        "key": "id",
        "edition": "v2",
        "parent": parent,
        "generated": current,
        "delivered": current,
    }
    if packet_rule is not None:
        packet["field_policies"] = {"item": packet_rule}

    sources = []
    for index, value in enumerate(issuer_values):
        filename = f"issuer-{index}.csv"
        source = artifact(filename, "v2", f"ID,ITEM\n1,{value or ''}\n")
        if value is None:
            (directory / filename).unlink()
        sources.append(
            {
                **source,
                "kind": "keyed-csv",
                "edition": "v2",
                "source_key": "ID",
                "keys": issuer_keys,
                "columns": {"item": "ITEM"},
            }
        )
    lock = {
        "dataset": packet["dataset"],
        "key": "id",
        "parent_sha256": parent["sha256"],
        "sources": sources,
    }
    if rule is not None:
        lock["field_policies"] = {"item": rule}
    packet_path, lock_path = directory / "packet.json", directory / "lock.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    result = CliRunner().invoke(
        app, ["review-release", str(packet_path), "--authority-lock", str(lock_path)]
    )
    report = json.loads(result.output)
    assert result.exit_code == {"release": 0, "hold": 1, "refer": 2}[report["action"]]
    return report


@pytest.mark.parametrize(
    ("axis", "delivered", "issuer", "action", "direction"),
    [
        ("longitude", "-144.796", "144.797", "hold", "west"),
        ("longitude", "144.796", "144.797", "release", "east"),
        ("latitude", "-14.2", "-14.3", "release", "south"),
        ("longitude", "-180", "180", "release", "antimeridian"),
        ("latitude", "-0.0", "+0", "release", "equator"),
        ("longitude", "0", "0.00001", "hold", "prime meridian"),
        ("latitude", "91", "1", "hold", None),
        ("latitude", "1", "90.0000000000000000000000000000001", "refer", "north"),
        ("longitude", "-5", "NaN", "refer", "west"),
    ],
)
def test_signed_decimal_hemispheres(
    tmp_path: Path, axis, delivered, issuer, action, direction
) -> None:
    report = _review(tmp_path, delivered, [issuer], rule={"hemisphere": axis})
    assert report["action"] == action
    item = next(f for f in report["fields"] if f["field"] == "item")
    assert item["hemisphere"]["delivered"] == direction
    assert item["delivered"] == delivered
    assert item["sources"][0]["value"] == issuer


def test_opt_in_normalization_and_scoped_decision(tmp_path: Path) -> None:
    rule = {"trim_ascii_space": True, "ascii_case_insensitive": True}
    report = _review(tmp_path, " BLUE ", ["Blue", "blue "], rule=rule, note="unverified")
    assert report["action"] == "refer"
    assert report["scope"]["locked_claim"] == {"action": "release", "cells": 1}
    fields = {item["field"]: item for item in report["fields"]}
    assert fields["note"]["action"] == "refer"
    assert fields["item"]["action"] == "release"
    assert fields["item"]["delivered"] == " BLUE "
    assert fields["item"]["expected"] == "Blue"
    assert [entry["value"] for entry in fields["item"]["sources"]] == ["Blue", "blue "]


@pytest.mark.parametrize(
    ("delivered", "sources", "rule", "action"),
    [
        ("Ab", ["ab"], {"trim_ascii_space": True}, "hold"),
        (" ab ", ["ab"], {"trim_ascii_space": True}, "release"),
        ("K", ["k"], {"ascii_case_insensitive": True}, "hold"),
        ("\tab", ["ab"], {"trim_ascii_space": True}, "hold"),
        ("Blue", ["blue", "red"], {"ascii_case_insensitive": True}, "refer"),
        ("N/A  ", [""], {"trim_ascii_space": True, "missing_values": ["", "N/A"]}, "refer"),
        ("3", ["3", ""], {"missing_values": [""]}, "refer"),
        ("", ["3"], {"missing_values": [""]}, "hold"),
        ("", [""], {}, "release"),
    ],
)
def test_field_semantics(tmp_path, delivered, sources, rule, action):
    report = _review(tmp_path, delivered, sources, rule=rule)
    assert report["scope"]["locked_claim"]["action"] == report["action"] == action
    assert report["fields"][0]["action"] == action


def test_packet_cannot_relax_comparison(tmp_path: Path) -> None:
    report = _review(tmp_path, "ab", ["Ab"], packet_rule={"ascii_case_insensitive": True})
    assert report["scope"]["locked_claim"]["action"] == report["action"] == "hold"


@pytest.mark.parametrize("keys", [["1"], "all-source"])
def test_incomplete_pins_block_both_verdicts(tmp_path, keys):
    report = _review(tmp_path, "correct", ["correct", None], issuer_keys=keys)
    assert report["scope"]["locked_claim"]["action"] == report["action"] == "refer"
    assert any(finding["code"] == "issuer_unavailable" for finding in report["findings"])
    if keys == ["1"]:
        assert report["fields"][0]["action"] == "refer"


@pytest.mark.parametrize(
    "rule", [{"trim_ascii_space": "false"}, {"missing_values": [None]}, {"ignore": True}]
)
def test_invalid_rule_refers(tmp_path: Path, rule: dict[str, Any]) -> None:
    report = _review(tmp_path, "correct", ["correct"], rule=rule)
    assert report["scope"]["locked_claim"]["action"] == report["action"] == "refer"
    assert any(finding["code"] == "invalid_review_input" for finding in report["findings"])
