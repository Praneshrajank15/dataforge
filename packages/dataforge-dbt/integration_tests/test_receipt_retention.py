"""Independent hook receipts when the relation and UTC second are identical."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from importlib import import_module

from dataforge_dbt.dispatch import DispatchRequest, dispatch


def test_same_second_export_hooks_keep_both_receipts(tmp_path, monkeypatch):
    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 1, tzinfo=UTC)

    monkeypatch.setattr(import_module("dataforge_dbt.dispatch"), "datetime", FrozenClock)
    export = tmp_path / "invoices.csv"
    snapshot = b"id,net,gross\n1,100,120\n2,110,130\n3,101,121\n"
    export.write_bytes(snapshot)
    request = DispatchRequest(
        relation="main.invoices", column="net", mode="apply", input_csv=export, target_path=tmp_path
    )
    assert isinstance(dispatch(request), list)
    directory = tmp_path / "dataforge_txns"
    (first,) = directory.glob("*.jsonl")
    before = first.read_bytes()
    assert isinstance(dispatch(replace(request, column="gross")), list)
    receipts = [json.loads(path.read_bytes()) for path in directory.glob("*.jsonl")]
    assert first.read_bytes() == before
    assert export.read_bytes() == snapshot
    assert len(receipts) == 2 and {r["column"] for r in receipts} == {"net", "gross"}
    assert len({r["created_at"] for r in receipts}) == 1
    for receipt in receipts:
        assert receipt["requested_mode"] == receipt["mode"] == "apply"
        assert receipt["outcome"] == "export_inspected"
        assert receipt["inspected_target"] == str(export.resolve())
        assert receipt["apply_receipt"] is None
