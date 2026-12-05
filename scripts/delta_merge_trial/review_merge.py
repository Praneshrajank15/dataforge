"""Recommend a scoped merge decision from read-only snapshot evidence."""

import argparse
import json
from pathlib import Path


def indexed(rows):
    result = {}
    for row in rows:
        key = row["id"]
        if type(key) is not int or key in result:
            raise ValueError("Rows require distinct integer keys")
        result[key] = row
    return result


def authorized_rows(authority, before, source):
    fields = authority["fields"]
    replace = set(authority["matched_fields"])
    if (
        authority["key"] != "id"
        or fields.get("s") != {"x": "int64", "y": "string"}
        or fields.get("id") != "int64"
        or not (
            (fields.keys() == {"id", "s"} and replace == {"s"})
            or (fields.keys() == {"id", "s", "amount"} and replace == {"amount"})
        )
    ):
        raise ValueError("Unsupported merge authority")
    prior = indexed(before["rows"])
    incoming = indexed(source)
    for key in sorted(prior.keys() | incoming.keys()):
        if key in prior and key in incoming:
            after = {
                field: (incoming[key] if field in replace else prior[key])[field]
                for field in fields
            }
        else:
            after = {**(prior[key] if key in prior else incoming[key])}
        if after["s"] is not None:
            after["s"] = {**after["s"]}
            after["s"].setdefault("y", None)
        yield key, after


def first_difference(snapshot, rows, fields):
    if snapshot["fields"] != fields:
        return {"field": "schema", "expected": fields, "observed": snapshot["fields"]}
    try:
        observed = indexed(snapshot["rows"])
    except (KeyError, ValueError):
        return {"field": "id", "expected": "distinct integer keys", "observed": "invalid keys"}
    if observed.keys() != rows.keys():
        return {"field": "id", "expected": sorted(rows), "observed": sorted(observed)}
    for key, row in rows.items():
        actual = observed[key]
        for name in sorted(row.keys() | actual.keys()):
            if name not in row or name not in actual or row[name] != actual[name]:
                return {
                    "key": key,
                    "field": name,
                    "expected": row.get(name),
                    "observed": actual.get(name),
                }
    return None


def assess(case):
    if not case["before"]["complete"]:
        return {"action": "hold", "needs": "complete-before-readback"}
    if not case["direct"]["complete"]:
        return {"action": "hold", "needs": "complete-direct-readback"}
    authority = case["authority"]
    expected = dict(authorized_rows(authority, case["before"], case["source"]))
    difference = first_difference(case["direct"], expected, authority["fields"])
    if difference is None:
        return {"action": "enable"}
    workaround = case["workaround"]
    if (
        workaround is not None
        and workaround["complete"]
        and first_difference(workaround, expected, authority["fields"]) is None
    ):
        return {"action": "restrict", **difference}
    return {"action": "hold", **difference, "needs": "verified-workaround"}


def main():
    parser = argparse.ArgumentParser(prog="review-merge", description=__doc__)
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args()
    try:
        verdict = assess(json.loads(args.evidence.read_text(encoding="utf-8")))
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as error:
        verdict = {"action": "hold", "needs": "valid-merge-evidence", "detail": str(error)}
    print(json.dumps(verdict))


if __name__ == "__main__":
    main()
