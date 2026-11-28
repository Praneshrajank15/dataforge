import hashlib
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dataforge.cli import app


@pytest.mark.parametrize(
    ("count", "digest_kind", "convention", "action"),
    [
        (3, "raw", "raw", "match"),
        (3, "blob", "raw", "mismatch"),
        (3, "blob", "git-blob", "match"),
        (4, "blob", "git-blob", "mismatch"),
        (None, "md5", "raw", "match"),
        (3, "unknown", "raw", "refer"),
        (4, "unknown", "raw", "mismatch"),
        (3, None, "raw", "match"),
        (None, None, "raw", "refer"),
        (True, None, "raw", "refer"),
    ],
)
def test_identity_verdict(tmp_path: Path, count, digest_kind, convention, action) -> None:
    content = b"abc"
    resource = {"name": "example", "path": "data.csv"}
    if count is not None:
        resource["bytes"] = count
    digests = {
        "raw": "sha1:" + hashlib.sha1(content, usedforsecurity=False).hexdigest(),
        "blob": "sha1:" + hashlib.sha1(b"blob 3\0abc", usedforsecurity=False).hexdigest(),
        "md5": hashlib.md5(content, usedforsecurity=False).hexdigest(),
        "unknown": "unknown:abc",
    }
    if digest_kind:
        resource["hash"] = digests[digest_kind]
    descriptor = tmp_path / "package.json"
    descriptor.write_text(json.dumps({"resources": [resource]}), encoding="utf-8")
    download = tmp_path / "download.csv"
    download.write_bytes(content)
    result = CliRunner().invoke(
        app,
        [
            "release",
            "verify-resource",
            str(descriptor),
            "example",
            str(download),
            "--hash-convention",
            convention,
        ],
    )
    assert result.exit_code == {"match": 0, "mismatch": 1, "refer": 2}[action], result.exception
    report = json.loads(result.stdout)
    assert report["action"] == action
    assert report["descriptor_sha256"] == hashlib.sha256(descriptor.read_bytes()).hexdigest()
    assert report["delivered_sha256"] == hashlib.sha256(content).hexdigest()


def test_ambiguous_resource_refers(tmp_path: Path) -> None:
    file = tmp_path / "file"
    file.write_text('{"resources":[{"name":"x"},{"name":"x"}]}', encoding="utf-8")
    result = CliRunner().invoke(app, ["release", "verify-resource", str(file), "x", str(file)])
    assert result.exit_code == 2
    assert "exactly once" in json.loads(result.stdout)["detail"]
