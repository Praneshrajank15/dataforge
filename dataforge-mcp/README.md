# dataforge-mcp

`dataforge-mcp` exposes DataForge's shipped CSV profiling, detection, repair,
verification, and transaction-revert paths as Model Context Protocol tools.

```bash
python -m pip install dataforge_07_mcp
dataforge-mcp serve --allowed-root /path/to/csv/workspace
```

## Before enabling writes in 0.1.0

Check the server environment with `python -m pip show dataforge_07_mcp dataforge_07`.
For the PyPI 0.1.0 server, leave `--enable-apply` off and
`DATAFORGE_MCP_ENABLE_APPLY` unset when reviewing a specific edit.
The server imports the MCP 1.x API. An ordinary 0.1.0 installation can resolve
MCP 2.x and fail to start. To inspect that release in a separate environment,
install `'dataforge_07_mcp==0.1.0' 'mcp>=1.27,<2'` together.

`dataforge_verify_fix` evaluates the supplied edit. Its acceptance does not
queue that edit. `dataforge_apply_repairs` accepts a path and mode and runs its
own detection. It can report `applied: false` even after verification accepted
an edit. To evaluate detector-driven writes, point a separate server at a
disposable copy and check the returned applied edits and the resulting CSV.
The combined `dataforge_verify_and_apply` tool described in the checkout is
absent from the [0.1.0 distribution](https://pypi.org/project/dataforge-07-mcp/0.1.0/).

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

### Execute an approved batch

In the 0.1.1 candidate, an operator can start a local stdio server that offers
only previously approved writes. Keep the approval directory outside the
client's allowed data roots and use the same directory when approving via
`dataforge approve-batch`.

```bash
dataforge-mcp serve --allowed-root /path/to/data --approval-root /path/to/operator-state
```

Call `dataforge_apply_approved_batch` with the CSV's `path` and the approved
`digest`. Read the file independently after apply. For undo, the operator uses
the core CLI with the same approval directory. Use a client that cannot write
files directly when relying on the operator's approval boundary.

### Tools in the PyPI 0.1.0 server

The PyPI 0.1.0 server exposes these five tools. Use the MCP client's tool list
to identify the capabilities of the running server.

- `dataforge_profile(path: str)` - summarize CSV shape plus detected issues.
- `dataforge_detect_errors(path: str)` - return detected issues only.
- `dataforge_verify_fix(fix_spec: dict)` - run one candidate fix through stale
  value checks, safety, and verification.
- `dataforge_apply_repairs(path: str, mode: "dry_run" | "apply")` - propose
  verified repairs and optionally write a reversible transaction.
- `dataforge_revert(txn_id: str)` - restore a transaction's original bytes.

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

The MCP server does not enable live LLM repair fallback by default. It does not
send CSV contents to any external model provider. It also rejects CSV and schema
paths outside the configured allowed roots, and `apply` mode is disabled unless
the server is started with `--enable-apply` or `DATAFORGE_MCP_ENABLE_APPLY=1`.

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
