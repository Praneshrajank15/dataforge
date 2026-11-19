"""Transaction discovery and safe artifact retention/garbage collection.

Operators running DataForge repeatedly over weeks accumulate ``.dataforge/transactions/*.jsonl``,
``.dataforge/snapshots/*.bin``, and ``.dataforge/staging/profile_*.json`` files.

Safety invariant:
    **Never** delete a snapshot or journal belonging to an **active (applied, unreverted)**
    or **corrupt** transaction. Only snapshots of already-reverted transactions and old
    staging files are eligible for pruning, and pruning defaults to ``apply=False`` (dry-run).
"""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from dataforge.transactions.log import TransactionLogError, load_transaction

TransactionStatus = Literal["active", "reverted", "dry_run_only", "corrupt"]


class TransactionSummary(BaseModel):
    """Operator-facing summary of one recorded transaction journal."""

    txn_id: str
    log_path: str
    source_path: str | None = None
    source_kind: str | None = None
    created_at: datetime | None = None
    applied: bool = False
    reverted_at: datetime | None = None
    fixes_count: int = Field(default=0, ge=0)
    snapshot_path: str | None = None
    snapshot_exists: bool = False
    snapshot_bytes: int = Field(default=0, ge=0)
    status: TransactionStatus
    error: str | None = None

    model_config = {"frozen": True}


class GcCandidate(BaseModel):
    """One artifact file eligible for safe reclamation."""

    path: str
    kind: Literal["reverted_snapshot", "staging_file"]
    size_bytes: int = Field(ge=0)
    age_days: float = Field(ge=0.0)
    txn_id: str | None = None

    model_config = {"frozen": True}


class GcReport(BaseModel):
    """Result of previewing or executing safe DataForge artifact garbage collection."""

    search_root: str
    applied: bool
    older_than_days: float = Field(ge=0.0)
    protected_active_snapshots: int = Field(ge=0)
    candidates: tuple[GcCandidate, ...] = Field(default_factory=tuple)
    removed_count: int = Field(default=0, ge=0)
    reclaimed_bytes: int = Field(default=0, ge=0)

    model_config = {"frozen": True}


def list_transactions(search_root: Path | None = None) -> list[TransactionSummary]:
    """Discover and summarize all DataForge transaction logs under ``search_root``."""
    root = (search_root or Path.cwd()).resolve()
    summaries: list[TransactionSummary] = []
    seen: set[Path] = set()
    for log_path in sorted(root.rglob("*.jsonl")):
        if log_path.parent.name != "transactions" or log_path.parent.parent.name != ".dataforge":
            continue
        resolved = log_path.resolve()
        if resolved in seen or not resolved.is_relative_to(root) or not resolved.is_file():
            continue
        seen.add(resolved)
        try:
            txn = load_transaction(resolved)
        except (TransactionLogError, OSError, ValueError) as exc:
            summaries.append(
                TransactionSummary(
                    txn_id=resolved.stem,
                    log_path=str(resolved),
                    status="corrupt",
                    error=str(exc),
                )
            )
            continue

        snap_path = Path(txn.source_snapshot_path)
        snap_exists = snap_path.is_file()
        snap_bytes = snap_path.stat().st_size if snap_exists else 0
        if txn.reverted_at is not None:
            status: TransactionStatus = "reverted"
        elif txn.applied:
            status = "active"
        else:
            status = "dry_run_only"
        summaries.append(
            TransactionSummary(
                txn_id=txn.txn_id,
                log_path=str(resolved),
                source_path=txn.source_path,
                source_kind=txn.source_kind,
                created_at=txn.created_at,
                applied=txn.applied,
                reverted_at=txn.reverted_at,
                fixes_count=len(txn.fixes),
                snapshot_path=str(snap_path),
                snapshot_exists=snap_exists,
                snapshot_bytes=snap_bytes,
                status=status,
            )
        )

    summaries.sort(
        key=lambda item: (item.created_at.timestamp() if item.created_at else 0.0, item.txn_id),
        reverse=True,
    )
    return summaries


def prune_artifacts(
    search_root: Path | None = None,
    *,
    prune_reverted: bool = True,
    prune_staging: bool = True,
    older_than_days: float = 0.0,
    apply: bool = False,
) -> GcReport:
    """Preview or safely delete reverted snapshots and old staging files under ``search_root``.

    Active (unreverted) snapshots and all transaction JSONL journals are ALWAYS preserved.
    """
    if older_than_days < 0:
        raise ValueError("older_than_days must be non-negative.")

    root = (search_root or Path.cwd()).resolve()
    now = time.time()
    min_age_seconds = older_than_days * 86_400.0

    summaries = list_transactions(root)
    protected_active = 0
    protected_paths: set[Path] = set()
    candidates: list[GcCandidate] = []
    seen_candidates: set[Path] = set()

    for summary in summaries:
        if summary.snapshot_path is None:
            continue
        snap = Path(summary.snapshot_path)
        if summary.status in {"active", "corrupt"}:
            if summary.snapshot_exists:
                protected_active += 1
                protected_paths.add(snap.resolve())
            continue
        if (
            prune_reverted
            and summary.status == "reverted"
            and summary.snapshot_exists
            and not snap.is_symlink()
        ):
            resolved_snap = snap.resolve()
            if not resolved_snap.is_relative_to(root) or resolved_snap in protected_paths:
                continue
            stat = resolved_snap.stat()
            age_seconds = max(0.0, now - stat.st_mtime)
            if age_seconds >= min_age_seconds and resolved_snap not in seen_candidates:
                seen_candidates.add(resolved_snap)
                candidates.append(
                    GcCandidate(
                        path=str(resolved_snap),
                        kind="reverted_snapshot",
                        size_bytes=stat.st_size,
                        age_days=round(age_seconds / 86_400.0, 4),
                        txn_id=summary.txn_id,
                    )
                )

    if prune_staging:
        for staged in sorted(root.rglob("profile_*.json")):
            if staged.parent.name != "staging" or staged.parent.parent.name != ".dataforge":
                continue
            if staged.is_symlink() or not staged.is_file():
                continue
            resolved_staged = staged.resolve()
            if not resolved_staged.is_relative_to(root) or resolved_staged in seen_candidates:
                continue
            stat = resolved_staged.stat()
            age_seconds = max(0.0, now - stat.st_mtime)
            if age_seconds >= min_age_seconds:
                seen_candidates.add(resolved_staged)
                candidates.append(
                    GcCandidate(
                        path=str(resolved_staged),
                        kind="staging_file",
                        size_bytes=stat.st_size,
                        age_days=round(age_seconds / 86_400.0, 4),
                    )
                )

    removed_count = 0
    reclaimed_bytes = 0
    if apply:
        for candidate in candidates:
            target = Path(candidate.path)
            if target in protected_paths or target.is_symlink():
                continue
            if target.is_file():
                target.unlink()
                removed_count += 1
                reclaimed_bytes += candidate.size_bytes
    else:
        reclaimed_bytes = sum(c.size_bytes for c in candidates)

    return GcReport(
        search_root=str(root),
        applied=apply,
        older_than_days=older_than_days,
        protected_active_snapshots=protected_active,
        candidates=tuple(candidates),
        removed_count=removed_count,
        reclaimed_bytes=reclaimed_bytes,
    )
