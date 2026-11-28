"""Exercise the offline HTML report through the public release-review command."""

from __future__ import annotations

import json
from hashlib import sha256
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

from typer.testing import CliRunner

from dataforge.cli import app


class _Document(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__()
        self.tags: list[str] = []
        self.ids: list[str] = []
        self.links: list[str] = []
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag)
        for name, value in attrs:
            if name == "href" and value is not None:
                self.links.append(value)
            if name == "id" and value is not None:
                self.ids.append(value)


def _packet(folder: Path, conflicting: int) -> tuple[Path, Path]:
    def file(name: str, text: str, revision: str) -> dict[str, str]:
        data = text.encode("utf-8")
        (folder / name).write_bytes(data)
        return {
            "path": name,
            "url": f"https://example.org/{name}",
            "sha256": sha256(data).hexdigest(),
            "revision": revision,
        }

    keys = [str(number) for number in range(1, 119)]
    rows = "id,rate,note\n" + "".join(f"{key},10,old\n" for key in keys)
    new_rows = "id,rate,note\n" + "".join(
        f"{key},{'  <sample> &  ' if index < conflicting else '10'},{'new' if index == 0 else 'old'}\n"
        for index, key in enumerate(keys)
    )
    issuer = file("issuer.csv", "id,rate\n" + "".join(f"{key},10\n" for key in keys), "v1")
    parent = file("parent.csv", rows, "prior revision")
    shared = {"dataset": "rates <project>", "key": "id"}
    packet = {
        **shared,
        "edition": "edition A",
        "parent": parent,
        "generated": file("generated.csv", new_rows, "release revision"),
        "delivered": file("download.csv", new_rows, "release revision"),
    }
    lock = {
        **shared,
        "parent_sha256": parent["sha256"],
        "field_policies": {"rate": {"trim_ascii_space": True}},
        "sources": [
            {
                **issuer,
                "edition": "dated <issuer>",
                "kind": "keyed-csv",
                "source_key": "id",
                "keys": keys,
                "columns": {"rate": "rate"},
            }
        ],
    }
    packet_path, lock_path = folder / "packet.json", folder / "lock.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    return packet_path, lock_path


def _render(packet: Path, lock: Path, expected_code: int) -> str:
    result = CliRunner().invoke(
        app, ["review-release", str(packet), "--authority-lock", str(lock), "--format", "html"]
    )
    assert result.exit_code == expected_code, (result.output, result.exception)
    return result.output


def test_grouped_fields_link_to_exact_evidence_and_shared_receipt(tmp_path: Path) -> None:
    packet, lock = _packet(tmp_path, 5)
    html = _render(packet, lock, 1)
    doc = _Document(html)
    assert {"html", "head", "body", "main", "nav", "summary", "details"} <= set(doc.tags)
    assert set(doc.tags).isdisjoint({"script", "iframe", "img", "sample", "project", "issuer"})
    assert len(set(doc.ids)) == len(doc.ids)
    assert all(link[1:] in doc.ids for link in doc.links if link.startswith("#"))
    assert len([link for link in doc.links if link.startswith("#field-")]) == 6
    assert len([anchor for anchor in doc.ids if anchor.startswith("field-")]) == 119
    assert doc.links.count("https://example.org/issuer.csv") == 1
    assert html.count("Release cell differs from issuer record.") == 1
    assert "Show 5 affected entries" in html
    assert "Verified cells (113)" in html
    assert "5 conflicting, 1 unresolved, 113 verified" in html
    assert "Reviewed <b>119</b> cell coordinates" in html
    assert "<b>235</b> unchanged cells" in html
    assert "Release edition edition A" in html
    assert "<dt>Issuer edition</dt>" in html
    assert sha256(lock.read_bytes()).hexdigest() in html
    for text in [
        '"  <sample> &  "',
        '"dated <issuer>"',
        '"release revision"',
        '"trim_ascii_space"',
    ]:
        assert text in unescape(html)


def test_locked_claim_can_pass_while_download_requires_referral(tmp_path: Path) -> None:
    packet, lock = _packet(tmp_path, 0)
    html = _render(packet, lock, 2)
    assert 'class="refer">Refer for evidence</h1>' in html
    assert '<b>Locked claim</b> · <strong class="action release">Release</strong>' in html
    assert "118 cells in the authority lock" in html
    assert "1 unresolved, 118 verified" in html


def test_invalid_sources_yield_readable_evidence_referrals(tmp_path: Path) -> None:
    packet, lock = _packet(tmp_path, 0)
    inputs = json.loads(lock.read_bytes())
    for url in ["file:///example", "https://u:p@example.org/private", {"invalid": "object"}]:
        inputs["sources"][0]["url"] = url
        lock.write_text(json.dumps(inputs), encoding="utf-8")
        html = _render(packet, lock, 2)
        assert "Refer for evidence" in html
        assert "private" not in html and "file:///" not in html
        assert all(link.startswith(("#", "https://example.org/")) for link in _Document(html).links)


def test_unreadable_packet_shows_unknown_coverage(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    html = _render(missing, missing, 2)
    assert "Refer for evidence" in html
    assert "Review coverage unavailable." in html
    assert "0 verified cells" not in html
