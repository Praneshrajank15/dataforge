"""DuckDB table-store implementation for local warehouse repair proofs."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dataforge.detectors.base import Schema
from dataforge.domain.premise import authoritative_columns
from dataforge.repairers.base import ProposedFix
from dataforge.safety.cumulative import table_store_write_permitted
from dataforge.safety.filter import SafetyContext
from dataforge.stores.base import StoreApplyReceipt, TableStore, TableStoreError
from dataforge.stores.patch_plan import (
    PatchOperation,
    PatchPlan,
    RowIdentity,
    enforce_plan_write_gates,
)
from dataforge.stores.sql import ensure_safe_relation, quote_identifier, sql_literal
from dataforge.table import Table, TableLike, cell_value, column_names, row_count
from dataforge.transactions.files import source_path_lock
from dataforge.transactions.log import (
    append_applied_event,
    append_created_transaction,
    append_reverted_event,
    load_transaction,
    sha256_bytes,
)
from dataforge.transactions.txn import CellFix, RepairTransaction, generate_txn_id


class DuckDBStore(TableStore):
    """Local DuckDB relation adapter with real apply and rollback."""

    backend = "duckdb"

    def __init__(
        self,
        *,
        database_path: Path,
        relation: str,
        row_identity_columns: tuple[str, ...] = (),
        target: str | None = None,
    ) -> None:
        self.database_path = database_path.resolve()
        self.relation = ensure_safe_relation(relation)
        self.row_identity_columns = row_identity_columns
        self.target = (
            target or f"warehouse://duckdb?database={self.database_path}&relation={relation}"
        )

    def _connect(self, *, read_only: bool) -> Any:
        try:
            import duckdb
        except ImportError as exc:
            raise TableStoreError("DuckDB table-store support requires duckdb.") from exc
        return duckdb.connect(str(self.database_path), read_only=read_only)

    def _order_by_clause(self) -> str:
        if not self.row_identity_columns:
            return ""
        quoted = ", ".join(quote_identifier(column) for column in self.row_identity_columns)
        return f" ORDER BY {quoted}"

    def _read_table_with_nulls(self) -> tuple[Table, list[dict[str, bool]]]:
        """Read the relation deterministically along with per-cell SQL NULL indicators."""
        order_by = self._order_by_clause()
        with self._connect(read_only=True) as connection:
            cursor = connection.execute(f"SELECT * FROM {self.relation}{order_by}")
            columns = [str(item[0]) for item in cursor.description]
            raw_rows = cursor.fetchall()
        null_flags = [
            {col: (val is None) for col, val in zip(columns, raw_row, strict=True)}
            for raw_row in raw_rows
        ]
        table = Table(
            columns,
            (dict(zip(columns, raw_row, strict=True)) for raw_row in raw_rows),
        )
        return table, null_flags

    def read_table(self) -> TableLike:
        """Read the configured relation into the DataForge table surface."""
        table, _ = self._read_table_with_nulls()
        return table

    def _identity_for_row(
        self, table: TableLike, row: int, *, target_column: str | None = None
    ) -> RowIdentity:
        columns = column_names(table)
        if not self.row_identity_columns:
            return RowIdentity(
                kind="unavailable",
                stable=False,
                reason="Warehouse apply requires explicit row identity columns.",
            )
        missing = [column for column in self.row_identity_columns if column not in columns]
        if missing:
            return RowIdentity(
                kind="unavailable",
                columns=self.row_identity_columns,
                stable=False,
                reason="Missing row identity columns: " + ", ".join(missing),
            )
        if target_column is not None and target_column in self.row_identity_columns:
            return RowIdentity(
                kind="unavailable",
                columns=self.row_identity_columns,
                stable=False,
                reason=(
                    f"Refusing to mutate row identity column '{target_column}': "
                    "modifying row-identity keys breaks reversible rollback addressing."
                ),
            )
        return RowIdentity(
            kind="column_values",
            columns=self.row_identity_columns,
            values={column: cell_value(table, row, column) for column in self.row_identity_columns},
            stable=True,
            reason="Explicit row identity columns are present in the relation snapshot.",
        )

    def _where_sql(
        self,
        identity: RowIdentity,
        *,
        column: str | None = None,
        value: str | None = None,
        is_null: bool = False,
    ) -> str:
        clauses = [
            f"{quote_identifier(key)} = {sql_literal(identity.values[key])}"
            for key in identity.columns
        ]
        if column is not None:
            if is_null:
                clauses.append(f"{quote_identifier(column)} IS NULL")
            elif value is not None:
                clauses.append(f"{quote_identifier(column)} = {sql_literal(value)}")
        return " AND ".join(clauses)

    def _expected_sql_variants(
        self, op: PatchOperation
    ) -> tuple[set[str], set[str], set[str], set[str]]:
        """Synthesize the exact allowed SQL statements for one structured PatchOperation."""
        if op.relation != self.relation:
            raise TableStoreError(
                f"Patch operation relation {op.relation!r} does not match store relation {self.relation!r}."
            )
        if op.column in self.row_identity_columns:
            raise TableStoreError(
                f"Patch operation attempts to mutate row identity column {op.column!r}."
            )
        if not op.row_identity.stable or tuple(op.row_identity.columns) != self.row_identity_columns:
            raise TableStoreError(
                f"Patch operation for row {op.row} lacks a valid stable row identity."
            )
        old_null_opts = (False, True) if op.old_value == "" else (False,)
        new_null_opts = (False, True) if op.new_value == "" else (False,)

        allowed_preflight: set[str] = set()
        allowed_forward: set[str] = set()
        allowed_verify: set[str] = set()
        allowed_rollback: set[str] = set()
        col_ident = quote_identifier(op.column)
        for old_is_null in old_null_opts:
            old_where = self._where_sql(
                op.row_identity, column=op.column, value=op.old_value, is_null=old_is_null
            )
            allowed_preflight.add(f"SELECT COUNT(*) FROM {self.relation} WHERE {old_where}")
            old_rhs = "NULL" if old_is_null else sql_literal(op.old_value)
            for new_is_null in new_null_opts:
                new_where = self._where_sql(
                    op.row_identity, column=op.column, value=op.new_value, is_null=new_is_null
                )
                new_rhs = "NULL" if new_is_null else sql_literal(op.new_value)
                allowed_forward.add(
                    f"UPDATE {self.relation} SET {col_ident} = {new_rhs} WHERE {old_where}"
                )
                allowed_verify.add(f"SELECT COUNT(*) FROM {self.relation} WHERE {new_where}")
                allowed_rollback.add(
                    f"UPDATE {self.relation} SET {col_ident} = {old_rhs} WHERE {new_where}"
                )
        return allowed_preflight, allowed_forward, allowed_verify, allowed_rollback

    def _verify_plan_sql_matches_operations(self, plan: PatchPlan) -> None:
        """Refuse any PatchPlan whose SQL strings diverge from its structured operations.

        Closes arbitrary SQL execution via hand-forged PatchPlan payloads or tampered legacy
        v1 journals: only exact statements synthesized from validated identifiers, literals,
        and row-identity predicates may execute against DuckDB.
        """
        if plan.relation != self.relation:
            raise TableStoreError(
                f"Patch plan relation {plan.relation!r} does not match store relation {self.relation!r}."
            )
        op_count = len(plan.operations)
        if (
            len(plan.preflight_probes) != op_count
            or len(plan.forward_sql) != op_count
            or len(plan.verification_queries) != op_count
            or len(plan.rollback_sql) != op_count
        ):
            raise TableStoreError(
                "Patch plan SQL statement counts do not match its structured operations."
            )
        for idx, op in enumerate(plan.operations):
            try:
                preflight_ok, forward_ok, verify_ok, rollback_ok = self._expected_sql_variants(op)
            except ValueError as exc:
                raise TableStoreError(f"Unsafe SQL component in patch operation {idx}: {exc}") from exc
            if plan.preflight_probes[idx] not in preflight_ok:
                raise TableStoreError(
                    f"Patch plan preflight probe {idx} does not match synthesized SQL for operation."
                )
            if plan.forward_sql[idx] not in forward_ok:
                raise TableStoreError(
                    f"Patch plan forward SQL {idx} does not match synthesized SQL for operation."
                )
            if plan.verification_queries[idx] not in verify_ok:
                raise TableStoreError(
                    f"Patch plan verification query {idx} does not match synthesized SQL for operation."
                )
            if plan.rollback_sql[idx] not in rollback_ok:
                raise TableStoreError(
                    f"Patch plan rollback SQL {idx} does not match synthesized SQL for operation."
                )

    def build_patch_plan(
        self,
        fixes: list[ProposedFix],
        *,
        schema: Schema | None,
        safety_verdict: str,
        touched_constraints: tuple[str, ...] = (),
        smt_obligations: tuple[str, ...] = (),
    ) -> PatchPlan:
        """Build SQL patch and rollback statements for verified fixes."""
        authoritative_schema_present = schema is not None
        covered_columns = authoritative_columns(schema)
        table, null_flags = self._read_table_with_nulls()
        operations: list[PatchOperation] = []
        for proposed in fixes:
            fix = proposed.fix
            identity = self._identity_for_row(table, fix.row, target_column=fix.column)
            precondition_sql = forward_sql = rollback_sql = None
            verification_sql: tuple[str, ...] = ()
            if identity.stable:
                old_is_null = (
                    0 <= fix.row < len(null_flags)
                    and null_flags[fix.row].get(fix.column, False)
                    and fix.old_value == ""
                )
                old_where = self._where_sql(
                    identity, column=fix.column, value=fix.old_value, is_null=old_is_null
                )
                new_where = self._where_sql(identity, column=fix.column, value=fix.new_value)
                precondition_sql = f"SELECT COUNT(*) FROM {self.relation} WHERE {old_where}"
                forward_sql = (
                    f"UPDATE {self.relation} SET {quote_identifier(fix.column)} = "
                    f"{sql_literal(fix.new_value)} WHERE {old_where}"
                )
                rollback_rhs = "NULL" if old_is_null else sql_literal(fix.old_value)
                rollback_sql = (
                    f"UPDATE {self.relation} SET {quote_identifier(fix.column)} = "
                    f"{rollback_rhs} WHERE {new_where}"
                )
                verification_sql = (f"SELECT COUNT(*) FROM {self.relation} WHERE {new_where}",)
            operations.append(
                PatchOperation.from_cell_fix(
                    fix,
                    relation=self.relation,
                    row_identity=identity,
                    reason=proposed.reason,
                    confidence=proposed.confidence,
                    provenance=proposed.provenance,
                    precondition_sql=precondition_sql,
                    forward_sql=forward_sql,
                    rollback_sql=rollback_sql,
                    verification_sql=verification_sql,
                )
            )

        # Three distinct causes, three distinct messages. This was a two-way branch that
        # reported "until row identity is configured" whenever apply was unavailable --
        # including when the real cause was that NO proposal survived the repair gates, which
        # is the common case now that `decimal_shift` and `type_mismatch` no longer write. A
        # plan with zero operations and a perfectly good `id` column reported a row-identity
        # problem it did not have, sending the reader to fix configuration that was correct.
        if not operations:
            reason = (
                "DuckDB patch plan has no operations: no proposed repair survived the "
                "gates. Without a declared premise there is nothing to apply."
            )
        elif not all(operation.row_identity.stable for operation in operations):
            reason = "DuckDB patch plan is dry-run only until row identity is configured."
        else:
            reason = "DuckDB patch plan is apply-ready."
        return PatchPlan.new(
            backend=self.backend,
            target=self.target,
            relation=self.relation,
            row_identity_columns=self.row_identity_columns,
            operations=tuple(operations),
            safety_verdict=safety_verdict,
            rows_scanned=row_count(table),
            reason=reason,
            touched_constraints=touched_constraints,
            smt_obligations=smt_obligations,
            audit_metadata={"database": str(self.database_path)},
            authoritative_schema_present=authoritative_schema_present,
            authoritative_columns=tuple(sorted(covered_columns)),
        )

    def _relation_rows(self, connection: Any) -> list[dict[str, str]]:
        order_by = ""
        if self.row_identity_columns:
            quoted = ", ".join(quote_identifier(column) for column in self.row_identity_columns)
            order_by = f" ORDER BY {quoted}"
        cursor = connection.execute(f"SELECT * FROM {self.relation}{order_by}")
        columns = [str(item[0]) for item in cursor.description]
        return [
            {
                column: "" if value is None else str(value)
                for column, value in zip(columns, row, strict=True)
            }
            for row in cursor.fetchall()
        ]

    def _snapshot_payload_bytes(self, rows: list[dict[str, str]], plan: PatchPlan) -> bytes:
        """Serialize a relation state in the canonical snapshot shape.

        Factored out of :meth:`_snapshot_bytes` so ``revert_transaction`` can rebuild the
        *same* byte shape from the post-revert relation and compare its digest against
        ``transaction.source_sha256``. Without a single serializer the two sides would be
        comparing different encodings of the same rows, which is how a hash check becomes
        theatre.
        """
        payload = {
            "schema_version": "table_store_snapshot_v1",
            "backend": self.backend,
            "target": self.target,
            "relation": self.relation,
            "patch_plan_sha256": plan.sha256(),
            "rows": rows,
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")

    @staticmethod
    def _post_state_sha256(rows: list[dict[str, str]]) -> str:
        """Digest the relation in the shape ``apply_patch_plan`` records as ``post_sha256``.

        Deliberately a different shape from :meth:`_snapshot_payload_bytes`: the post-state
        digest covers only the rows, while the snapshot digest covers the rows plus the
        header identifying which relation and plan they belong to. Both are needed, and
        conflating them would make one of the two revert checks always fail.
        """
        return sha256_bytes(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode("utf-8"))

    def _snapshot_bytes(self, plan: PatchPlan) -> bytes:
        with self._connect(read_only=True) as connection:
            rows = self._relation_rows(connection)
        return self._snapshot_payload_bytes(rows, plan)

    def _write_snapshot(self, state_root: Path, txn_id: str, payload: bytes) -> Path:
        snapshot_path = state_root.resolve() / ".dataforge" / "snapshots" / f"{txn_id}.bin"
        snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with snapshot_path.open("xb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        except FileExistsError as exc:
            raise TableStoreError(f"Transaction snapshot already exists: {snapshot_path}") from exc
        return snapshot_path

    def _execute_scalar_int(self, connection: Any, sql: str) -> int:
        value = connection.execute(sql).fetchone()[0]
        return int(value)

    def _execute_dml_rows_changed(self, connection: Any, sql: str) -> int:
        """Execute a DML statement and return how many rows it actually changed.

        DuckDB returns the changed-row count as the single result value of a DML
        statement; ``cursor.rowcount`` is ``-1`` and unusable. Verified against DuckDB
        directly rather than assumed: ``UPDATE ... WHERE id=99`` on an absent id returns
        ``[(0,)]``, which is precisely the silent no-op this method exists to expose.
        """
        result = connection.execute(sql).fetchall()
        if not result or not result[0]:
            raise TableStoreError(f"DML statement returned no changed-row count: {sql}")
        return int(result[0][0])

    def apply_patch_plan(
        self,
        plan: PatchPlan,
        *,
        state_root: Path | None = None,
        allow_unproven_autoapply: bool = False,
        batch_context: SafetyContext | None = None,
    ) -> StoreApplyReceipt:
        """Apply a verified DuckDB patch plan inside a transaction."""
        # Both volume budgets now hold on the DuckDB backend:
        # 1. Single-batch disposition (`evaluate_batch_disposition` in `stores/repair.py`).
        # 2. Cross-run cumulative exposure (`table_store_write_permitted` below), backed by
        #    recording per-cell `fixes` on `RepairTransaction` and reading `patch_plan` in
        #    `safety/cumulative.py`.
        if plan.backend != self.backend:
            raise TableStoreError(f"Patch plan backend {plan.backend!r} does not match DuckDB.")
        enforce_plan_write_gates(plan, allow_unproven_autoapply=allow_unproven_autoapply)
        self._verify_plan_sql_matches_operations(plan)
        state_dir = (state_root or self.database_path.parent).resolve()
        cells_now = len({(op.row, op.column) for op in plan.operations})
        with source_path_lock(self.database_path):
            permitted, _, refusal = table_store_write_permitted(
                state_root=state_dir,
                backend=self.backend,
                database=str(self.database_path),
                relation=self.relation,
                additional_cells=cells_now,
                context=batch_context,
            )
            if not permitted and refusal is not None:
                raise TableStoreError(refusal)
            txn_id = generate_txn_id()
            with self._connect(read_only=True) as connection:
                pre_rows = self._relation_rows(connection)
            snapshot_bytes = self._snapshot_payload_bytes(pre_rows, plan)
            snapshot_path = self._write_snapshot(state_dir, txn_id, snapshot_bytes)
            transaction = RepairTransaction(
                txn_id=txn_id,
                created_at=datetime.now(UTC),
                source_path=self.target,
                source_sha256=sha256_bytes(snapshot_bytes),
                source_snapshot_path=str(snapshot_path),
                fixes=[
                    CellFix(
                        row=op.row,
                        column=op.column,
                        old_value=op.old_value,
                        new_value=op.new_value,
                        detector_id=op.detector_id,
                        operation=op.operation,
                    )
                    for op in plan.operations
                ],
                applied=False,
                source_kind="table_store",
                backend=self.backend,
                patch_plan=plan.model_dump(mode="json"),
            )
            try:
                log_path = append_created_transaction(transaction, log_root=state_dir)
            except Exception:
                snapshot_path.unlink(missing_ok=True)
                raise

            with self._connect(read_only=False) as connection:
                committed = False
                try:
                    connection.execute("BEGIN TRANSACTION")
                    for sql in plan.preflight_probes:
                        if self._execute_scalar_int(connection, sql) != 1:
                            raise TableStoreError(
                                f"Preflight probe did not match exactly one row: {sql}"
                            )
                    for sql in plan.forward_sql:
                        changed = self._execute_dml_rows_changed(connection, sql)
                        if changed != 1:
                            raise TableStoreError(
                                f"Forward statement changed {changed} row(s) instead of exactly one: {sql}"
                            )
                    for sql in plan.verification_queries:
                        if self._execute_scalar_int(connection, sql) != 1:
                            raise TableStoreError(f"Verification query failed: {sql}")
                    post_rows = self._relation_rows(connection)
                    if len(post_rows) != len(pre_rows) or (
                        pre_rows and list(post_rows[0].keys()) != list(pre_rows[0].keys())
                    ):
                        raise TableStoreError(
                            "DuckDB apply violated table row/column conservation."
                        )
                    post_sha256 = self._post_state_sha256(post_rows)
                    connection.execute("COMMIT")
                    committed = True
                except Exception:
                    if not committed:
                        connection.execute("ROLLBACK")
                    raise
            append_applied_event(log_path, txn_id, post_sha256=post_sha256)

        return StoreApplyReceipt(
            ok=True,
            txn_id=txn_id,
            backend=self.backend,
            target=self.target,
            patch_plan_sha256=plan.sha256(),
            post_state_sha256=post_sha256,
            reason=f"Applied {len(plan.operations)} DuckDB operation(s).",
        )

    def revert_transaction(self, transaction: RepairTransaction, *, log_path: Path) -> str:
        """Roll back a recorded DuckDB transaction, verifying that it actually restored.

        Returns the digest of the restored relation, in the same shape as
        ``transaction.source_sha256``, so a caller can report what was restored rather
        than reporting ``null``.

        Until 2026-08-29 this method fired ``plan.rollback_sql`` blind. Three checks the
        CSV path has had all along were absent, and each covers a failure that reported
        success:

        * **No pre-revert post-state check.** If anything else changed the relation after
          apply, the rollback's ``WHERE`` clauses no longer describe reality.
        * **No rows-changed assertion.** A rollback ``UPDATE`` matching zero rows is
          indistinguishable from one matching its row -- verified against DuckDB, which
          returns ``[(0,)]`` -- so the revert silently no-ops and
          ``append_reverted_event`` records it as done.
        * **No post-revert integrity check.** Nothing compared the result against the
          snapshot, which is why ``dataforge revert --json`` reported
          ``restored_source_sha256: null`` beside ``ok: true`` and
          ``audit_verdict: verified`` in ``docs/evidence/dbt_duckdb/commands.log``.

        The snapshot needed to close the third gap was already being written and fsynced
        on every apply (:meth:`_snapshot_bytes`, a full serialization of the relation) and
        never read by anything: ``transactions/revert.py`` returns for
        ``source_kind == "table_store"`` eight lines before its only reader. So the
        missing verification and the unread snapshot were one defect seen from two ends,
        and closing it costs no new I/O.
        """
        if transaction.patch_plan is None:
            raise TableStoreError("Table-store transaction is missing its patch plan.")
        plan = PatchPlan.model_validate(transaction.patch_plan)
        if plan.backend != self.backend:
            raise TableStoreError(f"Patch plan backend {plan.backend!r} does not match DuckDB.")
        self._verify_plan_sql_matches_operations(plan)

        expected_rows = self._snapshot_rows(transaction, plan)

        with source_path_lock(self.database_path), self._connect(read_only=False) as connection:
            committed = False
            try:
                connection.execute("BEGIN TRANSACTION")

                if transaction.post_sha256 is not None:
                    current = self._post_state_sha256(self._relation_rows(connection))
                    if current != transaction.post_sha256:
                        raise TableStoreError(
                            "Refusing to revert because the relation no longer matches the "
                            "recorded post-state hash. The table may have been modified after "
                            "apply, so the recorded rollback statements no longer describe it."
                        )

                for sql in reversed(plan.rollback_sql):
                    changed = self._execute_dml_rows_changed(connection, sql)
                    if changed != 1:
                        raise TableStoreError(
                            f"Rollback statement changed {changed} row(s) instead of exactly "
                            f"one, so the revert is not the inverse of the apply: {sql}"
                        )

                restored_rows = self._relation_rows(connection)
                restored_sha256 = sha256_bytes(self._snapshot_payload_bytes(restored_rows, plan))
                if restored_rows != expected_rows:
                    raise TableStoreError(
                        "Revert failed integrity verification: the restored relation does not "
                        f"match the snapshot recorded for transaction '{transaction.txn_id}'."
                    )
                if restored_sha256 != transaction.source_sha256:
                    raise TableStoreError(
                        "Revert failed integrity verification: the restored relation digest "
                        f"does not match the recorded source digest for '{transaction.txn_id}'."
                    )

                connection.execute("COMMIT")
                committed = True
            except Exception:
                if not committed:
                    connection.execute("ROLLBACK")
                raise
            append_reverted_event(log_path, transaction.txn_id)

        return restored_sha256

    def _snapshot_rows(
        self, transaction: RepairTransaction, plan: PatchPlan
    ) -> list[dict[str, str]]:
        """Load and validate the recorded snapshot's rows.

        The snapshot is the only record of the pre-apply state, so a revert that cannot
        read it must refuse rather than proceed unverified -- proceeding is what produced
        a ``verified`` audit verdict next to a null restored digest.
        """
        recorded = transaction.source_snapshot_path
        if not recorded:
            raise TableStoreError(
                f"Transaction '{transaction.txn_id}' records no source snapshot, so a revert "
                "cannot be verified."
            )
        snapshot_path = Path(recorded)
        if not snapshot_path.is_file():
            raise TableStoreError(
                f"Source snapshot '{recorded}' does not exist, so a revert cannot be verified."
            )
        snapshot_bytes = snapshot_path.read_bytes()
        if sha256_bytes(snapshot_bytes) != transaction.source_sha256:
            raise TableStoreError(
                f"Source snapshot '{recorded}' does not match the recorded source digest, so it "
                "cannot be trusted as the pre-apply state."
            )
        payload = json.loads(snapshot_bytes.decode("utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
            raise TableStoreError(f"Source snapshot '{recorded}' is not a table-store snapshot.")
        recorded_plan_sha = payload.get("patch_plan_sha256")
        if recorded_plan_sha != plan.sha256():
            raise TableStoreError(
                f"Source snapshot '{recorded}' was taken for a different patch plan."
            )
        rows: list[dict[str, str]] = [
            {str(key): str(value) for key, value in row.items()}
            for row in payload["rows"]
            if isinstance(row, dict)
        ]
        return rows


def load_duckdb_transaction(log_path: Path) -> tuple[DuckDBStore, RepairTransaction]:
    """Load a DuckDB table-store transaction and recreate its store."""
    transaction = load_transaction(log_path)
    if transaction.patch_plan is None:
        raise TableStoreError("Transaction is missing a patch plan.")
    plan = PatchPlan.model_validate(transaction.patch_plan)
    database = plan.audit_metadata.get("database")
    if not database:
        raise TableStoreError("DuckDB transaction is missing database metadata.")
    return (
        DuckDBStore(
            database_path=Path(database),
            relation=plan.relation,
            row_identity_columns=plan.row_identity_columns,
            target=plan.target,
        ),
        transaction,
    )
