"""Check stock-writer behavior against expectations recorded before the trial."""

import json
import sys
from pathlib import Path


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
