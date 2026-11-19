# dataforge-mcp

`dataforge-mcp` exposes DataForge's shipped CSV profiling, detection, repair,
verification, and transaction-revert paths as Model Context Protocol tools.

```bash
python -m pip install dataforge_07_mcp
dataforge-mcp serve --allowed-root /path/to/csv/workspace
```

For local development from this repository:

```bash
cd dataforge-mcp
python -m pip install -e ".[dev]"
dataforge-mcp serve --allowed-root ..
```

The default transport is stdio, which is what local desktop MCP clients expect.
For local Streamable HTTP experiments:

```bash
dataforge-mcp serve --transport streamable-http --host 127.0.0.1 --port 8000
```

`dry_run` is the safe default. To allow file mutation through MCP, start the
server with an explicit allowed root and `--enable-apply`:

```bash
dataforge-mcp serve --allowed-root /path/to/csv/workspace --enable-apply
```

## Tools

Read-only tools:

- `dataforge_profile(path: str, ...)` - summarize table shape plus issue counts, with optional pagination and `.dataforge/staging/` disk staging.
- `dataforge_detect_errors(path: str, ...)` - return detected issues (or page a staged profile artifact).
- `dataforge_verify_fix(fix_spec: dict)` - dry-check one candidate fix through stale-value checks, safety constitution, and N-version verification without mutating disk.
- `dataforge_review_rank(path: str, max_cells: int = 25)` - read-only triage queue ordering (`openWorldHint=true`: sends sampled table context to the configured LLM provider when invoked).

Reversible write tools (require `--enable-apply` / `DATAFORGE_MCP_ENABLE_APPLY=1` for `mode="apply"` and for `dataforge_revert`):

- `dataforge_apply_repairs(path: str, mode: "dry_run" | "apply", ...)` - run DataForge's deterministic repair pipeline under an optional authoritative schema and emit an in-toto/DSSE attestation.
- `dataforge_verify_and_apply(path: str, fixes: list[dict], ...)` - external agent guardrail: verify caller-supplied edits and journal-commit only schema-proven fixes with offline-verifiable attestation.
- `dataforge_agent_repair(path: str, ...)` - bounded multi-step autonomous repair under verified reversible transactions (`openWorldHint=true` when `policy="hosted"` sends table context to the configured LLM provider).
- `dataforge_revert(txn_id: str)` - verify the hash-chained journal and restore a transaction's original bytes within the configured allowed roots.

## Client Configuration

Use the same server command for Claude Desktop, Cursor, Windsurf, or any local
MCP client that supports stdio servers:

```json
{
  "mcpServers": {
    "dataforge": {
      "command": "dataforge-mcp",
      "args": ["serve", "--allowed-root", "/path/to/csv/workspace"]
    }
  }
}
```

If your client cannot resolve the console script, replace `command` with the
absolute path returned by your shell:

```bash
which dataforge-mcp
```

On Windows PowerShell:

```powershell
Get-Command dataforge-mcp
```

Before describing a build as agent-ready, run an MCP Inspector smoke check
against a fixture directory and confirm the profile, detect, verify, dry-run
apply, and disabled-apply paths:

```bash
npx @modelcontextprotocol/inspector dataforge-mcp serve --allowed-root /path/to/csv/workspace
```

## Safety Model

`apply` mode uses DataForge's detector -> repairer -> SafetyFilter ->
SMTVerifier -> transaction-log path. The tool writes the transaction journal and
source snapshot before mutating the CSV, and `dataforge_revert` restores the
snapshot only when the current file still matches the recorded post-state hash.

Deterministic tools (`dataforge_profile`, `dataforge_detect_errors`, `dataforge_verify_fix`,
`dataforge_apply_repairs`, `dataforge_verify_and_apply`, and `dataforge_revert`) run locally
and do not send table contents to any external model provider. By contrast, `dataforge_review_rank`
and `dataforge_agent_repair` (with `policy="hosted"`) invoke the configured LLM provider when
explicitly called and are marked with `openWorldHint=true` in MCP tool annotations. All tools
reject file, schema, and revert paths outside the configured allowed roots, and mutating calls
(`mode="apply"` and `dataforge_revert`) are disabled unless the server is started with
`--enable-apply` or `DATAFORGE_MCP_ENABLE_APPLY=1`.

## Release

The package is intended to release independently from the nested
`dataforge-mcp/` source directory as the `dataforge_07_mcp` distribution. It is
published on PyPI/TestPyPI with Trusted Publishing evidence. Future release
workflows build on tags matching:

```text
dataforge-mcp-v*
```

The package depends on `dataforge_07` and the official Python `mcp` SDK; it does
not vendor DataForge or add MCP dependencies to the core package.
