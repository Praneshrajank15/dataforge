"""Unit tests for t_0 table conservation invariants (row, column, and non-null mass)."""

from __future__ import annotations

import pandas as pd

from dataforge.safety import check_table_conservation


def test_legitimate_value_repair_conserves_structure_and_mass() -> None:
    before = pd.DataFrame({"zip": ["36274", "36274"], "city": ["ROANOKE", "ROANOK"]})
    after = pd.DataFrame({"zip": ["36274", "36274"], "city": ["ROANOKE", "ROANOKE"]})
    report = check_table_conservation(before, after)
    assert report.ok is True
    assert report.nulls_introduced == 0
    assert report.violations == ()


def test_zero_row_truncation_hack_is_rejected() -> None:
    before = pd.DataFrame({"zip": ["36274", "36274"], "city": ["ROANOKE", "ROANOK"]})
    after = pd.DataFrame({"zip": pd.Series(dtype="str"), "city": pd.Series(dtype="str")})
    report = check_table_conservation(before, after)
    assert report.ok is False
    assert any("row_count_changed" in v for v in report.violations)


def test_column_deletion_hack_is_rejected() -> None:
    before = pd.DataFrame({"zip": ["36274"], "city": ["ROANOK"]})
    after = pd.DataFrame({"zip": ["36274"]})
    report = check_table_conservation(before, after)
    assert report.ok is False
    assert any("column_schema_changed" in v for v in report.violations)


def test_null_flooding_erasure_is_rejected_by_default() -> None:
    before = pd.DataFrame({"zip": ["36274", "36274"], "city": ["ROANOKE", "ROANOK"]})
    after = pd.DataFrame({"zip": ["36274", "36274"], "city": ["ROANOKE", "NULL"]})
    report = check_table_conservation(before, after)
    assert report.ok is False
    assert report.nulls_introduced == 1
    assert any("null_flooding_detected" in v for v in report.violations)


def test_bounded_null_allowance_respects_budget() -> None:
    before = pd.DataFrame({"a": ["1", "2", "3", "4"]})
    after_one = pd.DataFrame({"a": ["1", "", "3", "4"]})
    after_two = pd.DataFrame({"a": ["1", "", "", "4"]})
    assert check_table_conservation(
        before, after_one, allow_new_nulls=True, max_new_null_fraction=0.25
    ).ok
    refused = check_table_conservation(
        before, after_two, allow_new_nulls=True, max_new_null_fraction=0.25
    )
    assert not refused.ok
    assert any("null_budget_exceeded" in v for v in refused.violations)


def test_enforce_table_conservation_guards_engine_write_path(
    tmp_path: object,
) -> None:
    """Work Package 2 pin (M29): enforce_table_conservation raises ValueError on row/column
    shape mutation and is called on the engine CSV write path."""
    from pathlib import Path

    import pytest

    import dataforge.engine.repair as repair_mod
    from dataforge.engine.repair import _csv_bytes_after_fixes, enforce_table_conservation
    from dataforge.transactions.txn import CellFix

    before = pd.DataFrame({"zip": ["36274", "36274"], "city": ["ROANOKE", "ROANOK"]})
    truncated = pd.DataFrame({"zip": ["36274"], "city": ["ROANOKE"]})
    with pytest.raises(
        ValueError,
        match="Refusing to apply fixes that violate table structural conservation",
    ):
        enforce_table_conservation(before, truncated)

    csv_path = Path(str(tmp_path)) / "c.csv"
    csv_path.write_text("zip,city\n36274,ROANOKE\n36274,ROANOK\n", encoding="utf-8")
    fix = CellFix(
        row=1,
        column="city",
        old_value="ROANOK",
        new_value="ROANOKE",
        detector_id="fd_violation",
    )
    out_bytes = _csv_bytes_after_fixes(csv_path, [fix])
    assert b"ROANOKE" in out_bytes

    # If set_cell_value inside _csv_bytes_after_fixes mutates table shape,
    # enforce_table_conservation in _csv_bytes_after_fixes must refuse before writing bytes.
    mp = pytest.MonkeyPatch()
    try:
        mp.setattr(
            repair_mod,
            "set_cell_value",
            lambda df, _r, _c, _v: df._rows.pop(),
        )
        with pytest.raises(
            ValueError,
            match="Refusing to apply fixes that violate table structural conservation",
        ):
            _csv_bytes_after_fixes(csv_path, [fix])
    finally:
        mp.undo()
