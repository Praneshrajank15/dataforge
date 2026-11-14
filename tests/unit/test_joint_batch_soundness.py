"""Incremental acceptance must equal joint acceptance against the PRE-batch table.

Measured at commit 57e58bc on a 2-row FD group (rows 1 and 3: zip 60601 -> chicago):

* ``differential_verify(df, [evacuate row 1's zip, rewrite row 3's city])`` REJECTS;
* ``verify_and_apply`` with the same two external fixes APPLIED both as ``proven``;
* ``VerifiedActionExecutor`` accepted both when proposed on consecutive turns.

The sequential paths verified each step against a working copy that already contained the
earlier step, so the first edit shrank the group and the second edit saw a "singleton". The
invariant pinned here is the class, not the instance: whatever the incremental paths accept
must be accepted by the verifier as one batch against the table they started from.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dataforge.agent.executor import VerifiedActionExecutor
from dataforge.agent.tool_actions import Fix
from dataforge.detectors.base import (
    AcceptedValues,
    FunctionalDependency,
    RegexConstraint,
    Schema,
)
from dataforge.engine.repair import (
    ExternalFix,
    RepairAttempt,
    VerifyAndApplyRequest,
    _jointly_sound_subset,
    verify_and_apply,
)
from dataforge.repairers.base import ProposedFix
from dataforge.safety import SafetyContext
from dataforge.table import cell_value, read_csv, set_cell_value
from dataforge.transactions.txn import CellFix
from dataforge.verifier import SMTVerifier, VerificationVerdict
from dataforge.verifier.differential import differential_verify

CSV = (
    "id,city,state,zip,score\n"
    "1,springfield,il,62701,10.0\n"
    "2,chicago,il,60601,20.0\n"
    "3,peoria,il,61602,30.0\n"
    "4,chicago,il,60601,40.0\n"
    "5,springfield,il,62701,50.0\n"
)
SCHEMA = Schema(
    columns={"id": "str", "city": "str", "state": "str", "zip": "str", "score": "float"},
    functional_dependencies=(FunctionalDependency(determinant=("zip",), dependent="city"),),
    accepted_values=(AcceptedValues(column="city", values=("springfield", "chicago", "peoria")),),
    regex_constraints=(RegexConstraint(column="zip", pattern=r"^\d{5}$"),),
)


@pytest.fixture()
def table_path(tmp_path: Path) -> Path:
    path = tmp_path / "t.csv"
    path.write_text(CSV, encoding="utf-8")
    return path


def _pf(row: int, column: str, old: str, new: str, provenance: str = "external") -> ProposedFix:
    return ProposedFix(
        fix=CellFix(row=row, column=column, old_value=old, new_value=new, detector_id="t"),
        reason="test",
        confidence=1.0,
        provenance=provenance,  # type: ignore[arg-type]
    )


def test_the_batch_verifier_rejects_the_evacuation_attack(table_path: Path) -> None:
    """Precondition: the joint verdict this file holds the incremental paths to."""
    df = read_csv(table_path)
    result = differential_verify(
        df,
        [_pf(1, "zip", "60601", "99999"), _pf(3, "city", "chicago", "peoria")],
        SCHEMA,
    )
    assert result.verdict == VerificationVerdict.REJECT


def test_determinant_only_evacuation_of_multi_row_fd_group_rejected(table_path: Path) -> None:
    """Rewriting every determinant in a multi-row FD group dissolves the group without a witness."""
    df = read_csv(table_path)
    result = differential_verify(
        df,
        [_pf(1, "zip", "60601", "99999"), _pf(3, "zip", "60601", "88888")],
        SCHEMA,
    )
    assert result.verdict == VerificationVerdict.REJECT
    assert result.primary_verdict == VerificationVerdict.REJECT
    assert result.secondary_verdict == VerificationVerdict.REJECT


def test_verify_and_apply_holds_the_dependent_rewrite(table_path: Path) -> None:
    before = table_path.read_bytes()
    result = verify_and_apply(
        VerifyAndApplyRequest(
            source_path=table_path,
            fixes=[
                ExternalFix(row=1, column="zip", new_value="99999"),
                ExternalFix(row=3, column="city", new_value="peoria"),
            ],
            schema=SCHEMA,
            mode="apply",
            confirm_escalations=True,
        )
    )
    applied = {(f.row, f.column) for f in result.fixes}
    assert (3, "city") not in applied
    # The locally valid evacuation alone is still admitted; only the unit that cannot join
    # the jointly sound set is held.
    assert applied == {(1, "zip")}
    after = read_csv(table_path)
    assert cell_value(after, 3, "city") == "chicago"
    assert table_path.read_bytes() != before  # the admissible edit was applied
    suggested = {(s.row, s.column): s for s in result.receipt.suggested_fixes}
    assert (3, "city") in suggested
    assert suggested[(3, "city")].review_reason == "verifier_rejected"


def test_verify_and_apply_unchanged_when_the_batch_is_jointly_sound(table_path: Path) -> None:
    """Preservation: an independent, jointly valid batch is applied exactly as before."""
    result = verify_and_apply(
        VerifyAndApplyRequest(
            source_path=table_path,
            fixes=[
                ExternalFix(row=0, column="score", new_value="11.0"),
                ExternalFix(row=2, column="score", new_value="31.0"),
            ],
            schema=SCHEMA,
            mode="dry_run",
            confirm_escalations=True,
        )
    )
    assert {(f.row, f.column) for f in result.fixes} == {(0, "score"), (2, "score")}


def test_agent_cannot_walk_the_group_one_turn_at_a_time(table_path: Path) -> None:
    df = read_csv(table_path)
    executor = VerifiedActionExecutor(
        df,
        SCHEMA,
        provenance="external",
        safety_context=SafetyContext(confirm_escalations=True),
    )
    first = executor.execute(
        Fix(action_type="FIX", row=1, column="zip", new_value="99999", justification="t")
    )
    second = executor.execute(
        Fix(action_type="FIX", row=3, column="city", new_value="peoria", justification="t")
    )
    assert first.accepted is True
    assert second.accepted is False
    assert "episode-cumulative" in second.feedback
    assert cell_value(df, 3, "city") == "chicago"
    assert [f.fix.column for f in executor.staged_fixes] == ["zip"]


def test_agent_independent_turns_still_accepted(table_path: Path) -> None:
    df = read_csv(table_path)
    executor = VerifiedActionExecutor(
        df,
        SCHEMA,
        provenance="external",
        safety_context=SafetyContext(confirm_escalations=True),
    )
    for row in (0, 2, 4):
        outcome = executor.execute(
            Fix(action_type="FIX", row=row, column="score", new_value="1.0", justification="t")
        )
        assert outcome.accepted is True, outcome.feedback


def test_internal_pipeline_demotes_the_unit_that_breaks_joint_soundness(
    table_path: Path,
) -> None:
    """``propose_repairs`` shares the sequential shape, so it shares the joint re-check."""
    working = read_csv(table_path)
    evacuate = _pf(1, "zip", "60601", "99999", provenance="llm_live")
    rewrite = _pf(3, "city", "chicago", "peoria", provenance="llm_live")
    for item in (evacuate, rewrite):
        set_cell_value(working, item.fix.row, item.fix.column, item.fix.new_value)
    groups = [
        [
            RepairAttempt.model_construct(
                fix=evacuate, status="accepted", reason="ok", unsat_core=[]
            )
        ],
        [RepairAttempt.model_construct(fix=rewrite, status="accepted", reason="ok", unsat_core=[])],
    ]
    kept = _jointly_sound_subset(
        working,
        [evacuate, rewrite],
        groups,
        SCHEMA,
        verifier=SMTVerifier(),
        verification_schema=None,
        require_independent_agreement=True,
    )
    assert kept == [evacuate]
    assert groups[1][-1].status == "attempted_not_fixed"
    assert "joint batch verification" in groups[1][-1].reason
    assert cell_value(working, 3, "city") == "chicago"  # working copy restored
    assert cell_value(working, 1, "zip") == "99999"


def test_internal_pipeline_leaves_deterministic_batches_alone(table_path: Path) -> None:
    working = read_csv(table_path)
    a = _pf(1, "zip", "60601", "99999", provenance="deterministic")
    b = _pf(3, "city", "chicago", "peoria", provenance="deterministic")
    kept = _jointly_sound_subset(
        working,
        [a, b],
        [],
        SCHEMA,
        verifier=SMTVerifier(),
        verification_schema=None,
        require_independent_agreement=True,
    )
    assert kept == [a, b]
