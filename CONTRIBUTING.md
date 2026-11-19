# Contributing To DataForge

Thank you for considering a contribution to DataForge. This document explains
the process and standards for the current alpha repository.

## Before You Start

1. Read `.cursor/rules/dataforge.md`.
2. Read `CLAUDE.md`.
3. Check the relevant spec under `specs/`.
4. Check `specs/QUESTIONS.md` for unresolved design questions.

## Workflow

1. Create a branch from `main`.
2. Find or write the spec for your change in `specs/SPEC_<module>.md`.
3. Write the failing test first for behavior changes.
4. Implement the smallest change that satisfies the spec.
5. Run ONLY fast, targeted local checks on your touched files (see Local vs. GitHub Actions CI Policy below):

```bash
ruff check <touched_files>
mypy --strict <touched_files>
make test-mapped FILE=<your_source_file>
```

6. Update documentation if public behavior, commands, interfaces, or release
   evidence changed.
7. Commit with a clear imperative subject describing the change and push to trigger full CI in GitHub Actions.

## Local vs. GitHub Actions CI Policy (Strict, Permanent)

Heavy CI tasks **must not** be run on local development machines — take them to **GitHub Actions** (`.github/workflows/ci.yml`, which also supports manual `workflow_dispatch` runs on any branch):

- **Run locally (fast inner loop only):** `make test-mapped FILE=<path>`, single test files/cases, targeted `ruff`/`mypy` on modified paths, and single-mutant checks (`--only`).
- **Run in GitHub Actions only (never locally):** full `make test` / `pytest tests/`, `make backend-gate`, `make mutation-gate` and full mutation sweeps, `make coverage-gate`, Playwright E2E/a11y/perf suites, and multi-version Python matrices.

## Code Standards

- Python 3.11 / 3.12 (`requires-python = ">=3.11,<3.13"`).
- Type hints on every public parameter and return value.
- Useful Google-style docstrings for public functions, classes, and modules.
- `dataforge/` is the canonical product package, and the only one.
- Do not make the repository root importable, and do not add loose root-level `.py`
  modules. The `data_quality_env` compatibility package that used to live here was
  deleted on 2026-08-27; both rules are now enforced by
  `tests/regression/test_env.py`.
- No `print()` in library code; use `logging`. CLI output uses `rich`.
- No global mutable state and no silent catch-all exceptions.
- No TODO/FIXME comments in merged code.

## Documentation Standards

- `README.md` is the public truth source.
- Do not claim unshipped integrations, hosted domains, or model-quality wins.
- Generated Hugging Face staging mirrors are deployment artifacts, not canonical
  docs.
- Metrics must point to a committed script, result artifact, or verifier output.

## Adding A Dependency

Before adding a dependency to `pyproject.toml`, justify it in
`ARCHITECTURE.md`. If it belongs only to MCP, playground, or model demo code,
keep it scoped to that package/surface instead of core runtime dependencies.

## Reporting Bugs

Open a GitHub issue with:

1. What you expected.
2. What happened, including the traceback.
3. The command and version (`dataforge --version`).
4. A minimal reproducer if possible.

## Conduct

Be respectful, constructive, and specific. The standard is a useful code review
at work: direct, kind, and grounded in evidence.
