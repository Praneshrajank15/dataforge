# DataForge 0.1.0 write safety notice

**Keep automatic writes off in DataForge 0.1.0.** This applies to `dataforge-07` CLI repairs with `--apply`, `dataforge-07-dbt` native DuckDB writes with `--mode apply`, and `dataforge-07-mcp` automatic repairs with apply enabled. If you run evaluation or orchestration code that installs and calls core 0.1.0, follow the same rule.

On disposable data, the core CLI and the enabled MCP writer each changed a legitimate amount from 1,020 to 102. The dbt writer changed a legitimate invoice from 1,000 to 100. A fresh SQL connection showed the invoice disappear from a review queue and return after revert. The detector inferred these changes from nearby amounts. A passing verifier or successful transaction can accompany an incorrect value.

For CSV inspection, run `dataforge profile copy.csv --json` or `dataforge repair copy.csv --dry-run --json` against a copy. Both commands left the tested CSV byte-for-byte intact. For DuckDB, open a read-only connection and run your existing query. The installed dbt `--mode dry_run` preserved the test relation and queue. Check proposed changes against a source that can establish the correct value.

The tested fresh MCP install picked SDK 2.3.0 and could not start. On SDK 1.30.0 the server started. Leave `--enable-apply` and `DATAFORGE_MCP_ENABLE_APPLY` off. In the tested 0.1.0 server, verifying a specific correction accepted it, while the separate apply tool redetected candidates and returned zero changes. Open the file independently to check what happened. [MCP SDK migration guide](https://py.sdk.modelcontextprotocol.io/migration/)

If you already ran a writer, pause it and preserve the current source, prior backup, transaction ID and logs, and any downstream exports or cached copies. Compare the affected keys and values against the backup or authoritative records. Run the query people actually use. Before reverting, check for later legitimate edits and try recovery on a copy. Afterward, reopen the source and check the downstream query again. A source revert can leave exported or cached copies stale. Refresh or reconcile those copies with their owners.

The version and behavior were checked on 2 December 2026 using disposable CSVs and DuckDB. [Core 0.1.0](https://pypi.org/project/dataforge-07/0.1.0/) · [dbt 0.1.0](https://pypi.org/project/dataforge-07-dbt/0.1.0/) · [MCP 0.1.0](https://pypi.org/project/dataforge-07-mcp/0.1.0/)
