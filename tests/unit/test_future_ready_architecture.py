"""Comprehensive verification suite for the 5 Future-Ready Architecture stages.

Covers:
1. Stage 1: Tuple-exact gazetteer verification in SMTVerifier + DirectVerifier,
   singleton wrong-value attack rejection, and engine/MCP gazetteer authority unification.
2. Stage 2: Resolved foreign-key RelationshipConstraint -> AcceptedValues compilation
   via resolve_schema_relationships and schema_from_dbt_manifest(reference_tables=...).
3. Stage 3: Polyglot tabular I/O (.csv, .parquet, .jsonl) with native atomic apply,
   in-toto attestation data_identity verification, and byte-identical revert.
4. Stage 4: Key-addressed ExternalFix(where=...) resolution (unique match vs 0-match
   and multi-match rejection) and warehouse://duckdb verify_and_apply + attestation parity.
5. Stage 5: Premise-coverage diagnostics (uncovered_columns, weak_only_columns) in
   MachineOutcome.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import duckdb
import pytest

from dataforge import (
    DuckDBStore,
    ExternalFix,
    ReferenceGazetteer,
    RepairPipelineRequest,
    Schema,
    VerificationVerdict,
    VerifyAndApplyRequest,
    differential_verify,
    read_table,
    revert_transaction,
    run_repair_pipeline,
    run_table_store_verify_and_apply,
    schema_from_dbt_manifest,
    verify_and_apply,
    verify_transaction_log,
)
from dataforge.attestation import verify_attestation
from dataforge.cli.emit import attest_result
from dataforge.domain.premise import authoritative_columns
from dataforge.repairers.base import ProposedFix
from dataforge.table import Table, table_to_jsonl_bytes, table_to_parquet_bytes
from dataforge.transactions.log import TransactionAuditVerdict
from dataforge.transactions.txn import CellFix
from dataforge.verifier.direct import DirectVerifier
from dataforge.verifier.schema import AcceptedValues
from dataforge.verifier.smt import SMTVerifier


class TestStage1TupleExactGazetteerVerification:
    """Prove that both verifiers enforce exact key->value tuple mappings on singleton groups."""

    def test_singleton_wrong_value_attack_rejected_by_smt_and_direct_verifiers(
        self, tmp_path: Path
    ) -> None:
        gazetteer = ReferenceGazetteer.from_records(
            [
                {"zip": "35233", "city": "BIRMINGHAM", "state": "AL"},
                {"zip": "30303", "city": "ATLANTA", "state": "GA"},
            ],
            key_columns=["zip"],
            value_columns=["city", "state"],
            name="usps_zip_authority",
        )
        csv_path = tmp_path / "singleton.csv"
        csv_path.write_text(
            "id,zip,city,state\n1,35233,BIRMINGHAM,AL\n2,30303,ATLANTA,GA\n",
            encoding="utf-8",
        )
        df = read_table(csv_path)
        ver_schema = gazetteer.to_verification_schema()

        # Attack: row 1 has zip=30303 (singleton group). Propose city='BIRMINGHAM',
        # which belongs to AcceptedValues({'ATLANTA', 'BIRMINGHAM'}) but violates
        # the tuple mapping 30303 -> ATLANTA.
        attack_fix = ProposedFix(
            fix=CellFix(
                row=1,
                column="city",
                old_value="ATLANTA",
                new_value="BIRMINGHAM",
                detector_id="external",
            ),
            reason="Singleton wrong-tuple attack",
            confidence=1.0,
            provenance="external",
        )
        smt_res = SMTVerifier().verify(df, [attack_fix], ver_schema)
        direct_res = DirectVerifier().verify(df, [attack_fix], ver_schema)
        diff_res = differential_verify(df, [attack_fix], ver_schema)

        assert smt_res.verdict == VerificationVerdict.REJECT
        assert direct_res.verdict == VerificationVerdict.REJECT
        assert diff_res.verdict == VerificationVerdict.REJECT
        assert "fd::zip::city::row::1" in smt_res.unsat_core
        assert "fd::zip::city::row::1" in direct_res.unsat_core

        # Also verify via verify_and_apply that the attack is rejected.
        outcome = verify_and_apply(
            VerifyAndApplyRequest(
                source_path=csv_path,
                fixes=[ExternalFix(row=1, column="city", new_value="BIRMINGHAM")],
                mode="apply",
                gazetteer=gazetteer,
                proposer="attacker",
                confirm_escalations=True,
            )
        )
        assert outcome.receipt.applied is False
        assert outcome.receipt.fixes_count == 0
        assert any(s.review_reason == "verifier_rejected" for s in outcome.receipt.suggested_fixes)

    def test_run_repair_pipeline_with_gazetteer_only_repairs_singleton_and_attests(
        self, tmp_path: Path
    ) -> None:
        gazetteer = ReferenceGazetteer.from_records(
            [
                {"zip": "35233", "city": "BIRMINGHAM", "state": "AL"},
                {"zip": "30303", "city": "ATLANTA", "state": "GA"},
            ],
            key_columns=["zip"],
            value_columns=["city", "state"],
            name="usps_zip_authority",
        )
        csv_path = tmp_path / "dirty_singleton.csv"
        csv_path.write_text(
            "id,zip,city,state\n1,35233,BIRMINGHAM,AL\n2,30303,WRONG_CITY,GA\n",
            encoding="utf-8",
        )
        # Note: schema=None! Gazetteer alone supplies authority and verification schema.
        result = run_repair_pipeline(
            RepairPipelineRequest(
                source_path=csv_path,
                mode="apply",
                gazetteer=gazetteer,
                confirm_escalations=True,
            )
        )
        assert result.receipt.applied is True
        assert result.receipt.fixes_count == 1
        assert set(result.receipt.authoritative_columns) == {"city", "state", "zip"}
        repaired_df = read_table(csv_path)
        assert repaired_df.cell(1, "city") == "ATLANTA"

        att_payload = attest_result(result, source_path=csv_path, schema_path=None)
        assert "attestation" in att_payload
        ver = verify_attestation(att_payload["attestation"], data_bytes=csv_path.read_bytes())
        assert ver.ok, [f.as_dict() for f in ver.failures]


class TestStage2ResolvedForeignKeyRelationships:
    """Prove that unresolved relationships confer zero authority while resolved ones enforce FK domains."""

    def test_dbt_manifest_relationship_resolution_enforces_foreign_key_domain(
        self, tmp_path: Path
    ) -> None:
        manifest = {
            "nodes": {
                "model.jaffle.orders": {
                    "resource_type": "model",
                    "name": "orders",
                    "columns": {"order_id": {"data_type": "int"}},
                },
                "test.jaffle.relationships_orders_customer_id": {
                    "resource_type": "test",
                    "name": "relationships",
                    "depends_on": {"nodes": ["model.jaffle.orders"]},
                    "test_metadata": {
                        "name": "relationships",
                        "kwargs": {
                            "column_name": "customer_id",
                            "to": "ref('customers')",
                            "field": "id",
                        },
                    },
                },
            }
        }
        # 1. Unresolved relationship confers NO authority over customer_id.
        unresolved = schema_from_dbt_manifest(manifest, model_name="orders")
        assert "customer_id" not in authoritative_columns(unresolved)

        # 2. Resolved against customers table compiles into enforceable AcceptedValues.
        customers_table = Table(
            ["id", "name"], [{"id": "C100", "name": "Ada"}, {"id": "C200", "name": "Grace"}]
        )
        resolved = schema_from_dbt_manifest(
            manifest,
            model_name="orders",
            reference_tables={"customers": customers_table},
        )
        assert "customer_id" in authoritative_columns(resolved)
        assert resolved.accepted_values_for("customer_id") == (
            AcceptedValues(column="customer_id", values=("C100", "C200")),
        )

        orders_csv = tmp_path / "orders.csv"
        orders_csv.write_text(
            "order_id,customer_id\n1,C100\n2,C999_DANGLING\n",
            encoding="utf-8",
        )
        # Dangling FK value 'C888' is rejected by both verifiers; valid 'C200' is accepted and applied.
        res = verify_and_apply(
            VerifyAndApplyRequest(
                source_path=orders_csv,
                fixes=[
                    ExternalFix(row=0, column="customer_id", new_value="C888_INVALID"),
                    ExternalFix(row=1, column="customer_id", new_value="C200"),
                ],
                mode="apply",
                schema=resolved,
                confirm_escalations=True,
            )
        )
        assert res.receipt.applied is True
        assert res.receipt.fixes_count == 1
        assert res.fixes[0].row == 1
        assert res.fixes[0].new_value == "C200"
        assert any(s.review_reason == "verifier_rejected" for s in res.receipt.suggested_fixes)

        att = attest_result(res, source_path=orders_csv, schema_path=None)
        assert "attestation" in att
        assert verify_attestation(att["attestation"], data_bytes=orders_csv.read_bytes()).ok


class TestStage3PolyglotTabularIO:
    """Prove native .parquet and .jsonl read, atomic repair, attestation, and byte-identical revert."""

    @pytest.mark.parametrize("ext", [".parquet", ".jsonl"])
    def test_polyglot_apply_attest_audit_and_byte_identical_revert(
        self, tmp_path: Path, ext: str
    ) -> None:
        initial_table = Table(
            ["id", "zip", "city"],
            [
                {"id": "1", "zip": "10001", "city": "NEW YORK"},
                {"id": "2", "zip": "10001", "city": "NEW YORK"},
                {"id": "3", "zip": "10001", "city": "NEW YROK"},
            ],
        )
        target_path = tmp_path / f" shipments{ext}".strip()
        if ext == ".parquet":
            target_path.write_bytes(table_to_parquet_bytes(initial_table))
        else:
            target_path.write_bytes(table_to_jsonl_bytes(initial_table))

        pre_bytes = target_path.read_bytes()
        pre_sha256 = hashlib.sha256(pre_bytes).hexdigest()

        from dataforge.verifier.schema import FunctionalDependency

        schema = Schema(
            columns={"id": "int", "zip": "str", "city": "str"},
            functional_dependencies=(FunctionalDependency(determinant=("zip",), dependent="city"),),
        )
        result = run_repair_pipeline(
            RepairPipelineRequest(
                source_path=target_path,
                mode="apply",
                schema=schema,
                confirm_escalations=True,
            )
        )
        assert result.receipt.applied is True
        assert result.receipt.fixes_count == 1
        assert result.receipt.source_sha256 == pre_sha256
        assert result.receipt.post_sha256 == hashlib.sha256(target_path.read_bytes()).hexdigest()

        repaired = read_table(target_path)
        assert [repaired.cell(i, "city") for i in range(3)] == [
            "NEW YORK",
            "NEW YORK",
            "NEW YORK",
        ]

        # Attestation data_identity check passes against the native Parquet/JSONL post-state bytes!
        att = attest_result(result, source_path=target_path, schema_path=None)
        assert "attestation" in att
        ver = verify_attestation(att["attestation"], data_bytes=target_path.read_bytes())
        assert ver.ok, [f.as_dict() for f in ver.failures]

        # Audit log verifies cleanly.
        assert result.receipt.txn_id is not None
        audit = verify_transaction_log(result.receipt.txn_id, search_root=tmp_path)
        assert audit.verdict == TransactionAuditVerdict.VERIFIED

        # Revert restores byte-for-byte identical Parquet/JSONL file.
        reverted_txn = revert_transaction(result.receipt.txn_id, search_root=tmp_path)
        assert reverted_txn.reverted_at is not None
        assert target_path.read_bytes() == pre_bytes


class TestStage4KeyAddressedWhereAndWarehouseVerifyApply:
    """Prove key-addressed ExternalFix(where=...) and warehouse://duckdb verify_and_apply + attestation."""

    def test_key_addressed_where_resolves_unique_and_rejects_ambiguous_or_missing(
        self, tmp_path: Path
    ) -> None:
        csv_path = tmp_path / "customers.csv"
        # Rows are intentionally ordered 30, 10, 20 to prove key-addressing is row-order-invariant.
        csv_path.write_text(
            "customer_id,state,tier\nC30,IL,SILVER\nC10,NY,BRONZE\nC20,IL,SILVER\n",
            encoding="utf-8",
        )
        schema = Schema(
            columns={"customer_id": "str", "state": "str", "tier": "str"},
            primary_key_columns=frozenset({"customer_id"}),
            accepted_values=(AcceptedValues(column="tier", values=("BRONZE", "SILVER", "GOLD")),),
        )
        result = verify_and_apply(
            VerifyAndApplyRequest(
                source_path=csv_path,
                fixes=[
                    # 1. Unique key selector -> resolves to row 1 (customer_id='C10') and applies.
                    ExternalFix(
                        where={"customer_id": "C10"},
                        column="tier",
                        new_value="GOLD",
                        expected_old_value="BRONZE",
                    ),
                    # 2. Ambiguous selector (state='IL' matches 2 rows) -> rejected as invalid_target.
                    ExternalFix(
                        where={"state": "IL"},
                        column="tier",
                        new_value="GOLD",
                    ),
                    # 3. Missing key selector (customer_id='C999' matches 0 rows) -> invalid_target.
                    ExternalFix(
                        where={"customer_id": "C999"},
                        column="tier",
                        new_value="GOLD",
                    ),
                ],
                mode="apply",
                schema=schema,
                confirm_escalations=True,
            )
        )
        assert result.receipt.applied is True
        assert result.receipt.fixes_count == 1
        assert result.fixes[0].row == 1
        assert result.fixes[0].new_value == "GOLD"
        invalid = [s for s in result.receipt.suggested_fixes if s.review_reason == "invalid_target"]
        assert len(invalid) == 2

        df = read_table(csv_path)
        assert df.cell(1, "tier") == "GOLD"

    def test_warehouse_duckdb_verify_and_apply_attests_and_reverts(self, tmp_path: Path) -> None:
        db_path = tmp_path / "warehouse.duckdb"
        with duckdb.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE accounts (id VARCHAR, status VARCHAR, balance INTEGER)")
            conn.execute(
                "INSERT INTO accounts VALUES ('A1', 'ACTIVE', 100), ('A2', 'PENDING', -50)"
            )

        store = DuckDBStore(
            database_path=db_path,
            relation="accounts",
            row_identity_columns=("id",),
        )
        schema = Schema(
            columns={"id": "str", "status": "str", "balance": "int"},
            primary_key_columns=frozenset({"id"}),
            accepted_values=(
                AcceptedValues(column="status", values=("ACTIVE", "PENDING", "CLOSED")),
            ),
        )
        result = run_table_store_verify_and_apply(
            store,
            [
                ExternalFix(
                    where={"id": "A2"},
                    column="status",
                    new_value="ACTIVE",
                    expected_old_value="PENDING",
                ),
                ExternalFix(
                    where={"id": "A2"},
                    column="balance",
                    new_value="not_an_int",
                ),
            ],
            mode="apply",
            schema=schema,
            proposer="warehouse_agent",
            confirm_escalations=True,
            state_root=tmp_path,
        )
        assert result.receipt.applied is True
        assert result.receipt.fixes_count == 1
        assert result.receipt.txn_id is not None

        # Verify in-toto attestation over the warehouse verify_and_apply run.
        att = attest_result(result, source_path=db_path, schema_path=None)
        assert "attestation" in att
        ver = verify_attestation(att["attestation"])
        assert ver.ok, [f.as_dict() for f in ver.failures]

        # Verify relation was updated in DuckDB.
        updated_table = store.read_table()
        assert updated_table.cell(1, "status") == "ACTIVE"

        # Revert warehouse transaction and confirm pre-apply state is restored.
        reverted = revert_transaction(result.receipt.txn_id, search_root=tmp_path)
        assert reverted.reverted_at is not None
        restored_table = store.read_table()
        assert restored_table.cell(1, "status") == "PENDING"

    def test_mcp_verify_and_apply_warehouse_and_gazetteer_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dataforge_mcp.tools import dataforge_verify_and_apply as tool_verify_and_apply

        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("DATAFORGE_MCP_ENABLE_APPLY", "1")

        # 1. MCP gazetteer-only verify_and_apply on a Parquet reference gazetteer
        gaz_table = Table(
            ["zip", "city"],
            [
                {"zip": "10001", "city": "NEW YORK"},
                {"zip": "94107", "city": "SAN FRANCISCO"},
            ],
        )
        gaz_parquet = tmp_path / "zip_ref.parquet"
        gaz_parquet.write_bytes(table_to_parquet_bytes(gaz_table))

        target_jsonl = tmp_path / "orders.jsonl"
        target_jsonl.write_bytes(
            table_to_jsonl_bytes(
                Table(
                    ["order_id", "zip", "city"],
                    [{"order_id": "O-99", "zip": "94107", "city": "LOS ANGELES"}],
                )
            )
        )

        # Wrong gazetteer value on singleton row must be rejected by MCP tool_verify_and_apply
        bad_mcp = tool_verify_and_apply(
            path=str(target_jsonl),
            fixes=[{"where": {"order_id": "O-99"}, "column": "city", "new_value": "OAKLAND"}],
            mode="dry_run",
            gazetteer_path=str(gaz_parquet),
            confirm=True,
        )
        assert bad_mcp.fixes_count == 0
        assert len(bad_mcp.suggested_fixes) == 1
        assert bad_mcp.suggested_fixes[0].review_reason == "verifier_rejected"

        # Exact gazetteer value on singleton row must be verified and applied
        good_mcp = tool_verify_and_apply(
            path=str(target_jsonl),
            fixes=[
                {
                    "where": {"order_id": "O-99"},
                    "column": "city",
                    "new_value": "SAN FRANCISCO",
                }
            ],
            mode="apply",
            gazetteer_path=str(gaz_parquet),
            confirm=True,
        )
        assert good_mcp.applied is True
        assert good_mcp.fixes_count == 1
        assert good_mcp.attestation is not None
        assert verify_attestation(good_mcp.attestation, data_bytes=target_jsonl.read_bytes()).ok

        # 2. MCP warehouse://duckdb verify_and_apply with where selector and attestation
        db_path = tmp_path / "mcp_wh.duckdb"
        with duckdb.connect(str(db_path)) as conn:
            conn.execute("CREATE TABLE items (sku VARCHAR, region VARCHAR)")
            conn.execute("INSERT INTO items VALUES ('S1', 'US-EAST'), ('S2', 'INVALID')")

        schema_json = tmp_path / "items_schema.json"
        schema_json.write_text(
            '{"columns": {"sku": "str", "region": "str"}, "primary_key_columns": ["sku"], '
            '"accepted_values": [{"column": "region", "values": ["US-EAST", "US-WEST"]}]}',
            encoding="utf-8",
        )
        wh_uri = f"warehouse://duckdb/{db_path.as_posix()}?table=items&key=sku"
        wh_mcp = tool_verify_and_apply(
            path=wh_uri,
            fixes=[{"where": {"sku": "S2"}, "column": "region", "new_value": "US-WEST"}],
            mode="apply",
            schema_path=str(schema_json),
            confirm=True,
        )
        assert wh_mcp.applied is True
        assert wh_mcp.fixes_count == 1
        assert wh_mcp.attestation is not None
        assert verify_attestation(wh_mcp.attestation).ok


class TestStage5MachineOutcomePremiseCoverageDiagnostics:
    """Prove MachineOutcome surfaces uncovered_columns and weak_only_columns."""

    def test_machine_outcome_reports_uncovered_and_weak_only_columns(self, tmp_path: Path) -> None:
        csv_path = tmp_path / "diag.csv"
        csv_path.write_text("id,email,notes\n1,a@b.com,ok\n2,c@d.com,ok\n", encoding="utf-8")
        schema = Schema(
            columns={"id": "int", "email": "str", "notes": "str"},
            unique_columns=frozenset({"email"}),
        )
        res = run_repair_pipeline(
            RepairPipelineRequest(source_path=csv_path, mode="dry_run", schema=schema)
        )
        mo = res.receipt.machine_outcome
        assert isinstance(mo, dict)
        assert mo.get("uncovered_columns") == ["notes"]
        assert mo.get("weak_only_columns") == ["email"]
