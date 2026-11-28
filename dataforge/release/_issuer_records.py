"""Read exact issuer records used by the offline reference file review."""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree as ET


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON property {key!r}")
        result[key] = value
    return result


def json_object(data: bytes) -> dict[str, Any]:
    result = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique)
    if not isinstance(result, dict):
        raise ValueError("expected a JSON object")
    return result


def nonblank(value: object, label: str) -> str:
    """Return literal CSV names and keys, including significant surrounding whitespace."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"invalid or missing {label}")
    return value


def nonempty(value: object, label: str) -> str:
    text = nonblank(value, label)
    if text.strip() != text:
        raise ValueError(f"invalid or missing {label}")
    return text


def string_map(
    value: object, label: str, validate: Callable[[object, str], str] = nonempty
) -> dict[str, str]:
    if not isinstance(value, dict) or not value:
        raise ValueError(f"expected a nonempty {label} mapping")
    return {validate(k, label): validate(v, label) for k, v in value.items()}


RowKey = tuple[str, ...]


@dataclass(frozen=True)
class KeySpec:
    columns: tuple[str, ...]
    scalar: bool

    @classmethod
    def from_json(cls, value: object) -> KeySpec:
        if isinstance(value, str):
            return cls((nonblank(value, "key column"),), True)
        if not isinstance(value, list) or not value:
            raise ValueError("expected a key column name or nonempty array of key columns")
        columns = tuple(nonblank(column, "key column") for column in value)
        if len(set(columns)) != len(columns):
            raise ValueError("duplicate column in key declaration")
        return cls(columns, False)

    def identity(self, value: object) -> RowKey:
        if self.scalar:
            return (nonblank(value, "key value"),)
        if not isinstance(value, list) or len(value) != len(self.columns):
            raise ValueError("key value must be an array matching the declared key columns")
        return tuple(nonblank(part, "key component") for part in value)

    def as_json(self, identity: RowKey) -> str | list[str]:
        return identity[0] if self.scalar else list(identity)


def keyed_rows(
    data: bytes, key: KeySpec, *, alpha2: bool = False
) -> tuple[list[str], dict[RowKey, dict[str, str]]]:
    reader = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    columns = next(reader, [])
    if not set(key.columns).issubset(columns) or len(set(columns)) != len(columns):
        raise ValueError(f"missing primary key {key.columns!r} or duplicate CSV columns")
    for column in columns:
        nonblank(column, "CSV column name")
    indices = [columns.index(column) for column in key.columns]
    rows = {}
    for line in reader:
        if len(line) != len(columns):
            raise ValueError(f"wrong CSV record width at line {reader.line_num}")
        identity = tuple(nonblank(line[index], "CSV key") for index in indices)
        if identity in rows or (alpha2 and not re.fullmatch(r"[A-Z]{2}", identity[0])):
            raise ValueError(f"duplicate or malformed CSV key {identity!r}")
        rows[identity] = dict(zip(columns, line, strict=True))
    if not rows:
        raise ValueError("empty CSV table")
    return columns, rows


ISO_COLUMNS = {
    "ISO4217-currency_country_name": "CtryNm",
    "ISO4217-currency_name": "CcyNm",
    "ISO4217-currency_alphabetic_code": "Ccy",
    "ISO4217-currency_numeric_code": "CcyNbr",
    "ISO4217-currency_minor_unit": "CcyMnrUnts",
}


def _iso4217(data: bytes, edition: str) -> Callable[[str, str], dict[str, str]]:
    if date.fromisoformat(edition).isoformat() != edition:
        raise ValueError("expected ISO 4217 publication date")
    root = ET.fromstring(data)
    if root.tag != "ISO_4217" or root.get("Pblshd") != edition:
        raise ValueError("ISO 4217 document or publication date disagrees with lock")
    by_name: dict[str, list[ET.Element]] = {}
    for record in root.findall("./CcyTbl/CcyNtry"):
        by_name.setdefault(record.findtext("CtryNm", ""), []).append(record)

    def lookup(key: str, name: str) -> dict[str, str]:
        entries = by_name.get(name, [])
        if len(entries) != 1 or not re.fullmatch(r"[A-Z]{2}", key):
            raise ValueError(f"expected a unique ISO 4217 currency entry for {key} / {name}")
        record = entries[0]
        values = {}
        for tag in ISO_COLUMNS.values():
            elements = record.findall(tag)
            if len(elements) > 1:
                raise ValueError(f"repeated {tag} in ISO 4217 entry {name}")
            if elements:
                values[tag] = nonempty(elements[0].text, tag)
        if values.get("CcyNm") == "No universal currency":
            for tag in ("Ccy", "CcyNbr", "CcyMnrUnts"):
                values.setdefault(tag, "")
        return values

    return lookup


def _wikidata(data: bytes, edition: str, url: str) -> Callable[[str, str], dict[str, str]]:
    entities = json_object(data)["entities"]
    link = urlsplit(url)
    revision = parse_qs(link.query).get("revision", [])
    if link.hostname not in {"www.wikidata.org", "wikidata.org"} or len(revision) != 1:
        raise ValueError("expected a revision-pinned Wikidata entity URL")

    def lookup(key: str, entity_id: str) -> dict[str, str]:
        if not re.fullmatch(r"Q[1-9][0-9]*", entity_id) or not re.fullmatch(r"[A-Z]{2}", key):
            raise ValueError("malformed Wikidata entity or ISO 3166 key")
        entity = entities[entity_id]
        if (
            link.path != f"/wiki/Special:EntityData/{entity_id}.json"
            or entity["type"] != "item"
            or entity["id"] != entity_id
            or str(entity["lastrevid"]) != revision[0]
            or datetime.fromisoformat(entity["modified"]).date().isoformat() != edition
        ):
            raise ValueError("Wikidata entity, revision or edition disagrees with lock")
        statements = entity["claims"].get("P297", [])
        ranked = [s for s in statements if s["rank"] == "preferred"] or [
            s for s in statements if s["rank"] == "normal"
        ]
        values = set()
        for statement in ranked:
            snak = statement["mainsnak"]
            if (
                statement.get("qualifiers")
                or snak["property"] != "P297"
                or snak["snaktype"] != "value"
                or snak["datavalue"]["type"] != "string"
            ):
                raise ValueError("qualified or indeterminate P297 statement")
            values.add(nonempty(snak["datavalue"]["value"], "P297 value"))
        if values != {key}:
            raise ValueError(f"{entity_id} has no unique active P297 binding to {key}")
        return {"id": f"https://www.wikidata.org/wiki/{entity_id}"}

    return lookup


def source_scope(
    source: dict[str, Any], dataset_key: KeySpec
) -> tuple[KeySpec, dict[RowKey, RowKey] | None, dict[str, str]]:
    kind = source["kind"]
    columns = string_map(source.get("columns"), "columns", nonblank)
    if kind == "keyed-csv":
        keys = source.get("keys")
        issuer_key = KeySpec.from_json(source.get("source_key"))
        if len(issuer_key.columns) != len(dataset_key.columns):
            raise ValueError("issuer and dataset keys must have the same number of components")
        if keys == "all-source":
            return issuer_key, None, columns
        if not isinstance(keys, list) or not keys:
            raise ValueError("keyed-csv source requires a nonempty keys list or 'all-source'")
        identities = [dataset_key.identity(key) for key in keys]
        if len(set(identities)) != len(identities):
            raise ValueError("duplicate key in source scope")
        return issuer_key, {key: key for key in identities}, columns
    allowed = {"iso4217": ISO_COLUMNS, "wikidata-p297": {"wikidata_id": "id"}}
    if kind not in allowed or any(allowed[kind].get(k) != v for k, v in columns.items()):
        raise ValueError("unsupported source kind or column mapping")
    if not dataset_key.scalar:
        raise ValueError("country issuer adapters require a scalar country key")
    bindings = string_map(source.get("bindings"), "bindings")
    if len(set(bindings.values())) != len(bindings):
        raise ValueError("duplicate issuer identity binding")
    return dataset_key, {(key,): (identity,) for key, identity in bindings.items()}, columns


def read_source(
    source: dict[str, Any], data: bytes, source_key: KeySpec, bindings: dict[RowKey, RowKey] | None
) -> tuple[dict[RowKey, RowKey], Callable[[RowKey, RowKey], dict[str, str]]]:
    kind = source["kind"]
    if kind == "iso4217":
        assert bindings is not None
        currency = _iso4217(data, source["edition"])
        return bindings, lambda key, identity: currency(key[0], identity[0])
    if kind == "wikidata-p297":
        assert bindings is not None
        entity = _wikidata(data, source["edition"], source["url"])
        return bindings, lambda key, identity: entity(key[0], identity[0])
    columns, rows = keyed_rows(data, source_key)
    if not set(source["columns"].values()).issubset(columns):
        raise ValueError("issuer CSV lacks a locked source column")

    def lookup(key: RowKey, identity: RowKey) -> dict[str, str]:
        row = rows[identity]
        edition_column = source.get("edition_column")
        if edition_column is not None and row[edition_column] != source["edition"]:
            raise ValueError(f"issuer CSV edition disagrees with lock for {key}")
        return row

    if bindings is None:
        bindings = {key: key for key in rows}
    return bindings, lookup
