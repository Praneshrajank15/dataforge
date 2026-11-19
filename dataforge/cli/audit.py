"""CLI subcommand: ``dataforge audit <txn_id>`` plus transaction listing and safe GC."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from dataforge.transactions import TransactionAuditVerdict, verify_transaction_log
from dataforge.transactions.gc import list_transactions, prune_artifacts

_console = Console(stderr=True)


def audit(
    txn_id: Annotated[
        str | None,
        typer.Argument(help="Transaction identifier to audit (omit when using --list or --gc)."),
    ] = None,
    search_root: Annotated[
        Path | None,
        typer.Option(
            "--search-root",
            help="Root directory used to locate transaction logs and artifacts.",
            exists=True,
            file_okay=False,
            dir_okay=True,
            readable=True,
        ),
    ] = None,
    log_path: Annotated[
        Path | None,
        typer.Option(
            "--log-path",
            help="Explicit JSONL transaction log path.",
            exists=True,
            file_okay=True,
            dir_okay=False,
            readable=True,
        ),
    ] = None,
    list_all: Annotated[
        bool,
        typer.Option("--list", help="List all recorded transactions under the search root."),
    ] = False,
    gc: Annotated[
        bool,
        typer.Option(
            "--gc",
            help="Preview (default) or prune reverted snapshots and staging files. Active snapshots are never deleted.",
        ),
    ] = False,
    prune_reverted: Annotated[
        bool,
        typer.Option(
            "--prune-reverted/--no-prune-reverted",
            help="Include snapshots of already-reverted transactions during --gc.",
        ),
    ] = True,
    prune_staging: Annotated[
        bool,
        typer.Option(
            "--prune-staging/--no-prune-staging",
            help="Include .dataforge/staging/profile_*.json files during --gc.",
        ),
    ] = True,
    older_than_days: Annotated[
        float,
        typer.Option(
            "--older-than-days",
            min=0.0,
            help="Only prune eligible --gc artifacts older than this many days.",
        ),
    ] = 0.0,
    delete_gc: Annotated[
        bool,
        typer.Option(
            "--delete",
            help="Execute deletions during --gc (without --delete, --gc is a dry-run preview).",
        ),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print output as JSON."),
    ] = False,
) -> None:
    """Verify a transaction log's local hash chain, list transactions, or run safe artifact GC."""
    if list_all:
        summaries = list_transactions(search_root=search_root)
        if json_output:
            typer.echo(
                json.dumps(
                    {
                        "count": len(summaries),
                        "transactions": [item.model_dump(mode="json") for item in summaries],
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            raise typer.Exit(code=0)
        table = Table(title=f"DataForge Transactions ({len(summaries)})")
        table.add_column("Transaction ID")
        table.add_column("Status")
        table.add_column("Fixes", justify="right")
        table.add_column("Snapshot Bytes", justify="right")
        table.add_column("Source", overflow="fold")
        for item in summaries:
            table.add_row(
                item.txn_id,
                item.status,
                str(item.fixes_count),
                str(item.snapshot_bytes) if item.snapshot_exists else "n/a",
                item.source_path or item.error or "",
            )
        Console().print(table)
        raise typer.Exit(code=0)

    if gc:
        gc_report = prune_artifacts(
            search_root=search_root,
            prune_reverted=prune_reverted,
            prune_staging=prune_staging,
            older_than_days=older_than_days,
            apply=delete_gc,
        )
        if json_output:
            typer.echo(json.dumps(gc_report.model_dump(mode="json"), indent=2, sort_keys=True))
            raise typer.Exit(code=0)
        mode_label = "Applied GC" if gc_report.applied else "GC Dry-Run Preview"
        body = (
            f"Root: {gc_report.search_root}\n"
            f"Protected active snapshots: {gc_report.protected_active_snapshots}\n"
            f"Eligible artifacts: {len(gc_report.candidates)}\n"
            f"Removed: {gc_report.removed_count}\n"
            f"Bytes {'reclaimed' if gc_report.applied else 'reclaimable'}: {gc_report.reclaimed_bytes}"
        )
        if not gc_report.applied and gc_report.candidates:
            body += "\n\nRe-run with --gc --delete to remove eligible artifacts."
        Console().print(Panel(body, title=mode_label, style="cyan"))
        raise typer.Exit(code=0)

    if txn_id is None and log_path is None:
        _console.print(
            "[red]Missing transaction identifier.[/red] Pass <txn_id>, --log-path, --list, or --gc."
        )
        raise typer.Exit(code=2)

    report = verify_transaction_log(txn_id, log_path=log_path, search_root=search_root)
    if json_output:
        typer.echo(json.dumps(report.model_dump(mode="json"), indent=2, sort_keys=True))
    else:
        style = "green" if report.verdict == TransactionAuditVerdict.VERIFIED else "red"
        body = (
            f"Verdict: [bold]{report.verdict.value}[/bold]\n"
            f"Transaction: {report.txn_id or txn_id}\n"
            f"Events: {report.event_count}\n"
            f"Head SHA-256: {report.head_sha256 or 'n/a'}"
        )
        if report.errors:
            body += "\n\n" + "\n".join(f"- {error}" for error in report.errors)
        _console.print(Panel(body, title="Transaction Audit", style=style))

    if report.verdict == TransactionAuditVerdict.VERIFIED:
        raise typer.Exit(code=0)
    if report.verdict == TransactionAuditVerdict.LEGACY_UNVERIFIED:
        raise typer.Exit(code=1)
    raise typer.Exit(code=2)
