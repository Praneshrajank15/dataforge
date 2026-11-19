"""CLI subcommand: ``dataforge verify-apply <path> --fixes <json> [--dry-run | --apply]``.

The verification-layer entry: an external actor (agent, tool, or human) supplies
proposed cell fixes as JSON, and DataForge proves each one through the same
safety + verifier gate as an internal repair, applying only the proven ones inside
a reversible, certified transaction.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer
from rich.console import Console
from rich.panel import Panel

from dataforge.cli.common import load_schema, resolve_cli_path
from dataforge.cli.emit import attest_result, result_json, write_attestation
from dataforge.detectors.base import Schema
from dataforge.gazetteer import ReferenceGazetteer
from dataforge.schema_inference import ConstraintReviewArtifact, load_constraint_review_artifact
from dataforge.ui.outcome import render_triage_clusters
from dataforge.ui.repair_diff import render_repair_diff
from dataforge.ui.trust_vocab import humanize_review_reason

if TYPE_CHECKING:
    from dataforge.engine.repair import ExternalFix

_console = Console(stderr=True)


def _report_attestation(
    attest_out: Path | None,
    attest_error: str | None,
    output_console: Console,
) -> None:
    """Say where the proof went, or why it did not exist.

    A user who passed ``--attest-out`` and sees no mention of it cannot tell success from
    silence. Reporting the withholding reason matters more than reporting the success: the
    common case is a dry run, where the correct answer is "nothing was applied, so there is
    no post-state to attest" and the remedy is ``--apply``.
    """
    if attest_out is None:
        return
    if attest_error is None:
        output_console.print(f"[dim]Attestation written to: {attest_out}[/dim]")
        output_console.print(f"[dim]Verify with: dataforge attest verify {attest_out}[/dim]")
        return
    output_console.print(f"[yellow]No attestation written: {attest_error}[/yellow]")


def _print_error(message: str, *, hint: str | None = None) -> None:
    """Render a rich-formatted CLI error."""
    body = f"[bold red]{message}[/bold red]"
    if hint:
        body = f"{body}\n\n[dim]{hint}[/dim]"
    _console.print(Panel(body, title="Verify-Apply Error", style="red"))


def _resolve_schema(schema_path: Path | None) -> Schema | None:
    """Resolve an optional schema path into a parsed Schema."""
    if schema_path is None:
        return None
    resolved = resolve_cli_path(schema_path)
    if not resolved.exists():
        raise typer.BadParameter(f"Schema file '{schema_path}' does not exist.")
    return load_schema(resolved)


def _resolve_constraints(
    constraints_path: Path | None,
) -> tuple[ConstraintReviewArtifact | None, str | None]:
    """Resolve an optional reviewed constraints artifact."""
    if constraints_path is None:
        return None, None
    resolved = resolve_cli_path(constraints_path)
    if not resolved.exists():
        raise typer.BadParameter(f"Constraints file '{constraints_path}' does not exist.")
    return load_constraint_review_artifact(resolved)


def _resolve_gazetteer(
    gazetteer_path: Path | None,
    key_columns: list[str] | None,
    value_columns: list[str] | None,
) -> ReferenceGazetteer | None:
    """Resolve an optional ReferenceGazetteer CSV."""
    if gazetteer_path is None:
        return None
    resolved = resolve_cli_path(gazetteer_path)
    if not resolved.exists():
        raise typer.BadParameter(f"Gazetteer file '{gazetteer_path}' does not exist.")
    return ReferenceGazetteer.from_csv(
        resolved,
        key_columns=key_columns or None,
        value_columns=value_columns or None,
    )


def _load_fixes(fixes_path: str) -> list[ExternalFix]:
    """Load externally-proposed fixes from a JSON file or stdin ('-')."""
    from dataforge.engine.repair import ExternalFix

    if fixes_path == "-":
        raw = sys.stdin.read()
    else:
        resolved = resolve_cli_path(Path(fixes_path))
        if not resolved.exists():
            raise typer.BadParameter(f"Fixes file '{fixes_path}' does not exist.")
        raw = resolved.read_text(encoding="utf-8")
    try:
        payload: Any = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"--fixes is not valid JSON: {exc}") from exc
    if isinstance(payload, dict) and "fixes" in payload:
        payload = payload["fixes"]
    if not isinstance(payload, list):
        raise typer.BadParameter(
            "--fixes must be a JSON array of {row, column, new_value, expected_old_value?} objects."
        )
    fixes: list[ExternalFix] = []
    for index, spec in enumerate(payload):
        if not isinstance(spec, dict):
            raise typer.BadParameter(f"Fix #{index} is not a JSON object.")
        try:
            fix_kwargs: dict[str, Any] = {
                "column": str(spec["column"]),
                "new_value": str(spec["new_value"]),
                "expected_old_value": (
                    None
                    if spec.get("expected_old_value") is None
                    else str(spec["expected_old_value"])
                ),
            }
            if "row" in spec and spec["row"] is not None:
                fix_kwargs["row"] = int(spec["row"])
            if "where" in spec and spec["where"] is not None:
                if not isinstance(spec["where"], dict):
                    raise typer.BadParameter(f"Fix #{index} 'where' must be a JSON object.")
                fix_kwargs["where"] = {str(k): str(v) for k, v in spec["where"].items()}
            fixes.append(ExternalFix(**fix_kwargs))
        except (KeyError, ValueError) as exc:
            raise typer.BadParameter(f"Fix #{index} is invalid: {exc}.") from exc
    if not fixes:
        raise typer.BadParameter("--fixes contained no fixes.")
    return fixes


def verify_apply(
    path: Annotated[
        str,
        typer.Argument(help="Path to the CSV file to verify externally-proposed fixes against."),
    ],
    fixes: Annotated[
        str,
        typer.Option(
            "--fixes",
            help="Path to a JSON file (or '-' for stdin) with an array of "
            "{row, column, new_value, expected_old_value?} fixes.",
        ),
    ],
    schema: Annotated[
        Path | None,
        typer.Option("--schema", help="Path to a YAML/JSON schema file with column types and FDs."),
    ] = None,
    constraints: Annotated[
        Path | None,
        typer.Option(
            "--constraints",
            help="Path to a reviewed constraints artifact from profile --constraints-out.",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Verify and report without changing the file."),
    ] = False,
    apply: Annotated[
        bool,
        typer.Option("--apply", help="Apply proven fixes and record a reversible transaction."),
    ] = False,
    proposer: Annotated[
        str,
        typer.Option(
            "--proposer",
            help="Attribution recorded on the receipt and in the attestation's predicate.",
        ),
    ] = "external",
    confirm_untrusted_write: Annotated[
        bool,
        typer.Option(
            "--confirm-untrusted-write",
            help="Confirm ONLY the untrusted-origin write rule (NO_UNCONFIRMED_LLM_WRITE) while "
            "keeping volume caps, aggregate guards, and prompt-injection checks active. Preferred "
            "over the blanket --confirm-escalations alias.",
        ),
    ] = False,
    confirm_high_volume: Annotated[
        bool,
        typer.Option(
            "--confirm-high-volume",
            help="Confirm batches or cumulative writes exceeding the 100-cell blast-radius cap.",
        ),
    ] = False,
    confirm_aggregate_break: Annotated[
        bool,
        typer.Option(
            "--confirm-aggregate-break",
            help="Confirm writes targeting aggregate-sensitive source columns.",
        ),
    ] = False,
    confirm_injection_text: Annotated[
        bool,
        typer.Option(
            "--confirm-injection-text",
            help="Confirm writes containing prompt-injection-like text.",
        ),
    ] = False,
    confirm_escalations: Annotated[
        bool,
        typer.Option(
            "--confirm-escalations",
            help="Deprecated blanket alias confirming all four soft escalation rules at once. "
            "Prefer --confirm-untrusted-write.",
        ),
    ] = False,
    allow_unproven: Annotated[
        bool,
        typer.Option(
            "--allow-unproven",
            help="Opt in to applying fixes that are only plausibility-verified (no authoritative "
            "schema). Recorded honestly as not proven. Off by default.",
        ),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print the repair result as JSON."),
    ] = False,
    attest_out: Annotated[
        Path | None,
        typer.Option(
            "--attest-out",
            help="Write the portable attestation to this path so the proof can leave the machine.",
        ),
    ] = None,
    gazetteer: Annotated[
        Path | None,
        typer.Option(
            "--gazetteer",
            help="Path to a governed reference gazetteer CSV for deterministic key->value lookup.",
        ),
    ] = None,
    gazetteer_key: Annotated[
        list[str] | None,
        typer.Option(
            "--gazetteer-key",
            help="Key column(s) in the reference gazetteer CSV (defaults to first column).",
        ),
    ] = None,
    gazetteer_value: Annotated[
        list[str] | None,
        typer.Option(
            "--gazetteer-value",
            help="Value column(s) in the reference gazetteer CSV (defaults to remaining columns).",
        ),
    ] = None,
) -> None:
    """Verify externally-proposed fixes through the shared gate and apply the proven ones."""
    if dry_run == apply:
        _print_error(
            "Choose exactly one of --dry-run or --apply.",
            hint="Example: dataforge verify-apply data.csv --fixes fixes.json --dry-run",
        )
        raise typer.Exit(code=2)

    try:
        from dataforge.stores import is_table_store_uri

        parsed_schema = _resolve_schema(schema)
        resolved_schema_path = resolve_cli_path(schema) if schema is not None else None
        constraints_artifact, _constraints_sha256 = _resolve_constraints(constraints)
        resolved_gazetteer = _resolve_gazetteer(gazetteer, gazetteer_key, gazetteer_value)
        external_fixes = _load_fixes(fixes)
        is_warehouse = is_table_store_uri(path)
        resolved_path = Path(path) if is_warehouse else resolve_cli_path(Path(path))
        if not is_warehouse and not resolved_path.exists():
            raise typer.BadParameter(f"CSV file '{path}' does not exist.")
    except Exception as exc:
        _print_error(str(exc))
        raise typer.Exit(code=2) from exc

    try:
        if is_warehouse:
            from dataforge.stores import run_table_store_verify_and_apply, store_from_uri

            default_id = (
                tuple(sorted(parsed_schema.primary_key_columns))
                if parsed_schema is not None and parsed_schema.primary_key_columns
                else ()
            )
            store = store_from_uri(path, row_ids=default_id)
            result = run_table_store_verify_and_apply(
                store,
                external_fixes,
                mode="apply" if apply else "dry_run",
                schema=parsed_schema,
                constraints=constraints_artifact,
                proposer=proposer,
                confirm_untrusted_write=confirm_untrusted_write,
                confirm_high_volume=confirm_high_volume,
                confirm_aggregate_break=confirm_aggregate_break,
                confirm_injection_text=confirm_injection_text,
                confirm_escalations=confirm_escalations,
                allow_unproven_autoapply=allow_unproven,
                gazetteer=resolved_gazetteer,
            )
            attest_source_path = getattr(store, "database_path", Path.cwd())
        else:
            from dataforge.engine.repair import VerifyAndApplyRequest, verify_and_apply

            result = verify_and_apply(
                VerifyAndApplyRequest(
                    source_path=resolved_path,
                    fixes=external_fixes,
                    mode="apply" if apply else "dry_run",
                    schema=parsed_schema,
                    constraints=constraints_artifact,
                    constraints_artifact_sha256=_constraints_sha256,
                    proposer=proposer,
                    confirm_untrusted_write=confirm_untrusted_write,
                    confirm_high_volume=confirm_high_volume,
                    confirm_aggregate_break=confirm_aggregate_break,
                    confirm_injection_text=confirm_injection_text,
                    confirm_escalations=confirm_escalations,
                    allow_unproven_autoapply=allow_unproven,
                    gazetteer=resolved_gazetteer,
                )
            )
            attest_source_path = resolved_path
    except Exception as exc:
        _print_error(
            f"Failed to apply external fixes: {exc}" if apply else f"Failed to verify: {exc}",
            hint="The source file was restored to its pre-apply bytes." if apply else None,
        )
        raise typer.Exit(code=1 if apply else 2) from exc

    # The proof is emitted here, on the guardrail path, because this is the surface built for
    # an untrusted proposer: its consumers exist for the evidence, not for the exit code. Only
    # computed when a consumer asked for it -- attesting hashes the result file, and the human
    # who passed neither --json nor --attest-out has not asked to pay for it.
    attestation = (
        attest_result(result, source_path=attest_source_path, schema_path=resolved_schema_path)
        if (json_output or attest_out is not None)
        else None
    )
    attest_error = (
        write_attestation(attestation, resolve_cli_path(attest_out))
        if attest_out is not None and attestation is not None
        else None
    )

    if json_output:
        typer.echo(result_json(result, attestation=attestation))
        raise typer.Exit(code=0 if result.receipt.applied else 1)

    output_console = Console()
    render_repair_diff(result.fixes, output_console, file_path=str(resolved_path))

    held = result.receipt.suggested_fixes
    if held:
        reason_counts: dict[str, int] = {}
        for candidate in held:
            reason_counts[str(candidate.review_reason)] = (
                reason_counts.get(str(candidate.review_reason), 0) + 1
            )
        summary = "\n".join(
            f"  {count}x {humanize_review_reason(reason)}"
            for reason, count in sorted(reason_counts.items())
        )
        output_console.print(
            Panel(
                f"[yellow]{len(held)} fix(es) held or rejected -- not written.[/yellow]\n"
                f"Refusing to write what cannot be proven is a first-class, honest outcome.\n"
                f"{summary}",
                title="Held / Rejected",
                style="yellow",
            )
        )
        render_triage_clusters(result.receipt.triage_clusters, output_console)

    if result.receipt.applied:
        output_console.print(
            Panel(
                f"[green]Applied {len(result.fixes)} proven fix(es) from "
                f"'{proposer}'.[/green]\nTransaction ID: [bold]{result.receipt.txn_id}[/bold]",
                title="Verify-Apply Applied",
                style="green",
            )
        )
        if result.receipt.revert_command:
            output_console.print(f"[dim]Revert with: {result.receipt.revert_command}[/dim]")
        _report_attestation(attest_out, attest_error, output_console)
        raise typer.Exit(code=0)

    output_console.print(
        Panel(
            f"[yellow]{result.receipt.reason}[/yellow]",
            title="Verify-Apply Summary",
            style="yellow",
        )
    )
    _report_attestation(attest_out, attest_error, output_console)
    raise typer.Exit(code=1)
