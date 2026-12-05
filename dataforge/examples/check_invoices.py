"""A standalone, standard-library receiver check for the invoice walkthrough.

Run with BEFORE.csv RECEIVER.csv and optionally --after-correction.
The owner authorized exactly invoice 004's amount to change from 100 to 90.
"""

from __future__ import annotations

import argparse
import csv
from pathlib import Path


def read_invoices(path: Path) -> tuple[tuple[str, ...], dict[str, dict[str, str]]]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        header = tuple(next(reader, ()))
        if not {"invoice_id", "amount"}.issubset(header) or len(header) != len(set(header)):
            raise ValueError("Expected unique columns including invoice_id and amount.")
        records = {}
        for values in reader:
            row = dict(zip(header, values, strict=True))
            key = row["invoice_id"]
            if not key or key in records:
                raise ValueError(f"Invalid or duplicate invoice ID {key!r}.")
            records[key] = row
    return header, records


def matches_delivery(before: Path, receiver: Path, *, corrected: bool) -> bool:
    header, expected = read_invoices(before)
    if "004" not in expected or expected["004"]["amount"] != "100":
        raise ValueError("The baseline does not match the owner's correction for invoice 004.")
    if corrected:
        expected["004"]["amount"] = "90"
    return (header, expected) == read_invoices(receiver)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("receiver", type=Path)
    parser.add_argument("--after-correction", action="store_true")
    args = parser.parse_args()
    matched = matches_delivery(args.before, args.receiver, corrected=args.after_correction)
    print("matches expected invoices" if matched else "receiver differs from expected invoices")
    raise SystemExit(0 if matched else 1)


if __name__ == "__main__":
    main()
