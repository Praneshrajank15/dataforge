# Agent guidance

Use the [product direction](../PRODUCT.md) to judge whether a change serves the operator. Check the workspace, Git revision and installed command help before reasoning about a capability. A branch, an installed wheel and a running integration can be different editions. Use the relevant source or spec to resolve ambiguity and the installed command or a receipt from that exact build to establish observed behavior.

## Choosing the scope of an engineering change

Start at the entry point the operator uses and follow the result to its consumer. Name the outcome that fails today, the edition where it fails, and how someone can observe success. If the problem is a bad assumption about the user's job, revisit the product design as well as the implementation.

Compare the smallest repair with a replacement. For a replacement, explain what changes for existing callers and saved state, how they can migrate or recover, and which observation would make you keep the current approach. Deliver the selected change across its affected interfaces. Verify it from the operator's entry point and report any remaining gap at the receiving end.

## Before changing data

Identify the authorized change, source and receiving destination. A valid or likely value, an inferred constraint, a saved constraint review and permission to write are separate. When a key is missing or ambiguous, the old value is stale, or the writer cannot verify its binding, stop that edit and reopen the preview. Preserve unusual values outside the requested change.

Choose the simplest sufficient method. A native SQL assertion or a small Python reader may answer the whole question. Use DataForge when its plan, approval, receipt or recovery adds value. The [verification skill](../.agents/skills/dataforge-verify/SKILL.md) routes ordinary repairs and approved batches by receipt type.

## Report what happened

Keep these observations distinct when reporting results.

- A proposal describes intended changes. Record the source, exact changes, edition and premise, if any.
- A proof constrains what a change can do under a stated premise. Record the obligations checked and any limits, and preserve rejected or held cases.
- Approval grants authority for a stated scope. A write receipt records the writer's observed outcome. Record both where they exist.
- Delivery requires a fresh read from the destination the recipient uses. Compare the complete relevant keyed scope, including protected records and population, with the expected state. After undo, repeat that read. If only the source is available, report delivery as unverified.

For comparative measurements, fix the premise, corpus, metric, flags and stage. Separate detection, proposed corrections and applied corrections. Name the strongest relevant baseline and qualify comparisons when protocols differ. Cite the specific result and producer revision. For releases or external use, cite evidence from the published artifact or the actual user. [Benchmark report](../BENCHMARK_REPORT.md)

## Resume older work

Treat dated plans, captured prompts and old experiments as historical evidence. Verify that a proposal is still authorized and names a consumer and a falsifiable outcome before resuming it. Correct errors with a dated follow-up or a new result. Preserve frozen artifacts and released records. Keep the retired `beers` corpus out of active training, calibration, evaluation and release requirements. Use the dataset registry when choosing other corpora. [Decision history](../DECISIONS.md) · [Dataset registry](../dataforge/datasets/registry.py)

## Check instruction delivery

Start the tool in the intended checkout. Distinguish a file present in that checkout, a discovery route supported by the tool version and configuration, evidence it reached a session, and what that session did. Record which files were actually loaded or read. Reading an index does not establish that linked guidance reached the model. When the tool has a context or loaded-rules view, use it to diagnose missing files.

- Codex discovers `AGENTS.md` from project root to working directory, subject to overrides, configured names and size limits. [Codex project instructions](https://learn.chatgpt.com/docs/agent-configuration/agents-md)
- Claude Code imports the root guidance from `CLAUDE.md`. Recent versions can also discover `AGENTS.md` directly when configured to do so. Inspect loaded memory files with `/context all` where supported. [Claude Code memory](https://code.claude.com/docs/en/memory)
- Snowflake documents project-root `AGENTS.md` in its Cortex Code CLI guide. Desktop lists discovered files and scope under **Agent Settings → Rules → Instruction Files**. If discovery is uncertain, explicitly open `AGENTS.md` in the active workspace. [CLI example](https://www.snowflake.com/en/developers/guides/data-engineering-with-coco/) · [Desktop instruction files](https://docs.snowflake.com/en/user-guide/cortex-code/cortex-code-desktop/instruction-files)
- Antigravity documents workspace `AGENTS.md` discovery. In the app, inspect **Customizations → Installed → Skills & Rules**. [Antigravity rules](https://antigravity.google/docs/rules/)
- Cursor-compatible editors can use the project's `.mdc` startup rule. Verify activation in the editor's project rule list. [Project rules](https://docs.grok.com/build/agents-window/rules)
