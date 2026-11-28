"""Check exact CSV column and value matching through the offline release review."""

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from dataforge.release.country_codes_review import review_release


def _review(
    table: bytes,
    issuer: bytes,
    *,
    field: str = "name",
    source_field: str = "description",
    key: str | list[str] = "id",
    source_key: str | list[str] = "code",
    identity: str | list[str] = "1",
) -> dict:
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "table.csv").write_bytes(table)
        (root / "issuer.csv").write_bytes(issuer)
        artifact = {
            "path": "table.csv",
            "sha256": hashlib.sha256(table).hexdigest(),
            "url": "https://example.org/table.csv",
            "revision": "r1",
        }
        pin = {
            "sha256": hashlib.sha256(issuer).hexdigest(),
            "url": "https://example.org/issuer.csv",
            "edition": "v1",
        }
        dataset = {"dataset": "example/reference", "key": key}
        packet = {
            **dataset,
            "edition": "v1",
            "parent": artifact,
            "generated": artifact,
            "delivered": artifact,
            "evidence": [{**pin, "key": identity, "field": field, "path": "issuer.csv"}],
        }
        source = {
            **pin,
            "kind": "keyed-csv",
            "source_key": source_key,
            "keys": [identity],
            "columns": {field: source_field},
        }
        lock = {**dataset, "parent_sha256": artifact["sha256"], "sources": [source]}
        packet_path, lock_path = root / "packet.json", root / "lock.json"
        packet_path.write_text(json.dumps(packet), encoding="utf-8")
        lock_path.write_text(json.dumps(lock), encoding="utf-8")
        return review_release(packet_path, lock_path)


class TestReleaseCsvHeaders(TestCase):
    def test_unrelated_padded_header_does_not_block_claim(self):
        result = _review(b"id,name, note \n1,Blue,unused\n", b"code,description\n1,Blue\n")
        self.assertEqual(result["action"], "release", result["findings"])
        self.assertEqual([field["field"] for field in result["fields"]], ["name"])

    def test_exact_padded_field_key_and_values(self):
        for key, source_key, identity in [
            (" id ", " code ", " 1 "),
            ([" id ", "part"], [" code ", "segment"], [" 1 ", "A"]),
        ]:
            with self.subTest(key=key):
                result = _review(
                    b" id ,part,name, name \n 1 ,A,other, Blue \n1,A,other,wrong\n",
                    b" code ,segment,description, description \n 1 ,A,other, Blue \n1,A,other,wrong\n",
                    key=key,
                    source_key=source_key,
                    identity=identity,
                    field=" name ",
                    source_field=" description ",
                )
                self.assertEqual(result["action"], "release", result["findings"])
                (field,) = result["fields"]
                self.assertEqual(field["field"], " name ")
                self.assertEqual(field["key"], identity)
                self.assertEqual(field["delivered"], " Blue ")
                self.assertEqual(field["expected"], " Blue ")
                self.assertEqual(field["sources"][0]["issuer_field"], " description ")
                self.assertEqual(result["scope"]["disputed_cells"], 1)

    def test_padding_in_cell_value_still_matters(self):
        result = _review(b"id,name\n1, Blue \n", b"code,description\n1,Blue\n")
        self.assertEqual(result["action"], "hold", result["findings"])
        self.assertEqual(result["fields"][0]["status"], "mismatch")

    def test_blank_or_duplicate_header_still_fails(self):
        for invalid in [b"", b"  ", b"name"]:
            with self.subTest(invalid=invalid):
                result = _review(
                    b"id,name," + invalid + b"\n1,Blue,unused\n", b"code,description\n1,Blue\n"
                )
                self.assertEqual(result["action"], "refer", result["findings"])
                rejected = {
                    f["role"] for f in result["findings"] if f["code"] == "invalid_artifact"
                }
                self.assertEqual(rejected, {"parent", "generated", "delivered"})
