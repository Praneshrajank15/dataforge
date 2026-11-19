"""Repair pipeline entrypoints for table-store targets."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from dataforge.calibration import AbstentionPolicy, corrector_default_policy
from dataforge.detectors import run_all_detectors
from dataforge.detectors.base import Issue, Schema
from dataforge.domain.premise import authoritative_columns
from dataforge.domain.vocabulary import Provenance
from dataforge.engine.repair import (
    ExternalFix,
    RepairPipelineResult,
    VerifyAndApplyRequest,
    partition_auto_apply,
    propose_repairs,
    verify_and_apply,
)
from dataforge.repairers.base import ProposedFix
from dataforge.safety.disposition import evaluate_batch_disposition
from dataforge.safety.filter import SafetyContext
from dataforge.schema_inference import ConstraintReviewArtifact, infer_verification_schema
from dataforge.stores.base import StoreApplyReceipt, TableStore, TableStoreError
from dataforge.stores.patch_plan import PatchPlan
from dataforge.table import copy_table, table_to_csv_bytes
from dataforge.transactions.log import sha256_bytes
from dataforge.transactions.txn import CellFix


class TableStoreRepairResult(BaseModel):
    """Repair result for warehouse/table-store CLI calls."""

    schema_version: str = "table_store_repair_result_v1"
    mode: str
    target: str
    backend: str
    issues: list[Issue]
    fixes: list[dict[str, object]]
    held_fixes: list[dict[str, object]] = Field(default_factory=list)
    patch_plan: PatchPlan
    apply_receipt: StoreApplyReceipt | None = None

    model_config = ConfigDict(
        strict=True, arbitrary_types_allowed=True, extra="forbid", frozen=True
    )


def run_table_store_repair(
    store: TableStore,
    *,
    mode: str,
    schema: Schema | None,
    allow_llm: bool = False,
    model: str | None = None,
    allow_pii: bool = False,
    confirm_pii: bool = False,
    confirm_untrusted_write: bool = False,
    confirm_high_volume: bool = False,
    confirm_aggregate_break: bool = False,
    confirm_injection_text: bool = False,
    confirm_escalations: bool = False,
    allow_unproven_autoapply: bool = False,
    corrector_policy: AbstentionPolicy | None = None,
    state_root: Path | None = None,
    only_column: str | None = None,
) -> TableStoreRepairResult:
    """Detect, verify, plan, and optionally apply repairs for a table store.

    ``allow_unproven_autoapply`` is off by default, so an untrusted (LLM or external)
    value with no authoritative schema is HELD rather than written -- the same
    proven-only invariant the CSV pipeline enforces. This path bypassed that gate from
    2026-07-11 until 2026-08-09: it fed ``propose_repairs`` output straight into a raw
    SQL UPDATE, which is a second mutation primitive the static write-caller test
    cannot see. Enforcement now lives inside both primitives.

    ``corrector_policy`` defaults to :func:`corrector_default_policy` (propose-not-apply),
    matching ``run_repair_pipeline``. It is a parameter rather than a hardcoded call
    because this function is the warehouse analogue of that pipeline and should offer the
    same control; an earlier version of this gate hardcoded the default and silently
    removed a knob the CSV path has.
    """
    if mode not in {"dry_run", "apply"}:
        raise TableStoreError("Table-store repair mode must be dry_run or apply.")

    if store.backend in {"snowflake", "bigquery", "databricks"}:
        plan = store.build_patch_plan(
            [],
            schema=schema,
            safety_verdict="dry_run_only",
            touched_constraints=(),
            smt_obligations=(),
        )
        if mode == "apply":
            raise TableStoreError(plan.reason)
        return TableStoreRepairResult(
            mode=mode,
            target=store.target,
            backend=store.backend,
            issues=[],
            fixes=[],
            patch_plan=plan,
        )

    table = store.read_table()
    issues = run_all_detectors(table, schema)
    if only_column is not None:
        issues = [issue for issue in issues if issue.column == only_column]
    # Advisory value-level net for untrusted corrections when no authoritative schema
    # exists -- mirrors run_repair_pipeline. Without it a schema-less LLM value reaches
    # the verifier's vacuous structural ACCEPT.
    verification_schema = infer_verification_schema(table) if schema is None else None
    accepted_fixes, attempt_groups = propose_repairs(
        issues,
        Path.cwd() / ".dataforge" / "warehouse-target.csv",
        copy_table(table),
        schema,
        allow_llm=allow_llm,
        model=model,
        allow_pii=allow_pii,
        confirm_pii=confirm_pii,
        confirm_untrusted_write=confirm_untrusted_write,
        confirm_high_volume=confirm_high_volume,
        confirm_aggregate_break=confirm_aggregate_break,
        confirm_injection_text=confirm_injection_text,
        confirm_escalations=confirm_escalations,
        interactive=False,
        verification_schema=verification_schema,
    )
    batch_safety_context = SafetyContext(
        allow_pii=allow_pii,
        confirm_pii=confirm_pii,
        confirm_untrusted_write=confirm_untrusted_write,
        confirm_high_volume=confirm_high_volume,
        confirm_aggregate_break=confirm_aggregate_break,
        confirm_injection_text=confirm_injection_text,
        confirm_escalations=confirm_escalations,
    )
    disposition = evaluate_batch_disposition(
        accepted_fixes,
        batch_safety_context,
    )
    accepted_fixes = list(disposition.applied)
    batch_held_fixes = list(disposition.held)
    # Proven-only partition before planning, so the plan describes exactly what will be
    # written and held fixes never become SQL.
    accepted_fixes, calibration_held, plausibility_held = partition_auto_apply(
        accepted_fixes,
        corrector_policy if corrector_policy is not None else corrector_default_policy(),
        covered_columns=authoritative_columns(schema),
        allow_unproven_autoapply=allow_unproven_autoapply,
    )
    held_fixes = [*batch_held_fixes, *calibration_held, *plausibility_held]
    plan = store.build_patch_plan(
        accepted_fixes,
        schema=schema,
        safety_verdict=disposition.verdict.value,
        touched_constraints=(),
        smt_obligations=("SMTVerifier.verify",) if accepted_fixes else (),
    )
    apply_receipt = None
    if mode == "apply":
        apply_receipt = store.apply_patch_plan(
            plan,
            state_root=state_root,
            allow_unproven_autoapply=allow_unproven_autoapply,
            batch_context=batch_safety_context,
        )

    return TableStoreRepairResult(
        mode=mode,
        target=store.target,
        backend=store.backend,
        issues=issues,
        fixes=[
            {
                "row": fix.fix.row,
                "column": fix.fix.column,
                "old_value": fix.fix.old_value,
                "new_value": fix.fix.new_value,
                "detector_id": fix.fix.detector_id,
                "reason": fix.reason,
                "confidence": fix.confidence,
                "provenance": fix.provenance,
            }
            for fix in accepted_fixes
        ],
        held_fixes=[
            {
                "row": fix.fix.row,
                "column": fix.fix.column,
                "old_value": fix.fix.old_value,
                "new_value": fix.fix.new_value,
                "detector_id": fix.fix.detector_id,
                "reason": fix.reason,
                "confidence": fix.confidence,
                "provenance": fix.provenance,
            }
            for fix in held_fixes
        ],
        patch_plan=plan,
        apply_receipt=apply_receipt,
    )


def run_table_store_verify_and_apply(
    store: TableStore,
    fixes: list[ExternalFix],
    *,
    mode: Literal["dry_run", "apply"] = "dry_run",
    schema: Schema | None = None,
    constraints: ConstraintReviewArtifact | None = None,
    proposer: str = "external",
    confirm_untrusted_write: bool = False,
    confirm_high_volume: bool = False,
    confirm_aggregate_break: bool = False,
    confirm_injection_text: bool = False,
    confirm_escalations: bool = False,
    allow_unproven_autoapply: bool = False,
    require_independent_agreement: bool = True,
    mined_constraints_grant_write_authority: bool = False,
    gazetteer: object | None = None,
    state_root: Path | None = None,
) -> RepairPipelineResult:
    """Verify externally-proposed fixes against a table store and optionally apply them."""
    if mode not in {"dry_run", "apply"}:
        raise TableStoreError("Table-store verify_and_apply mode must be dry_run or apply.")
    if store.backend in {"snowflake", "bigquery", "databricks"} and mode == "apply":
        raise TableStoreError(f"Cloud backend {store.backend!r} is dry-run only.")

    table = store.read_table()
    with tempfile.TemporaryDirectory() as tmp_dir:
        temp_csv = Path(tmp_dir) / "relation_snapshot.csv"
        temp_csv.write_bytes(table_to_csv_bytes(table))
        dry_result = verify_and_apply(
            VerifyAndApplyRequest(
                source_path=temp_csv,
                fixes=fixes,
                mode="dry_run",
                schema=schema,
                constraints=constraints,
                proposer=proposer,
                confirm_untrusted_write=confirm_untrusted_write,
                confirm_high_volume=confirm_high_volume,
                confirm_aggregate_break=confirm_aggregate_break,
                confirm_injection_text=confirm_injection_text,
                confirm_escalations=confirm_escalations,
                allow_unproven_autoapply=allow_unproven_autoapply,
                require_independent_agreement=require_independent_agreement,
                mined_constraints_grant_write_authority=mined_constraints_grant_write_authority,
                gazetteer=gazetteer,
            )
        )

    effective_schema = dry_result.authority_schema or schema
    auto_proposed = [
        ProposedFix(
            fix=CellFix(
                row=vfix.row,
                column=vfix.column,
                old_value=vfix.old_value,
                new_value=vfix.new_value,
                detector_id=vfix.detector_id,
                operation=vfix.operation,
            ),
            reason=vfix.reason,
            confidence=vfix.confidence,
            provenance=cast(Provenance, vfix.provenance),
        )
        for vfix in dry_result.fixes
    ]
    safety_context = SafetyContext(
        confirm_untrusted_write=confirm_untrusted_write,
        confirm_high_volume=confirm_high_volume,
        confirm_aggregate_break=confirm_aggregate_break,
        confirm_injection_text=confirm_injection_text,
        confirm_escalations=confirm_escalations,
    )
    disposition = evaluate_batch_disposition(auto_proposed, safety_context)
    plan = store.build_patch_plan(
        list(disposition.applied),
        schema=effective_schema,
        safety_verdict=disposition.verdict.value,
        touched_constraints=(),
        smt_obligations=("SMTVerifier.verify", "DirectVerifier.verify")
        if disposition.applied
        else (),
    )
    snapshot_fn = getattr(store, "_snapshot_bytes", None)
    source_sha256 = (
        sha256_bytes(snapshot_fn(plan))
        if callable(snapshot_fn)
        else dry_result.receipt.source_sha256
    )

    if mode == "apply" and disposition.applied:
        effective_state_root = (
            state_root
            if state_root is not None
            else getattr(store, "database_path", Path.cwd()).parent
        )
        apply_receipt = store.apply_patch_plan(
            plan,
            state_root=effective_state_root,
            allow_unproven_autoapply=allow_unproven_autoapply,
            batch_context=safety_context,
        )
        machine_outcome = (
            dict(dry_result.receipt.machine_outcome)
            if isinstance(dry_result.receipt.machine_outcome, dict)
            else None
        )
        if machine_outcome is not None:
            machine_outcome["applied"] = True
        updated_receipt = dry_result.receipt.model_copy(
            update={
                "mode": "apply",
                "applied": True,
                "source_path": store.target,
                "source_sha256": source_sha256,
                "post_sha256": apply_receipt.post_state_sha256,
                "txn_id": apply_receipt.txn_id,
                "patch_plan_sha256": apply_receipt.patch_plan_sha256,
                "applied_fixes": dry_result.fixes,
                "verifier_verdict": "accept",
                "machine_outcome": machine_outcome,
                "revert_command": f"dataforge revert {apply_receipt.txn_id}",
                "reason": (
                    f"Applied {len(dry_result.fixes)} proven external fix(es) "
                    f"proposed by {proposer!r} to {store.target}."
                ),
            }
        )
        return dry_result.model_copy(update={"receipt": updated_receipt})

    updated_receipt = dry_result.receipt.model_copy(
        update={
            "mode": mode,
            "applied": False,
            "source_path": store.target,
            "source_sha256": source_sha256,
            "patch_plan_sha256": plan.sha256() if disposition.applied else None,
        }
    )
    return dry_result.model_copy(update={"receipt": updated_receipt})
