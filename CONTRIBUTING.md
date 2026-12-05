# Contributing to DataForge

Start with the [project entry point](AGENTS.md). Confirm the target branch and the public behavior or operator workflow that the change should improve. Read the relevant spec under `specs/`. Record unresolved interface questions in [Open questions](specs/QUESTIONS.md).

## Workflow

1. Branch from the revision agreed for the change. Cite an installed artifact and its producer revision when reproducing a shipped issue.
2. Define the acceptance or failure condition. For behavior changes, reproduce the specific regression with existing coverage or write a focused failing test first. Preserve existing checks. When a test and its contract disagree, document why they need to change together.
3. Update applicable public specs and examples. Cover realistic input and partial failure or recovery where relevant. For gates, derive the population from the actual entry points and exercise a positive and a negative control. An untested entry point should have a named reason.
4. Run the smallest relevant checks. Use the [Makefile](Makefile) and hosted workflow definitions to choose them. Follow any local resource limits. Full CI, release builds and benchmark runs belong on the authorized hosted runner where local policy requires it. Existing receipts can establish behavior for unchanged surfaces when the covered revision and scope are clear.
5. State what you observed and what remains unverified. Use a short imperative commit subject. [Agent guidance](docs/agent-guidance.md)

## Code standards

- Supported Python versions come from [package metadata](pyproject.toml).
- Keep core product code in `dataforge/`. Keep transport and integration dependencies in their corresponding packages. Avoid loose root-level Python modules. The regression checks cover package boundaries.
- Give public APIs typed signatures and useful Google-style docstrings. Use logging in libraries and Rich output in the CLI.
- Avoid mutable global state and silent catch-all exceptions. Record unresolved work in an issue or document a limitation where the caller will meet it.
- Explain new runtime dependencies in [architecture](ARCHITECTURE.md). Scope integration-only dependencies to the integration.
- For performance work, name the workload, baseline and enforced budget. Use the applicable benchmark or counted-work check on an authorized runner.

## Reporting bugs

Share the exact command, expected and observed outcome, traceback or receipt if available, and a minimal reproduction using data you can share. Include the CLI or server version and the Git revision or wheel identity if known. Check the affected command's help, since editions can advertise different capabilities under the same version string.

Be respectful, constructive and specific in issues and reviews.
