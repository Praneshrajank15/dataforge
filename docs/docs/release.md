# Release

## Release Standard

DataForge is release-ready only when the local source tree, public contracts,
and external evidence tell the same story: CLI-first CSV/DuckDB repair,
`pip install dataforge_07` works from PyPI and installs the `dataforge`
CLI/import namespace,
the [public Playground](https://dataforge-playground.kindsand-04870c41.eastus2.azurecontainerapps.io/playground/)
serves the browser and API from one origin, MCP tools keep apply disabled by default, OpenEnv/eval support is
usable, dbt-duckdb proof exists, and every published model-quality claim has
verifier evidence. Design-partner evidence and full model-family evidence are
separate full-vision gates until their manifests exist.

Qualify a candidate on hosted CI using the candidate mode of both gates.

```bash
python scripts/ci/backend_gate.py --require-optional --candidate
python -m dataforge.release.gate --candidate --json
```

The optional backend-gate checks become mandatory before release: dependency
audit, SBOM generation, and package builds must succeed. The repository threat
model must be reviewed before tagging.

Candidate mode still validates the retained publication report, including
its registry artifacts, Trusted Publisher identities and successful smoke
logs. It permits the recorded versions to precede the packages under
qualification. The candidate gate builds, audits and installs the checkout's
artifacts without uploading them.

After an authorized upload, use the fresh-install proofs from each registry
to regenerate the publication report. For packages at different versions, use
the report generator's `--checkout-versions` option to read each project version.
Run `python scripts/ci/readme_truth.py`
without candidate mode. This requires each recorded release to match the
corresponding checkout version. The Release smoke workflow exposes the same
strict check in its `published` mode. It has no upload step.

## Hosted User Journeys

From a checkout of a branch containing the workflow, authenticate GitHub CLI
with permission to dispatch Actions, then run:

```bash
python -I scripts/ci/run_journeys.py --ref main
```

Use the published candidate branch as `--ref` when qualifying a change before
merge. The command resolves that ref to a commit, dispatches the hosted
workflow and prints its URL, revision and job outcomes. Success requires
the recorded revision and one successful instance of every required job and
receiver step, including both repeats. A missing, duplicate, skipped or
unsuccessful required check gives a nonzero exit and names the affected
journey. Required names are maintained in `scripts/ci/run_journeys.py`.

After an authorized publication, supply the validated publication report
to qualify the release the resolver delivers:

```bash
python -I scripts/ci/run_journeys.py --ref main --release-report docs/evidence/pypi/publish_report.json
```

This checks the URL, digest and individual version of the core, MCP and
dbt wheels in each applicable install. It also checks the versions observed
at runtime and the producer version in the delivered core attestation.
Missing or mixed-release evidence fails the named release check.

The workflow resolves each PyPI distribution in two independent Python 3.12
environments on hosted Linux. It observes CSV and DuckDB state, installed MCP
stdio calls, an isolated browser-to-CLI handoff, exported proof and reports,
OpenEnv episode state over HTTP, and alert delivery to a disposable HTTP
recipient. The logs name the package, failing step and repeat. The install
reports bind the package and core versions selected by pip to their registry
hashes, even if the checkout carries a newer version. Publication checks
still require the versions declared in the checkout. The same dispatch builds
the core, MCP and dbt candidate
wheels from its commit and exercises them on Ubuntu and Windows with Python
3.11 and 3.12. A separate job in the run installs the 0.1.0 wheels to replay
their historical receiver behavior. A candidate wheel passing alongside a
failing current PyPI install still gives a failing verdict.

The browser job uses a runner-local API. The monitor has a simulated site and
an actual test HTTP receiver. The proof leaves live hosting, configured
webhooks, cloud warehouses and model providers to their separately authorized
checks.

For an approved production check, the same workflow has an explicit live
demo mode. It submits one synthetic case per origin in hosted Chromium and
retains the browser traces and downloaded receipts.

```bash
gh workflow run approved-batch.yml --ref main -f live_demos=true
```

Choose a ref containing the workflow. The Azure job verifies local apply and
undo with the current PyPI CLI. The Workers job opens the delivered dry-run
receipt and checks its digest against the uploaded CSV. The Gradio job checks
the runtime checkpoint and verifies that the browser shows the reported
output. Proposal quality requires independent assessment.

For a Gradio-only deployment check, add `-f live_demo=gradio` and
`-f gradio_revision=<deployed Space commit>`. The browser checks the running
revision before submitting the sample.

## Public Contracts

The following machine-readable shapes are treated as public 0.1 contracts:

- CLI `--json` outputs for `profile`, `constraints review`, `repair`, `audit`,
  `revert`, `watch`, `bench`, and `release`.
- Repair receipts with `schema_version`, `receipt_version`,
  `contract_version`, source hashes, accepted constraint IDs, candidate
  repairs, proof obligations, root causes, limitations, and revert command.
- Playground OpenAPI snapshots under `specs/openapi/`.
- MCP tool schemas and Pydantic result models.
- Evaluation and benchmark JSON schemas.

Any intentional public-contract change must update tests, docs, OpenAPI
snapshots, and the changelog in the same change.

## PyPI And TestPyPI Evidence

The release report records core, MCP and dbt at `0.1.3`, and evals
and agent patterns at `0.1.0`.

`docs/evidence/pypi/publish_report.json` records the generated
`dataforge_pypi_publish_report_v2` for `dataforge_07`,
`dataforge_07_mcp`, `dataforge_07_evals`, `dataforge_07_agent_patterns`, and
`dataforge_07_dbt`.

The archived `publish_report-0.1.0.json` records the original full-vision
release. `publish_report-0.1.1.json` records the write-safety release, and
`publish_report-0.1.2.json` retains the preceding published writer evidence.

Required evidence for each package:

- Wheel and sdist filenames plus SHA-256 hashes for both TestPyPI and PyPI.
- TestPyPI and PyPI project URLs.
- Trusted Publishing workflow URL, PyPI Simple API provenance URL, Integrity
  API publish predicate, and GitHub Trusted Publisher identity for every wheel
  and sdist.
- Stored TestPyPI and PyPI fresh-install smoke logs under `docs/evidence/pypi/`.
  The writer logs from 0.1.1 onward bind each exact wheel hash to an installed
  receiver check. The 0.1.2 and 0.1.3 receipts also record the core wheel selected by pip when
  each receiver is installed by package name into its own clean environment.
  The dbt 0.1.2 and 0.1.3 receipts verify that an aliased DuckDB relation uses its
  own model’s rules, an unresolved binding stops apply, and a fresh SQL read
  sees the original rows after reverting an authorized correction.

After an upload, check that the Simple index used by pip lists the expected
wheel. Registry metadata and installer views can converge at different times.
Compare every ordinary resolver receipt with both the expected package and
core versions and wheel digests before recording a successful release. If an
upload succeeded and the smoke saw an older index view, rerun only the
read-only smoke after the expected wheels are visible.

DataForge targets SLSA v1.2-style provenance verification for released
artifacts. The project does not claim a SLSA level unless a separate verifier
proves that level for the exact artifacts being released.

The real PyPI workflow refuses pre-release package metadata. Future releases
must regenerate the publish report from `scripts/ci/pypi_publish_report.py`
instead of editing it by hand.

## Package Matrix

- `dataforge_07`: core CLI/library distribution. It installs the `dataforge`
  import namespace and CLI.
- `dataforge_07_mcp`: nested MCP distribution. MCP Inspector smoke must cover
  list tools, profile, detect, verify, dry-run apply, blocked apply by default,
  enabled apply inside an allowed root, and revert before future releases.
- `dataforge_07_evals`, `dataforge_07_agent_patterns`, and
  `dataforge_07_dbt`:
  monorepo packages under `packages/` that must pass their own clean virtualenv
  tests and fresh-install smoke before future PyPI publication.

## Evidence Manifest Discipline

The full-vision manifests are release records, not status pages.

The current generated release manifests are:

- `docs/evidence/ledger.json`
- `docs/evidence/pypi/publish_report.json`
- `docs/evidence/dbt_duckdb/fresh_env_report.json`

Do not write
`docs/evidence/design_partners/manifest.json` or
`docs/evidence/models/model_family_report.json` until the referenced
design-partner or model-family evidence exists and every manifest path points
at a stored artifact.

Generate the PyPI report from public registry metadata, downloaded artifact
hashes and PyPI Integrity API provenance for the wheel and source distribution.
Verify each edition against its pinned GitHub repository, workflow and ref.
The 0.1.0 attestations identify `Aegis15/dataforge`. Core, MCP and dbt 0.1.1
and core, MCP and dbt 0.1.2 identify `praneshrajan15/dataforge`.
The dbt 0.1.2 attestations identify the main branch.
For the three 0.1.3 writers, TestPyPI identifies
`codex/dataforge-0.1.3-testpypi` and PyPI identifies `codex/release-0.1.3`.

Design-partner manifests must point at sanitized evidence notes and separate
consent JSON records. The evidence note records task outcome, timing, trust
signal, and blocking findings; the consent record is the only place
permission-to-list is captured.

Before the full-vision model-family evidence manifest may mark an HF artifact
as passed, each training stage must have a verifier report, eval report,
complete Hub model card, dataset reference, and training run URL. The current
public leaf-verifier evidence covers `DataForge-0.5B-SFT` and
`DataForge-0.5B-GRPO`; the GRPO row is verified research evidence with strict
macro F1 `0.1393`, not production-grade quality and not a completed family
claim.
The later 0.5B-GRPO v2 Kaggle run completed training and strict eval but is
diagnostic-only evidence: it stopped at `quality_gate_failed_no_upload` with
strict macro F1 `0.1212` (not release evidence), parse success `0.99`, schema-case errors `0`, and
missed the `grpo_f1>=0.25` and `not_inferable_from_prompt_f1>=0.95` gates.
SFT-v5/v6/v7/v8 are private failed or blocked diagnostic paths until
verifier-passed evidence exists. SFT-v8 completed only the 40-step smoke rung:
label-mask audit passed, but strict macro F1 was `0.0`, parse success was
`0.03`, schema-case errors were `26`, and `promote_to_grpo` was `false`.
SFT-v9 is staged only as a private action-envelope curriculum/preflight:
completion parse success is `1.0`, held-out leakage is `0`, and negative
contrast target leakage is `0`, but no SFT-v9 checkpoint has passed strict
held-out eval or uploaded. GRPO-v4 is therefore blocked until an SFT-v9-or-later
private predecessor passes its promotion gates and uploads.
The model-family evidence schema is
`dataforge_model_family_report_v2`: each row must include artifact status,
quality status, upstream/base license metadata, training backend, training run
URL, source Git commit, dataset/model Hub SHAs, eval metrics, verifier/eval
paths, and limitations. GRPO rows depend on verified SFT predecessors, and
GiGPO rows depend on verified GRPO predecessors. Missing or blocked rows are
valid roadmap state, but they cannot satisfy the full-vision gate.

## External Gates

These gates cannot be completed by local source edits alone:

- Design-partner evidence from real users.
- Model-card and verifier evidence for any trained-model quality claim.

The command `dataforge release full-vision --json` is the mandatory external
completion gate. It is expected to fail while the design-partner manifest or
full model-family report is absent.
