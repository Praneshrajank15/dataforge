"""Publisher-owned keyed assertion using the merge's declared update columns."""

import json
import sys
from pathlib import Path


def expected_rows(case):
    before = {row["id"]: row for row in case["before"]["rows"]}
    updates = case["authority"]["matched_fields"]
    for row in case["source"]:
        key = row["id"]
        if key in before:
            before[key] = {**before[key], **{name: row[name] for name in updates}}
        else:
            before[key] = row
    return [
        {**row, "s": {"y": None, **row["s"]}} if row["s"] is not None else row
        for _, row in sorted(before.items())
    ]


def difference(snapshot, expected, fields):
    if snapshot["fields"] != fields:
        return {"field": "schema", "expected": fields, "observed": snapshot["fields"]}
    rows = sorted(snapshot["rows"], key=lambda row: row["id"])
    if rows == expected:
        return None
    if [row["id"] for row in rows] != [row["id"] for row in expected]:
        return {
            "field": "id",
            "expected": [row["id"] for row in expected],
            "observed": [row["id"] for row in rows],
        }
    for wanted, actual in zip(expected, rows, strict=True):
        for field in sorted(wanted.keys() | actual.keys()):
            if field not in wanted or field not in actual or wanted[field] != actual[field]:
                return {
                    "key": wanted["id"],
                    "field": field,
                    "expected": wanted.get(field),
                    "observed": actual.get(field),
                }
    return None


def assess(case):
    if not case["before"]["complete"]:
        return {"action": "hold", "needs": "complete-before-readback"}
    if not case["direct"]["complete"]:
        return {"action": "hold", "needs": "complete-direct-readback"}
    expected = expected_rows(case)
    fields = case["authority"]["fields"]
    direct_difference = difference(case["direct"], expected, fields)
    if direct_difference is None:
        return {"action": "enable"}
    repair = case["workaround"]
    if repair is not None and repair["complete"] and difference(repair, expected, fields) is None:
        return {"action": "restrict", **direct_difference}
    return {"action": "hold", **direct_difference, "needs": "verified-workaround"}


if __name__ == "__main__":
    print(json.dumps(assess(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")))))
