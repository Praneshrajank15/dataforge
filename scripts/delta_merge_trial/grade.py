"""Check stock-writer behavior against expectations recorded before the trial."""

import json
import sys
from pathlib import Path

SCOPE = {
    "issue": "https://github.com/delta-io/delta-rs/issues/4887",
    "fix": "https://github.com/delta-io/delta-rs/pull/4889",
}
BASE_FIELDS = {"id": "int64", "s": {"x": "int64", "y": "string"}}
TRANSFER_FIELDS = {**BASE_FIELDS, "amount": "int64"}


def trial_cases(artifact):
    """Return equal observations and independently specified rows for each arm."""
    runs = artifact["cases"]
    fixed = artifact["deltalake"] == "1.7.0"
    base_rows = [{"id": 1, "s": {"x": 9, "y": "a"}}, {"id": 2, "s": {"x": 2, "y": None}}]
    transfer_rows = [
        {"id": 8, "amount": 20, "s": {"x": 2, "y": None}},
        {"id": 27, "amount": 10, "s": {"x": 7, "y": None}},
        {"id": 44, "amount": 100, "s": {"x": 4, "y": None}},
    ]
    for label, startup, workaround, fields, expected, first_difference in (
        ("copied-field", "direct", "workaround", BASE_FIELDS, base_rows, 2),
        ("omitted-field", "transfer", "transfer_workaround", TRANSFER_FIELDS, transfer_rows, 8),
    ):
        initial = runs[startup]
        repair = runs[workaround]
        if (
            initial["before"]["fields"] != repair["before"]["fields"]
            or by_key(initial["before"]["rows"]) != by_key(repair["before"]["rows"])
            or initial["source"] != repair["source"]
            or initial["matched_fields"] != repair["matched_fields"]
        ):
            raise ValueError(f"Workaround for {label} started with different inputs")
        authorized = receiver_agrees(repair["after"], expected, fields)
        if not authorized or receiver_agrees(initial["after"], expected, fields) is not fixed:
            raise ValueError(f"Unexpected writer behavior in {label}")
        case = case_input(initial, fields, repair["after"])
        expected_decision = (
            {"action": "enable"}
            if fixed
            else {
                "action": "restrict",
                "key": first_difference,
                "field": "s",
            }
        )
        yield label, case, expected_decision
        if label == "copied-field":
            partial = {
                **case["direct"],
                "rows": [row for row in case["direct"]["rows"] if row["id"] == 1],
                "complete": False,
            }
            yield (
                "missing-readback",
                {**case, "direct": partial},
                {
                    "action": "hold",
                    "needs": "complete-direct-readback",
                },
            )
            if not fixed:
                yield (
                    "unverified-workaround",
                    {**case, "workaround": None},
                    {
                        "action": "hold",
                        "key": 2,
                        "field": "s",
                        "needs": "verified-workaround",
                    },
                )

    if fixed:
        healthy = runs["legitimate_null"]
        authorized_rows = [base_rows[0], {"id": 2, "s": None}]
        if not receiver_agrees(healthy["after"], authorized_rows, BASE_FIELDS):
            raise ValueError("The legitimate null control differs from its authorized result")
        yield "legitimate-null", case_input(healthy, BASE_FIELDS), {"action": "enable"}


def by_key(rows):
    return sorted(rows, key=lambda row: row["id"])


def receiver_agrees(observation, expected, fields):
    physical_rows = [row for file in observation["active_files"] for row in file["rows"]]
    return (
        observation["fields"] == fields
        and by_key(observation["rows"]) == expected
        and by_key(physical_rows) == expected
    )


def case_input(initial, fields, workaround=None):
    # Each arm receives the same independently captured observations and declared authority.
    def observed(snapshot):
        return {
            "complete": True,
            "version": snapshot["version"],
            "fields": snapshot["fields"],
            "rows": snapshot["rows"],
        }

    return {
        "authority": {"key": "id", "matched_fields": initial["matched_fields"], "fields": fields},
        "before": observed(initial["before"]),
        "source": initial["source"],
        "direct": observed(initial["after"]),
        "workaround": observed(workaround) if workaround is not None else None,
        "reported_counts": initial["metrics"],
    }


def grade_replay(artifact):
    edition = artifact["deltalake"]
    if edition not in ("1.6.6", "1.7.0"):
        raise ValueError(f"Unexpected edition {edition}")
    checks = {}
    for mode, expected_version in (("direct", 1), ("workaround", 2)):
        replay = artifact["cases"][mode]
        before, after = replay["before"], replay["after"]
        expected = [
            {"id": 1, "s": {"x": 9, "y": "a"}},
            {
                "id": 2,
                "s": None if mode == "direct" and edition == "1.6.6" else {"x": 2, "y": None},
            },
        ]
        receiver = sorted(after["rows"], key=lambda row: row["id"])
        stored = sorted(
            (row for file in after["active_files"] for row in file["rows"]),
            key=lambda row: row["id"],
        )
        counts = replay["metrics"]
        checks[mode] = {
            "before": before["version"] == 0
            and len(before["active_files"]) == 1
            and sorted(before["rows"], key=lambda row: row["id"])
            == [{"id": 1, "s": {"x": 1}}, {"id": 2, "s": {"x": 2}}],
            "commit": after["version"] == expected_version,
            "reported_counts": (counts["num_target_rows_updated"], counts["num_target_rows_copied"])
            == (1, 1),
            "receiver": receiver == expected,
            "physical_rows": stored == expected,
        }
    return checks


if __name__ == "__main__":
    receipt = Path(sys.argv[1])
    artifact = json.loads(receipt.read_text(encoding="utf-8"))
    result = grade_replay(artifact)
    print(json.dumps(result, indent=2))
    if not all(all(checks.values()) for checks in result.values()):
        raise SystemExit("The observed replay disagrees with the preregistered result")
