"""Executable MCP server for DataForge."""

from __future__ import annotations

import argparse
import csv
from pathlib import Path
from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from dataforge_mcp.tools import (
    _allowed_roots,
    _resolve_csv_path,
    configure_mcp_security,
    dataforge_agent_repair,
    dataforge_apply_repairs,
    dataforge_detect_errors,
    dataforge_profile,
    dataforge_revert,
    dataforge_review_rank,
    dataforge_verify_and_apply,
    dataforge_verify_fix,
)

TransportLiteral = Literal["stdio", "streamable-http"]


_READ_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
_REVERSIBLE_WRITE_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=False,
)


def create_server(
    *, host: str = "127.0.0.1", port: int = 8000, approval_root: Path | None = None
) -> FastMCP:
    """Create a FastMCP server with all DataForge tools registered."""
    mcp = FastMCP(
        "DataForge",
        instructions=(
            "Use dataforge_apply_approved_batch to execute the exact digest already approved "
            "by the local operator. Read the outcome and verify the recipient separately."
            if approval_root is not None
            else "Use the profiling and verification tools to inspect and preview proposed "
            "edits. Obtain write authority before requesting apply mode. Follow each tool's "
            "advertised verification policy and check the reported outcome and strength. "
            "Use dataforge_revert with the transaction ID for repair recovery. "
            "Read the recipient separately to verify delivery."
        ),
        host=host,
        port=port,
        stateless_http=True,
        json_response=True,
    )
    if approval_root is not None:
        state_root = approval_root.resolve()
        if any(
            state_root.is_relative_to(root) or root.is_relative_to(state_root)
            for root in _allowed_roots()
        ):
            raise ValueError("The approval directory must be separate from allowed data roots.")

        @mcp.tool(
            name="dataforge_apply_approved_batch",
            description="Apply one locally approved CSV batch by digest without detecting new edits.",
            annotations=ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
        )
        def apply_approved_batch(path: str, digest: str) -> dict[str, str]:
            from dataforge.approved_batch import BatchOutcomeUnknownError, execute_approved_batch
            from dataforge.transactions.files import SourceLockError

            try:
                target = _resolve_csv_path(path)
                status = execute_approved_batch(
                    digest,
                    state_root=state_root,
                    check_target=True,
                    expected_target=target,
                )
            except BatchOutcomeUnknownError as exc:
                return {"status": "unresolved", "reason": str(exc), "digest": digest}
            except (OSError, ValueError, SourceLockError, csv.Error) as exc:
                return {"status": "held", "reason": str(exc), "digest": digest}
            return {"status": status, "digest": digest}

        return mcp

    mcp.tool(
        name="dataforge_profile",
        description=(
            "Read-only table overview: row/column shape, issue counts by type, and optional "
            "paged or disk-staged (.dataforge/staging/) issue lists."
        ),
        annotations=_READ_ANNOTATIONS,
    )(dataforge_profile)
    mcp.tool(
        name="dataforge_detect_errors",
        description=(
            "Read-only issue scan: return detected tabular anomalies with optional "
            "limit/offset pagination."
        ),
        annotations=_READ_ANNOTATIONS,
    )(dataforge_detect_errors)
    mcp.tool(
        name="dataforge_verify_fix",
        description=(
            "Read-only single-cell dry check: run SafetyFilter and N-version (Z3 + Direct) "
            "verification on one proposed fix without mutating disk."
        ),
        annotations=_READ_ANNOTATIONS,
    )(dataforge_verify_fix)
    mcp.tool(
        name="dataforge_review_rank",
        description=(
            "Read-only triage queue ordering: rank detected cells highest-error-likelihood "
            "first without proposing or writing repair values."
        ),
        annotations=_READ_ANNOTATIONS,
    )(dataforge_review_rank)
    mcp.tool(
        name="dataforge_apply_repairs",
        description=(
            "Run DataForge's deterministic repair pipeline (dry_run or reversible journaled "
            "apply) under an optional authoritative schema, emitting an in-toto attestation."
        ),
        annotations=_REVERSIBLE_WRITE_ANNOTATIONS,
    )(dataforge_apply_repairs)
    mcp.tool(
        name="dataforge_verify_and_apply",
        description=(
            "External agent guardrail: verify caller-supplied cell edits and journal-commit "
            "only schema-proven fixes with an offline-verifiable DSSE attestation."
        ),
        annotations=_REVERSIBLE_WRITE_ANNOTATIONS,
    )(dataforge_verify_and_apply)
    mcp.tool(
        name="dataforge_agent_repair",
        description=(
            "Autonomous multi-step repair: apply the deterministic floor then run a bounded "
            "residual agent policy under verified reversible transactions and attestation."
        ),
        annotations=_REVERSIBLE_WRITE_ANNOTATIONS,
    )(dataforge_agent_repair)
    mcp.tool(
        name="dataforge_revert",
        description=(
            "Byte-identical rollback: verify the append-only hash-chain journal and restore "
            "a CSV to its exact pre-transaction bytes by txn_id."
        ),
        annotations=_REVERSIBLE_WRITE_ANNOTATIONS,
    )(dataforge_revert)
    return mcp


def serve(
    *,
    transport: TransportLiteral = "stdio",
    host: str = "127.0.0.1",
    port: int = 8000,
    enable_apply: bool = False,
    allowed_roots: list[str] | None = None,
    approval_root: Path | None = None,
) -> None:
    """Run the DataForge MCP server."""
    configure_mcp_security(enable_apply=enable_apply, allowed_roots=allowed_roots)
    server = create_server(host=host, port=port, approval_root=approval_root)
    server.run(transport=transport)


def _build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser for the console script."""
    parser = argparse.ArgumentParser(prog="dataforge-mcp")
    subparsers = parser.add_subparsers(dest="command")
    serve_parser = subparsers.add_parser("serve", help="Start the MCP server.")
    serve_parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="MCP transport to use.",
    )
    serve_parser.add_argument("--host", default="127.0.0.1", help="HTTP host.")
    serve_parser.add_argument("--port", default=8000, type=int, help="HTTP port.")
    serve_parser.add_argument(
        "--enable-apply",
        action="store_true",
        help="Allow MCP clients to mutate CSV files through reversible transactions.",
    )
    serve_parser.add_argument(
        "--allowed-root",
        action="append",
        dest="allowed_roots",
        help="Filesystem root that MCP tools may read or mutate. May be repeated.",
    )
    serve_parser.add_argument(
        "--approval-root",
        type=Path,
        help="Serve only operator-approved writes from this local directory over stdio.",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    """Console entry point for ``dataforge-mcp``."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        raise SystemExit(0)
    if args.command == "serve":
        if args.approval_root is not None and (
            args.enable_apply or args.transport != "stdio" or not args.allowed_roots
        ):
            parser.error("--approval-root needs stdio and --allowed-root. Omit --enable-apply.")
        try:
            serve(
                transport=args.transport,
                host=args.host,
                port=args.port,
                enable_apply=args.enable_apply,
                allowed_roots=args.allowed_roots,
                approval_root=args.approval_root,
            )
        except ValueError as exc:
            parser.error(str(exc))
        return
    parser.error(f"Unknown command: {args.command}")


if __name__ == "__main__":
    main()
