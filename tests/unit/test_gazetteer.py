"""Unit tests for Governed External Reference Gazetteer (NEW-03)."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from dataforge import (
    ExternalFix,
    GazetteerConflictError,
    ReferenceGazetteer,
    VerifyAndApplyRequest,
    read_csv,
    verify_and_apply,
)
from dataforge.domain.premise import premise_from_canonical


class TestReferenceGazetteer:
    """Verify fail-closed loading, premise round-trip, and zero-LLM 1.0-precision repair."""

    def test_conflicting_reference_rows_fail_closed(self) -> None:
        with pytest.raises(GazetteerConflictError, match="Ambiguous gazetteer key"):
            ReferenceGazetteer.from_records(
                [
                    {"zip": "35233", "city": "BIRMINGHAM", "state": "AL"},
                    {"zip": "35233", "city": "HUNTSVILLE", "state": "AL"},
                ],
                key_columns=["zip"],
                value_columns=["city", "state"],
            )

    def test_canonical_premise_round_trip_and_digest_stability(self, tmp_path: Path) -> None:
        ref_csv = tmp_path / "usps_zip.csv"
        ref_csv.write_text(
            "zip,city,state\n35233,BIRMINGHAM,AL\n30303,ATLANTA,GA\n",
            encoding="utf-8",
        )
        g1 = ReferenceGazetteer.from_csv(
            ref_csv, key_columns=["zip"], value_columns=["city", "state"]
        )
        g2 = ReferenceGazetteer.from_records(
            [
                {"zip": "30303", "city": "ATLANTA", "state": "GA"},
                {"zip": "35233", "city": "BIRMINGHAM", "state": "AL"},
            ],
            key_columns=["zip"],
            value_columns=["city", "state"],
        )
        assert g1.sha256_digest == g2.sha256_digest
        assert g1.lookup(["35233"]) == {"city": "BIRMINGHAM", "state": "AL"}
        assert g1.lookup(["99999"]) is None

        premise = g1.to_canonical_premise()
        assert premise["premise_format"] == "dataforge.premise/v1"
        reconstructed = premise_from_canonical(premise)
        assert reconstructed == g1.to_schema()

    def test_zero_llm_gazetteer_repairs_majority_corrupted_group_via_verify_and_apply(
        self, tmp_path: Path
    ) -> None:
        """Even when 100% of dirty rows for zip=35233 say BIRMINGHHAM, the external
        gazetteer repairs every row to BIRMINGHAM with 0 LLM calls and 1.0 precision."""
        gazetteer = ReferenceGazetteer.from_records(
            [
                {"zip": "35233", "city": "BIRMINGHAM", "state": "AL"},
                {"zip": "30303", "city": "ATLANTA", "state": "GA"},
            ],
            key_columns=["zip"],
            value_columns=["city", "state"],
            name="usps_zip_authority",
        )
        dirty_csv = tmp_path / "providers.csv"
        dirty_csv.write_text(
            "id,zip,city,state\n1,35233,BIRMINGHHAM,AL\n2,35233,BIRMINGHM,AL\n3,30303,ATLANTA,GA\n",
            encoding="utf-8",
        )

        df = read_csv(dirty_csv)
        fixes = gazetteer.propose_external_fixes(df)
        assert len(fixes) == 2
        repairs = gazetteer.propose_repairs(df)
        assert len(repairs) == 2
        assert all(item.provenance == "deterministic" for item in repairs)

        # Without gazetteer authority attached, an untrusted external batch cannot
        # overwrite 100% of an FD determinant group with zero surviving witness rows.
        ungrounded = verify_and_apply(
            VerifyAndApplyRequest(
                source_path=dirty_csv,
                fixes=fixes,
                mode="dry_run",
                schema=gazetteer.to_schema(),
                proposer="untrusted_caller",
                confirm_escalations=True,
            )
        )
        assert ungrounded.receipt.fixes_count == 0

        # With the governed gazetteer attached, matching key->value repairs are
        # deterministically grounded and applied.
        result = verify_and_apply(
            VerifyAndApplyRequest(
                source_path=dirty_csv,
                fixes=fixes,
                mode="apply",
                schema=gazetteer.to_schema(),
                gazetteer=gazetteer,
                proposer=f"gazetteer:{gazetteer.name}",
                confirm_escalations=True,
            )
        )
        assert result.receipt.applied is True
        assert result.receipt.fixes_count == 2
        repaired = pd.read_csv(dirty_csv, dtype=str)
        assert list(repaired["city"]) == ["BIRMINGHAM", "BIRMINGHAM", "ATLANTA"]

    def test_untrusted_coupled_batch_cannot_use_prior_verified_fix_as_false_witness(
        self, tmp_path: Path
    ) -> None:
        """Defect 1B pin (M28): a singleton-group fix that passes the single-row loop
        must not act as an 'unmodified' witness row on working_df to promote a coupled
        untrusted batch into the same determinant group."""
        from dataforge.detectors.base import FunctionalDependency, Schema

        csv_path = tmp_path / "witness_smuggle.csv"
        csv_path.write_text(
            "id,zip,city\n1,35233,BIRMINGHAM\n2,99999,FAKECITY\n3,88888,FAKECITY\n",
            encoding="utf-8",
        )
        schema = Schema(
            columns={"id": "str", "zip": "str", "city": "str"},
            functional_dependencies=(FunctionalDependency(determinant=("zip",), dependent="city"),),
        )
        result = verify_and_apply(
            VerifyAndApplyRequest(
                source_path=csv_path,
                fixes=[
                    ExternalFix(row=1, column="zip", new_value="35233"),
                    ExternalFix(row=2, column="zip", new_value="35233"),
                    ExternalFix(row=0, column="city", new_value="FAKECITY"),
                ],
                mode="dry_run",
                schema=schema,
                proposer="untrusted_caller",
                confirm_escalations=True,
            )
        )
        # Fix 0 and Fix 1 must NOT be promoted via coupled batch verification using
        # Fix 2's mutated working_df cell as a fake witness.
        assert result.receipt.fixes_count == 1
        assert len(result.receipt.suggested_fixes) == 2

    def test_cli_repair_and_verify_apply_accept_gazetteer(self, tmp_path: Path) -> None:
        """Work Package 2 pin: ReferenceGazetteer is wired into run_repair_pipeline and CLI."""
        from dataforge import RepairPipelineRequest, run_repair_pipeline
        from dataforge.detectors.base import FunctionalDependency, Schema

        ref_csv = tmp_path / "gazetteer.csv"
        ref_csv.write_text("zip,city\n35233,BIRMINGHAM\n30303,ATLANTA\n", encoding="utf-8")
        dirty_csv = tmp_path / "dirty.csv"
        dirty_csv.write_text(
            "id,zip,city\n1,35233,BIRMINGHHAM\n2,35233,BIRMINGHM\n3,30303,ATLANTA\n",
            encoding="utf-8",
        )
        gaz = ReferenceGazetteer.from_csv(ref_csv)
        schema = Schema(
            columns={"id": "str", "zip": "str", "city": "str"},
            functional_dependencies=(FunctionalDependency(determinant=("zip",), dependent="city"),),
        )
        res = run_repair_pipeline(
            RepairPipelineRequest(
                source_path=dirty_csv,
                mode="apply",
                schema=schema,
                gazetteer=gaz,
                confirm_escalations=True,
            )
        )
        assert res.receipt.applied is True
        assert res.receipt.gazetteer_sha256 == gaz.sha256_digest
        repaired = pd.read_csv(dirty_csv, dtype=str)
        assert list(repaired["city"]) == ["BIRMINGHAM", "BIRMINGHAM", "ATLANTA"]

    def test_gazetteer_protects_clean_minority_row_and_repairs_dirty_majority(
        self, tmp_path: Path
    ) -> None:
        """Pass-2 pin (M30): when a group has 2 dirty rows ('BIRMINGHHAM') and 1 clean row
        ('BIRMINGHAM'), and the ReferenceGazetteer maps zip=35233 -> 'BIRMINGHAM',
        FDViolationRepairer must NOT fall through to the internal table majority on the
        clean row and overwrite 'BIRMINGHAM' -> 'BIRMINGHHAM'. Instead it must leave the
        clean row intact and repair the 2 dirty rows via the coupled pass."""
        from dataforge import RepairPipelineRequest, run_repair_pipeline
        from dataforge.detectors.base import FunctionalDependency, Issue, Schema, Severity
        from dataforge.repairers.fd_violation import FDViolationRepairer

        ref_csv = tmp_path / "gazetteer.csv"
        ref_csv.write_text("zip,city\n35233,BIRMINGHAM\n", encoding="utf-8")
        dirty_csv = tmp_path / "dirty.csv"
        dirty_csv.write_text(
            "id,zip,city\n1,35233,BIRMINGHHAM\n2,35233,BIRMINGHHAM\n3,35233,BIRMINGHAM\n",
            encoding="utf-8",
        )
        gaz = ReferenceGazetteer.from_csv(ref_csv)
        schema = Schema(
            columns={"id": "str", "zip": "str", "city": "str"},
            functional_dependencies=(FunctionalDependency(determinant=("zip",), dependent="city"),),
        )
        clean_minority = Issue(
            row=2,
            column="city",
            issue_type="fd_violation",
            severity=Severity.REVIEW,
            confidence=1.0,
            actual="BIRMINGHAM",
            reason="The clean reference disagrees with the table majority.",
        )
        repairer = FDViolationRepairer(cache_dir=None, gazetteer=gaz)
        assert repairer.propose(clean_minority, read_csv(dirty_csv), schema) is None
        res = run_repair_pipeline(
            RepairPipelineRequest(
                source_path=dirty_csv,
                mode="apply",
                schema=schema,
                gazetteer=gaz,
                confirm_escalations=True,
            )
        )
        assert res.receipt.applied is True
        assert res.receipt.fixes_count == 2
        assert [(fix.row, fix.column) for fix in res.fixes] == [(0, "city"), (1, "city")]
        repaired = pd.read_csv(dirty_csv, dtype=str)
        assert list(repaired["city"]) == ["BIRMINGHAM", "BIRMINGHAM", "BIRMINGHAM"]
