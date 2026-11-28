"""Check one delivered file against identity assertions in a Data Package descriptor."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any, Literal

from dataforge.release._issuer_records import json_object

HashConvention = Literal["raw", "git-blob"]
_ALGORITHMS = {"md5": 32, "sha1": 40, "sha256": 64, "sha512": 128}


def verify_resource(
    descriptor: Path, name: str, delivered: Path, convention: HashConvention = "raw"
) -> dict[str, Any]:
    """Verify the selected resource's declared size and digest, keeping each assertion visible."""
    checks: list[dict[str, Any]] = []
    report: dict[str, Any] = {
        "resource": name,
        "scope": "Identity assertions for this single file. Data values are outside this check.",
        "hash_convention": convention,
        "checks": checks,
    }
    try:
        if not descriptor.is_file() or not delivered.is_file():
            raise ValueError("A regular descriptor and a regular downloaded file are required.")
        with descriptor.open("rb") as stream:
            limit = 8 * 1024 * 1024
            raw = stream.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("Descriptor exceeds the 8 MiB limit.")
        report["descriptor_sha256"] = hashlib.sha256(raw).hexdigest()
        package = json_object(raw)
        resources = package.get("resources", [package])
        if not isinstance(resources, list):
            raise ValueError("Expected an array of resources.")
        matches = [r for r in resources if isinstance(r, dict) and r.get("name") == name]
        if len(matches) != 1:
            raise ValueError("The descriptor must name the requested resource exactly once.")
        resource = matches[0]
        path = resource.get("path")
        if not isinstance(path, str) or not path.strip() or "data" in resource:
            raise ValueError("The resource must identify a single file.")
        report["declared_path"] = path
        if convention not in ("raw", "git-blob"):
            raise ValueError("Unknown digest convention.")

        sha256 = hashlib.sha256()
        digester = None
        git_digest = None
        declared = resource.get("hash")
        if "hash" in resource:
            algorithm, _, expected = str(declared).rpartition(":")
            algorithm = algorithm or "md5"
            if (
                not isinstance(declared, str)
                or declared.startswith(":")
                or algorithm not in _ALGORITHMS
                or not re.fullmatch(rf"[0-9a-fA-F]{{{_ALGORITHMS.get(algorithm, 0)}}}", expected)
                or (convention == "git-blob" and algorithm not in ("sha1", "sha256"))
            ):
                checks.append({"field": "hash", "status": "unresolved", "declared": declared})
            else:
                digester = hashlib.new(algorithm, usedforsecurity=False)
                if algorithm in ("sha1", "sha256"):
                    git_digest = hashlib.new(algorithm, usedforsecurity=False)

        with delivered.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            if git_digest is not None:
                git_digest.update(f"blob {size}\0".encode("ascii"))
            observed = 0
            while block := stream.read(65536):
                observed += len(block)
                sha256.update(block)
                if digester is not None:
                    digester.update(block)
                if git_digest is not None:
                    git_digest.update(block)
        if size != observed:
            raise ValueError("The downloaded file changed length while it was being read.")
        report.update(observed_bytes=observed, delivered_sha256=sha256.hexdigest())
        if "bytes" in resource:
            count = resource["bytes"]
            status = "unresolved"
            if type(count) is int and count >= 0:
                status = "match" if count == observed else "mismatch"
            checks.append(
                {"field": "bytes", "declared": count, "observed": observed, "status": status}
            )
        if digester is not None:
            actual = digester.hexdigest()
            if git_digest is not None:
                report["git_blob_digest"] = git_digest.hexdigest()
                if convention == "git-blob":
                    actual = git_digest.hexdigest()
            checks.append(
                {
                    "field": "hash",
                    "algorithm": algorithm,
                    "declared": expected,
                    "observed": actual,
                    "status": "match" if expected.lower() == actual else "mismatch",
                }
            )
        if not checks:
            raise ValueError("The resource declares neither byte count nor digest.")
    except (OSError, ValueError) as exc:
        report["detail"] = str(exc)
        report["action"] = "refer"
        return report
    statuses = {check["status"] for check in checks}
    report["action"] = (
        "mismatch" if "mismatch" in statuses else "refer" if "unresolved" in statuses else "match"
    )
    return report
