---
trigger: always_on
---

# Strict Permanent Rule: No Heavy CI Locally — Offload to GitHub Actions

This rule applies permanently and unconditionally to every local session and agent operating in this repository.

## Forbidden Locally (Must Run in GitHub Actions Only)

Do **not** execute heavy CI workloads on the local machine:

- Full test suites (`make test`, `make test-serial`, `pytest tests/`, full side-package sweeps).
- Canonical release/backend gate (`make backend-gate`, `scripts/ci/backend_gate.py`).
- Full mutation sweeps (`make mutation-gate`, `scripts/ci/mutate_autoapply_guards.py` without `--only`, `scripts/ci/mutate_attestation.py` full sweep, `mutmut`).
- Coverage instrumentation runs (`make coverage`, `make coverage-gate`).
- Full Playwright E2E, accessibility (`test:a11y`), and density performance (`perf:density`) sweeps.
- Multi-version Python matrices or full-repo cold `mypy`/`ruff` sweeps when only specific files changed.

## Allowed Locally (Fast Inner Loop Only)

Run only fast, surgical verification scoped to the files you touched:

- `make test-mapped FILE=<changed_source_file>` or targeted `pytest <specific_test_file> -q -n 0`.
- Targeted `ruff check` / `ruff format --check` and `mypy --strict` on modified files.
- Single-mutant verification when adding or editing a guard (e.g. `--only <MUTANT_ID>`).
- Lightweight metadata/schema consistency checks (`test_map_coverage.py --check`, `openapi_contract.py --check`, `spec_correspondence.py --check`).

## Where Heavy CI Runs

All heavy CI runs in **GitHub Actions** via `.github/workflows/ci.yml` (triggered automatically on push/PR to `main`, weekly schedule, or manually on any branch via `workflow_dispatch` / `gh workflow run ci.yml --ref <branch>`).
