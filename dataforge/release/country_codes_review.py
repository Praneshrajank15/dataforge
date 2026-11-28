"""Offline review of a proposed reference-file release against an independent issuer lock.

A release decision covers every cell changed since the pinned parent, and every
key and field selected by the operator's lock or disputed in the packet. Other
unchanged cells inherit the baseline without an assertion of issuer accuracy.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from xml.etree.ElementTree import ParseError

from dataforge.release._issuer_records import (
    KeySpec,
    RowKey,
    json_object,
    keyed_rows,
    nonblank,
    nonempty,
    read_source,
    source_scope,
)

Json = dict[str, Any]
Cell = tuple[RowKey, str]
INPUT_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, csv.Error, ParseError)
COUNTRY_CODES = "datasets/country-codes"
COUNTRY_KEY = "ISO3166-1-Alpha-2"
ROLES = ("parent", "generated", "delivered")
EXIT_CODES = {"release": 0, "hold": 1, "refer": 2}


def _read(path: Path) -> bytes:
    # These adapters are for small reference files. Stream a bounded amount even if
    # the file grows after opening; never open a pipe or device referenced by a packet.
    if not path.is_file():
        raise ValueError(f"missing regular file {path.name!r}")
    limit = 8 * 1024 * 1024
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("reference file exceeds 8 MiB")
    return data


def _local(base: Path, value: object) -> Path:
    relative = Path(nonempty(value, "relative artifact path"))
    path = (base / relative).resolve()
    if relative.anchor or not path.is_relative_to(base.resolve()):
        raise ValueError("artifact path must stay within its manifest directory")
    return path


def _digest(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("missing or malformed SHA-256")
    return value


def _url(value: object) -> str:
    url = nonempty(value, "artifact URL")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("expected an HTTPS URL without embedded credentials")
    return url


def _signature(source: Json) -> tuple[str, str, str]:
    return (
        _url(source.get("url")),
        nonempty(source.get("edition"), "edition"),
        _digest(source.get("sha256")),
    )


def _verified(path: Path, digest: str) -> bytes:
    data = _read(path)
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"SHA-256 disagrees with bytes of {path.name!r}")
    return data


def _decision(actions: set[str]) -> str:
    return "hold" if "hold" in actions else "refer" if "refer" in actions else "release"


_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


@dataclass(frozen=True)
class _FieldPolicy:
    trim_ascii_space: bool = False
    ascii_case_insensitive: bool = False
    missing_values: tuple[str, ...] = ()
    hemisphere: str | None = None

    def normalize(self, raw: str) -> str:
        value = raw.strip(" ") if self.trim_ascii_space else raw
        return value.translate(_ASCII_LOWER) if self.ascii_case_insensitive else value

    def comparison_value(self, raw: str | None) -> str | None:
        if raw is None:
            return None
        value = self.normalize(raw)
        if value in self.missing_values:
            return None
        if self.hemisphere is None:
            return value
        # Compare signed decimal degrees directly, preserving precision near 0 and the limits.
        if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?", value):
            return None
        try:
            coordinate = Decimal(value)
        except InvalidOperation:
            return None
        latitude = self.hemisphere == "latitude"
        limit = 90 if latitude else 180
        if coordinate.copy_abs() > limit:
            return None
        if not coordinate:
            return "equator" if latitude else "prime meridian"
        if not latitude and coordinate.copy_abs() == 180:
            return "antimeridian"
        if latitude:
            return "north" if coordinate > 0 else "south"
        return "east" if coordinate > 0 else "west"


_LITERAL = _FieldPolicy()


def _field_policies(lock: Json, required: Counter[Cell]) -> dict[str, _FieldPolicy]:
    entries = lock.get("field_policies", {})
    if not isinstance(entries, dict):
        raise ValueError("field_policies must map locked field names to rules")
    columns = {column for _, column in required}
    policies = {}
    for column, rule in entries.items():
        if column not in columns or not isinstance(rule, dict):
            raise ValueError(f"invalid comparison policy for locked field {column!r}")
        if rule.keys() - {
            "trim_ascii_space",
            "ascii_case_insensitive",
            "missing_values",
            "hemisphere",
        }:
            raise ValueError(f"unknown comparison option for {column!r}")
        trim = rule.get("trim_ascii_space", False)
        fold = rule.get("ascii_case_insensitive", False)
        markers = rule.get("missing_values", [])
        axis = rule.get("hemisphere")
        if "hemisphere" in rule and axis not in ("latitude", "longitude"):
            raise ValueError(f"hemisphere for {column!r} must name latitude or longitude")
        if not isinstance(trim, bool) or not isinstance(fold, bool):
            raise ValueError(f"comparison flags for {column!r} must be booleans")
        if not isinstance(markers, list) or not all(isinstance(v, str) for v in markers):
            raise ValueError(f"missing_values for {column!r} must be an array of strings")
        policy = _FieldPolicy(trim, fold)
        policies[column] = _FieldPolicy(
            trim, fold, tuple(policy.normalize(v) for v in markers), axis
        )
    return policies


@dataclass
class _Review:
    artifacts: Json = field(default_factory=dict)
    findings: list[Json] = field(default_factory=list)
    fields: list[Json] = field(default_factory=list)
    scope: Json = field(
        default_factory=lambda: {
            "coverage": "Changed cells, locked issuer requirements and packet disputes. Other "
            "unchanged cells inherit the pinned parent without independent issuer verification."
        }
    )

    def finding(self, action: str, code: str, detail: str, **context: Any) -> None:
        self.findings.append({"action": action, "code": code, "detail": detail, **context})

    def result(self) -> Json:
        actions = {item["action"] for item in self.findings}
        self.scope.setdefault("locked_claim", {"action": "refer", "cells": 0})
        return {
            "action": _decision(actions),
            "artifacts": self.artifacts,
            "scope": self.scope,
            "fields": self.fields,
            "findings": self.findings,
        }


@dataclass
class _Table:
    columns: list[str]
    rows: dict[RowKey, dict[str, str]]

    def value(self, cell: Cell) -> str | None:
        key, column = cell
        return self.rows.get(key, {}).get(column)


def _tables(
    packet: Json, base: Path, key: KeySpec, dataset: str, review: _Review
) -> dict[str, _Table]:
    tables = {}
    for role in ROLES:
        try:
            descriptor = packet[role]
            digest = _digest(descriptor.get("sha256"))
            url = _url(descriptor.get("url"))
            data = _verified(_local(base, descriptor.get("path")), digest)
            revision = descriptor.get("revision")
            review.artifacts[role] = {"sha256": digest, "url": url, "revision": revision}
            if role != "delivered" or revision is not None:
                nonempty(revision, f"{role} revision")
            location = urlsplit(url)
            if location.hostname == "raw.githubusercontent.com":
                pieces = location.path.strip("/").split("/")
                if (
                    len(pieces) > 3
                    and re.fullmatch(r"[0-9a-f]{40}", pieces[2])
                    and revision is not None
                    and revision != pieces[2]
                ):
                    raise ValueError(f"{role} revision disagrees with pinned download URL")
            columns, rows = keyed_rows(data, key, alpha2=dataset == COUNTRY_CODES)
            tables[role] = _Table(columns, rows)
        except INPUT_ERRORS as exc:
            review.finding("refer", "invalid_artifact", str(exc), role=role)
    generated = review.artifacts.get("generated")
    delivered = review.artifacts.get("delivered")
    if generated and delivered:
        if generated["sha256"] != delivered["sha256"]:
            review.finding(
                "hold", "delivery_mismatch", "Downloaded bytes differ from generated bytes."
            )
        if delivered["revision"] is not None and delivered["revision"] != generated["revision"]:
            review.finding(
                "hold", "delivery_revision_mismatch", "Download names a different revision."
            )
    return tables


def _changes(tables: dict[str, _Table], key_spec: KeySpec, review: _Review) -> set[Cell]:
    parent = tables["parent"]
    changed = set()
    for role in ("generated", "delivered"):
        candidate = tables[role]
        if parent.columns != candidate.columns:
            review.finding(
                "refer", "schema_changed", "Column layout differs from the parent.", role=role
            )
        if parent.rows.keys() != candidate.rows.keys():
            review.finding(
                "refer",
                "row_keys_changed",
                "Row membership differs from the parent.",
                role=role,
                added=[
                    key_spec.as_json(k) for k in sorted(candidate.rows.keys() - parent.rows.keys())
                ],
                removed=[
                    key_spec.as_json(k) for k in sorted(parent.rows.keys() - candidate.rows.keys())
                ],
            )
        columns = set(parent.columns) | set(candidate.columns)
        for key in parent.rows.keys() | candidate.rows.keys():
            for column in columns:
                cell = key, column
                if parent.value(cell) != candidate.value(cell):
                    changed.add(cell)
    return changed


def _observations(
    packet: Json, key_spec: KeySpec, review: _Review
) -> tuple[set[Cell], dict[tuple[str, str, str], set[str]]]:
    disputes: set[Cell] = set()
    locations: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    evidence = packet.get("evidence", [])
    if not isinstance(evidence, list):
        raise ValueError("packet evidence must be an array")
    for observation in evidence:
        try:
            cell = (
                key_spec.identity(observation["key"]),
                nonblank(observation["field"], "field"),
            )
            disputes.add(cell)
            signature = _signature(observation)
            locations[signature].add(nonempty(observation["path"], "evidence path"))
        except INPUT_ERRORS as exc:
            review.finding("refer", "invalid_observation", str(exc))
    return disputes, locations


def _expectations(
    lock: Json,
    key_spec: KeySpec,
    lock_dir: Path,
    packet_dir: Path,
    locations: dict[tuple[str, str, str], set[str]],
    review: _Review,
) -> tuple[Counter[Cell], dict[Cell, list[Json]]]:
    required: Counter[Cell] = Counter()
    records: dict[Cell, list[Json]] = defaultdict(list)
    sources = lock.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ValueError("authority lock requires at least one issuer source")
    trusted = set()
    for source in sources:
        try:
            signature = _signature(source)
            trusted.add(signature)
            url, edition, digest = signature
            issuer_key, bindings, columns = source_scope(source, key_spec)
            if bindings is not None:
                required.update((key, column) for key in bindings for column in columns)
            paths = {_local(packet_dir, name) for name in locations.get(signature, set())}
            if source.get("path") is not None:
                paths.add(_local(lock_dir, source["path"]))
            if not paths:
                raise ValueError("issuer bytes unavailable for locked URL, edition and SHA-256")
            # Every advertised copy must match. Parse a single checked byte sequence.
            for path in sorted(paths):
                data = _verified(path, digest)
            resolved, lookup = read_source(source, data, issuer_key, bindings)
            if bindings is None:
                required.update((key, column) for key in resolved for column in columns)
            for key, identity in resolved.items():
                try:
                    raw = lookup(key, identity)
                    for column, raw_column in columns.items():
                        records[key, column].append(
                            {
                                "value": raw[raw_column],
                                "issuer_key": issuer_key.as_json(identity),
                                "issuer_field": raw_column,
                                "url": url,
                                "edition": edition,
                                "sha256": digest,
                            }
                        )
                except INPUT_ERRORS as exc:
                    review.finding(
                        "refer",
                        "issuer_record_unresolved",
                        str(exc),
                        key=key_spec.as_json(key),
                        url=url,
                    )
        except INPUT_ERRORS as exc:
            review.finding(
                "refer",
                "issuer_unavailable",
                str(exc),
                url=source.get("url") if isinstance(source, dict) else None,
            )
    for url, edition, digest in sorted(locations.keys() - trusted):
        review.finding(
            "refer",
            "untrusted_evidence",
            "No independent lock matches the observation.",
            url=url,
            edition=edition,
            sha256=digest,
        )
    return required, records


def _check_cells(
    tables: dict[str, _Table],
    key_spec: KeySpec,
    changed: set[Cell],
    required: Counter[Cell],
    disputes: set[Cell],
    records: dict[Cell, list[Json]],
    policies: dict[str, _FieldPolicy],
    locked_actions: set[str],
    review: _Review,
) -> None:
    cells = changed | required.keys() | disputes
    for cell in sorted(cells):
        row_key, column = cell
        key = key_spec.as_json(row_key)
        basis = records.get(cell, [])
        policy = policies.get(column, _LITERAL)
        expectations = {policy.comparison_value(source["value"]) for source in basis}
        values = {role: tables[role].value(cell) for role in ROLES}
        detail = None
        if not basis or len(basis) < required[cell]:
            detail = "No verified issuer record for every locked source of this cell."
        elif None in expectations:
            detail = (
                "The issuer has no usable signed coordinate for the locked hemisphere check."
                if policy.hemisphere
                else "A locked issuer marks this value as missing."
            )
        elif len(expectations) > 1:
            detail = "Conflicting issuer records."
        expected = None
        if detail:
            status = "unresolved"
            action = "refer"
            review.finding("refer", "unresolved_cell", detail, key=key, field=column)
        else:
            expected = basis[0]["value"]
            if all(
                policy.comparison_value(values[r]) in expectations
                for r in ("generated", "delivered")
            ):
                status, action = "verified", "release"
            else:
                status, action = "mismatch", "hold"
                review.finding(
                    "hold",
                    "issuer_mismatch",
                    "Release cell differs from issuer record.",
                    key=key,
                    field=column,
                )
        if cell in required:
            locked_actions.add(action)
        review.fields.append(
            {
                "key": key,
                "field": column,
                "status": status,
                "action": action,
                **values,
                "expected": expected,
                "sources": basis,
                **(
                    {
                        "hemisphere": {
                            "axis": policy.hemisphere,
                            "delivered": policy.comparison_value(values["delivered"]),
                            "issuer": sorted(v for v in expectations if v is not None),
                        }
                    }
                    if policy.hemisphere
                    else {}
                ),
            }
        )
    delivered = tables["delivered"]
    review.scope.update(
        locked_claim={
            "action": _decision(locked_actions) if required else "refer",
            "cells": len(required),
        },
        changed_cells=len(changed),
        required_cells=len(required),
        disputed_cells=len(disputes),
        reviewed_cells=len(cells),
        verified_cells=sum(row["status"] == "verified" for row in review.fields),
        unchecked_unchanged_cells=len(delivered.rows) * len(delivered.columns)
        - sum(delivered.value(cell) is not None for cell in cells),
    )


def review_release(packet_path: Path, authority_lock_path: Path | None = None) -> Json:
    """Inspect local captured bytes. The caller supplies a separately trusted scope and issuer pins."""
    review = _Review()
    try:
        packet_path = Path(packet_path)
        packet = json_object(_read(packet_path))
        if authority_lock_path is None:
            raise ValueError("a separately trusted authority lock is required")
        lock_path = Path(authority_lock_path)
        data = _read(lock_path)
        review.scope["authority_lock_sha256"] = hashlib.sha256(data).hexdigest()
        lock = json_object(data)
        dataset = nonempty(lock.get("dataset"), "locked dataset")
        key = KeySpec.from_json(lock.get("key"))
        review.scope["edition"] = nonempty(packet.get("edition"), "packet edition")
        if packet.get("dataset", COUNTRY_CODES) != dataset or packet.get("key") != lock["key"]:
            raise ValueError("packet dataset or key disagrees with authority lock")
        if dataset == COUNTRY_CODES and lock["key"] != COUNTRY_KEY:
            raise ValueError("country-codes requires the ISO 3166-1 alpha-2 key")
        review.scope.update(
            dataset=dataset, key=lock["key"], parent_sha256=lock.get("parent_sha256")
        )
        tables = _tables(packet, packet_path.parent, key, dataset, review)
        parent = review.artifacts.get("parent", {})
        if _digest(lock.get("parent_sha256")) != parent.get("sha256"):
            review.finding(
                "refer", "baseline_mismatch", "Parent bytes differ from the locked baseline."
            )
        disputes, locations = _observations(packet, key, review)
        required, records = _expectations(
            lock, key, lock_path.parent, packet_path.parent, locations, review
        )
        policies = _field_policies(lock, required)
        if policies:
            review.scope["field_policies"] = lock["field_policies"]
        if len(tables) == len(ROLES):
            # Manifest, byte identity and issuer acquisition findings also constrain the
            # narrow claim. An unrelated changed cell only constrains the whole file.
            locked_actions = {finding["action"] for finding in review.findings}
            changed = _changes(tables, key, review)
            _check_cells(
                tables, key, changed, required, disputes, records, policies, locked_actions, review
            )
    except INPUT_ERRORS as exc:
        review.finding("refer", "invalid_review_input", str(exc))
    return review.result()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packet", type=Path)
    parser.add_argument(
        "--authority-lock", type=Path, help="separately trusted issuer and scope pins"
    )
    args = parser.parse_args(argv)
    result = review_release(args.packet, args.authority_lock)
    print(json.dumps(result, indent=2))
    return EXIT_CODES[result["action"]]


if __name__ == "__main__":
    raise SystemExit(main())
