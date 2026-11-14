"""Pins the warehouse write-budget boundary: what is enforced, and what is not.

``PRODUCT.md`` §8 says "No surface may create parallel write semantics", and
``dataforge/stores/duckdb.py`` names one place the warehouse backend falls short of the
file backend. An audit on 2026-09-12 found the *description* of that shortfall was wider
than the shortfall itself, which is its own kind of inaccuracy: read literally, the old
comment implied the warehouse path had no volume gate at all.

Both halves are pinned here because a named gap that nothing tests is a gap that drifts.

**Enforced.** The single-batch disposition, including ``confirm_high_volume``.
``stores/repair.py`` evaluates it with the caller's ``SafetyContext`` and plans only
``disposition.applied``, so an over-budget batch is held before any SQL exists.

**Not enforced.** Cumulative exposure across runs, and for a *structural* reason rather
than a missing threshold: ``cumulative_exposure_for`` counts cells from
``transaction.fixes``, and the warehouse transaction records ``fixes=[]`` because the
changed cells live in ``patch_plan``. Any future fix has to teach the counter to read a
patch plan; raising or lowering a budget cannot help. If someone does that work, the
``test_cumulative_counting_is_structurally_impossible_today`` test below should fail, which
is the point of writing it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dataforge.repairers.base import ProposedFix
from dataforge.safety import SafetyContext
from dataforge.safety.cumulative import HIGH_VOLUME_CELL_BUDGET, cumulative_exposure_for
from dataforge.safety.disposition import evaluate_batch_disposition
from dataforge.transactions.txn import CellFix

_OVER_BUDGET = HIGH_VOLUME_CELL_BUDGET + 50


def _fixes(count: int) -> list[ProposedFix]:
    """Build ``count`` deterministic single-cell fixes on distinct rows."""
    return [
        ProposedFix(
            fix=CellFix(
                row=index,
                column="city",
                old_value="bostonn",
                new_value="boston",
                detector_id="fd_violation",
            ),
            reason="declared functional dependency",
            confidence=1.0,
            provenance="deterministic",
        )
        for index in range(count)
    ]


class TestSingleBatchVolumeIsEnforced:
    """The half that holds, on the shared derivation the warehouse path calls."""

    def test_over_budget_batch_is_escalated_without_confirmation(self) -> None:
        disposition = evaluate_batch_disposition(
            _fixes(_OVER_BUDGET), SafetyContext(confirm_escalations=False)
        )
        assert disposition.verdict.value == "escalate"
        assert len(disposition.applied) == 0
        assert len(disposition.held) == _OVER_BUDGET
        assert "confirm_high_volume" in disposition.required_confirm_flags

    def test_over_budget_batch_applies_with_confirmation(self) -> None:
        """The flag is the documented escape, and it must actually work."""
        disposition = evaluate_batch_disposition(
            _fixes(_OVER_BUDGET), SafetyContext(confirm_escalations=True)
        )
        assert disposition.verdict.value == "allow"
        assert len(disposition.applied) == _OVER_BUDGET

    def test_under_budget_batch_needs_no_confirmation(self) -> None:
        disposition = evaluate_batch_disposition(
            _fixes(HIGH_VOLUME_CELL_BUDGET - 50), SafetyContext(confirm_escalations=False)
        )
        assert disposition.verdict.value == "allow"
        assert len(disposition.held) == 0


class TestCumulativeExposureGap:
    """Cross-run cumulative exposure on the DuckDB warehouse backend."""

    def test_warehouse_transaction_records_per_cell_fixes(self) -> None:
        """DuckDBStore records per-cell fixes on RepairTransaction and enforces cumulative exposure."""
        source = Path("dataforge/stores/duckdb.py").read_text(encoding="utf-8")
        assert "fixes=[]" not in source
        assert "table_store_write_permitted(" in source

    def test_cumulative_counting_tracks_applied_warehouse_batches_and_revert(
        self, tmp_path: Path
    ) -> None:
        """Applying warehouse batches accumulates exposure until HIGH_VOLUME_CELL_BUDGET, and revert restores it."""
        duckdb = pytest.importorskip("duckdb")
        from dataforge.detectors.base import Schema
        from dataforge.stores.base import TableStoreError
        from dataforge.stores.duckdb import DuckDBStore
        from dataforge.transactions.log import find_transaction_log, load_transaction

        db_path = tmp_path / "warehouse.duckdb"
        with duckdb.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE items(id INTEGER, state VARCHAR, city VARCHAR)")
            values = ", ".join(f"({i}, 'MA', 'bostonn')" for i in range(1, 130))
            conn.execute(f"INSERT INTO items VALUES {values}")

        store = DuckDBStore(
            database_path=db_path,
            relation="items",
            row_identity_columns=("id",),
        )
        schema = Schema(columns={"id": "int", "state": "str", "city": "str"})

        batch_1 = _fixes(60)
        plan_1 = store.build_patch_plan(batch_1, schema=schema, safety_verdict="allow")
        receipt_1 = store.apply_patch_plan(plan_1, state_root=tmp_path)

        exposure_after_1 = cumulative_exposure_for(tmp_path / "items")
        assert exposure_after_1.cells_written == 60
        assert exposure_after_1.transactions_counted == 1

        batch_2 = [
            ProposedFix(
                fix=CellFix(
                    row=60 + idx,
                    column="city",
                    old_value="bostonn",
                    new_value="boston",
                    detector_id="fd_violation",
                ),
                reason="declared functional dependency",
                confidence=1.0,
                provenance="deterministic",
            )
            for idx in range(50)
        ]
        plan_2 = store.build_patch_plan(batch_2, schema=schema, safety_verdict="allow")
        with pytest.raises(TableStoreError, match="NO_CUMULATIVE_HIGH_VOLUME_AUTO_APPLY"):
            store.apply_patch_plan(
                plan_2,
                state_root=tmp_path,
                batch_context=SafetyContext(confirm_escalations=False),
            )

        # Confirming escalations permits the cumulative overrun.
        receipt_2 = store.apply_patch_plan(
            plan_2,
            state_root=tmp_path,
            batch_context=SafetyContext(confirm_escalations=True),
        )
        assert cumulative_exposure_for(tmp_path / "items").cells_written == 110

        # Reverting receipt_2 returns its 50 cells to the budget.
        log_2 = find_transaction_log(receipt_2.txn_id, search_root=tmp_path)
        store.revert_transaction(load_transaction(log_2), log_path=log_2)
        assert cumulative_exposure_for(tmp_path / "items").cells_written == 60
        assert receipt_1.ok is True

    def test_budget_constant_is_shared_not_redeclared(self) -> None:
        """Both surfaces must read one budget, or they cannot be compared at all."""
        assert HIGH_VOLUME_CELL_BUDGET == 100


@pytest.mark.parametrize("confirmed", [False, True])
def test_disposition_is_the_single_derivation_point(confirmed: bool) -> None:
    """The warehouse path must not re-implement the volume rule locally.

    ``PRODUCT.md`` §1.4 records that a reimplemented measurement reproduces the defect the
    vetted path exists to avoid. The same applies to a gate: ``stores/repair.py`` must reach
    this decision through ``evaluate_batch_disposition``, not a local length check.
    """
    source = Path("dataforge/stores/repair.py").read_text(encoding="utf-8")
    assert "evaluate_batch_disposition(" in source
    assert "HIGH_VOLUME_CELL_BUDGET" not in source, (
        "the warehouse path appears to compare against the budget directly; it must inherit "
        "the decision from the shared disposition instead"
    )
    disposition = evaluate_batch_disposition(
        _fixes(_OVER_BUDGET), SafetyContext(confirm_escalations=confirmed)
    )
    assert (disposition.verdict.value == "allow") is confirmed
