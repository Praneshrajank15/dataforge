"""Regression tests for verifier missing-column FD guards and Table index reuse."""

from __future__ import annotations

from dataforge.repairers.base import ProposedFix
from dataforge.table import Table
from dataforge.transactions.txn import CellFix
from dataforge.verifier.differential import differential_verify
from dataforge.verifier.direct import DirectVerifier
from dataforge.verifier.result import VerificationVerdict
from dataforge.verifier.schema import FunctionalDependency, Schema
from dataforge.verifier.smt import SMTVerifier


def test_verifiers_ignore_fd_with_missing_determinant_column() -> None:
    """An FD whose dependent column exists in df but whose determinant column does not
    must be skipped cleanly rather than raising KeyError in SchemaToSMT or DirectVerifier.
    """
    table = Table(
        ["zip", "area_code", "state"],
        [
            {"zip": "72201", "area_code": "501", "state": "AR"},
            {"zip": "72201", "area_code": "501", "state": "TX"},
        ],
    )
    schema = Schema(
        columns={"zip": "str", "area_code": "str", "state": "str"},
        functional_dependencies=(
            FunctionalDependency(determinant=("zip",), dependent="state"),
            # "areacode" (without underscore) is absent from `table`:
            FunctionalDependency(determinant=("areacode",), dependent="state"),
            # "missing_dep" is absent from `table`:
            FunctionalDependency(determinant=("zip",), dependent="missing_dep"),
        ),
    )
    fix = ProposedFix(
        fix=CellFix(
            row=1,
            column="state",
            old_value="TX",
            new_value="AR",
            detector_id="fd_violation",
        ),
        reason="align state with zip peer",
        confidence=1.0,
        provenance="deterministic",
    )

    smt_res = SMTVerifier().verify(table, [fix], schema)
    direct_res = DirectVerifier().verify(table, [fix], schema)
    diff_res = differential_verify(table, [fix], schema)

    assert smt_res.verdict == VerificationVerdict.ACCEPT
    assert direct_res.verdict == VerificationVerdict.ACCEPT
    assert diff_res.verdict == VerificationVerdict.ACCEPT
    assert diff_res.agreement is True


def test_smt_verifier_reuses_determinant_group_index_on_table_with_zero_rescans() -> None:
    """Single-fix SMTVerifier calls over a Table must reuse revision-stamped groups (0 scans)."""
    table = Table(
        ["zip", "city"],
        [
            {"zip": "10001", "city": "NYC"},
            {"zip": "10001", "city": "NY"},
            {"zip": "90210", "city": "LA"},
            {"zip": "90210", "city": "BH"},
        ],
    )
    schema = Schema(
        columns={"zip": "str", "city": "str"},
        functional_dependencies=(
            FunctionalDependency(determinant=("zip",), dependent="city"),
        ),
    )
    fixes = [
        ProposedFix(
            fix=CellFix(
                row=1,
                column="city",
                old_value="NY",
                new_value="NYC",
                detector_id="fd_violation",
            ),
            reason="fix 1",
            confidence=1.0,
            provenance="deterministic",
        ),
        ProposedFix(
            fix=CellFix(
                row=3,
                column="city",
                old_value="BH",
                new_value="LA",
                detector_id="fd_violation",
            ),
            reason="fix 2",
            confidence=1.0,
            provenance="deterministic",
        ),
    ]
    verifier = SMTVerifier()
    for fix in fixes:
        res = verifier.verify(table, [fix], schema)
        assert res.verdict == VerificationVerdict.ACCEPT

    assert verifier._group_index.scans == 0
    assert verifier._group_index.builds == 1
    assert verifier._group_index.hits == 1
