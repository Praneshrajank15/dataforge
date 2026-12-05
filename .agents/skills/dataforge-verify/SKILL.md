---
name: dataforge-verify
description: Choose and verify a DataForge workflow for proposed tabular edits, exact batch approval, repair receipts, recipient readback, or recovery. Use when a task needs DataForge's change controls or is investigating a DataForge result.
---

# Verify a proposed data change

Use the installed CLI's `--help` or the connected MCP server's advertised tool schemas. The source tree, installed distribution and server may expose different capabilities. Inspecting or comparing tables can be done with native SQL or Python. Use DataForge where you need its checks, approval binding, receipts or recovery.

## Choose by authority and receipt

| Workflow | Authority | Recovery identifier | CLI recovery |
| --- | --- | --- | --- |
| Exact approved CSV batch | Operator-reviewed plan digest | Batch digest | `dataforge undo-batch <digest>` |
| Ordinary repair transaction | Repair operation authorized under its safety policy | Transaction ID | `dataforge revert <txn-id>` |

### Exact approved CSV batch

Use on an edition that advertises the batch commands. The keyed planner covers a fixed-population CSV with one declared key and takes exact strings for the key, expected old value and new value.

1. Run `dataforge plan-batch invoices.csv --changes corrections.json --out plan.json`. Review the key and before/after values and retain the exact digest. A proposal can originate in SQL, Python, an agent or an operator.
2. The operator reviews and authorizes the digest using `dataforge approve-batch plan.json`. Planning and accepting constraints do not grant that approval. Stop on ambiguous identity, conflicting changes, stale inputs or a mismatched digest. A modified plan needs fresh review.
3. Use `dataforge apply-batch <digest>`, or `dataforge_apply_approved_batch` with the bound path and digest on an approved-execution MCP server. Confirm the observed outcome and receipt. Use `dataforge batch-status <digest>` when the outcome needs clarification.
4. Compare the recipient's complete keyed scope with the expected result, including untouched values. Use an independent reader. After undo, verify the recorded source recovery and reopen the recipient to see whether it has caught up. [Keyed CSV walkthrough](../../../docs/docs/quickstart.md)

### Ordinary repair transaction

1. Profile read-only with `dataforge profile <table.csv> --schema <schema.yaml> --json` or `dataforge_profile`. Use `summary_only` or paging to bound MCP output. When using `stage_to_disk`, select an authorized private artifact location and page through `dataforge_detect_errors`. Native readers are also suitable.
2. For a supplied fix and applicable schema, preview with `dataforge verify-apply <table.csv> --fixes <fixes.json> --schema <schema.yaml> --dry-run --json` or the read-only `dataforge_verify_fix`. Check the premise, verifier verdict and any witness or rejection details. An applicable constraint can prove a property of an edit under that premise. It cannot establish business truth or recipient delivery.
3. With authority to write, use the supported apply mode of `dataforge verify-apply` or `dataforge_verify_and_apply`. `dataforge_agent_repair` is a separate repair-proposal workflow with its own gates. Check the advertised flags before opting into escalations or lower verification strength. Read the outcome, safety verdict and transaction ID. For a path that supplies a portable attestation, use `dataforge attest verify attestation.json --data <table.csv>` to inspect the claimed artifact checks.
4. Use `dataforge_revert` with the transaction ID for supported MCP repair recovery. Preserve the transaction journal and snapshot and check the recovery outcome. Verify the recipient separately.

For an isolated demonstration on an edition that supplies it, see `dataforge quickstart --disaster-demo`. Use the [project guidance](../../../docs/agent-guidance.md) when reporting verification or delivery results.
