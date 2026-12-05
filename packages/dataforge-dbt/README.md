# dataforge-dbt

Run DataForge checks from a dbt model post-hook and keep the audit artifacts in your dbt `target/` directory.

```bash
python -m pip install dataforge_07_dbt
```

## Before enabling writes in 0.1.0

Check the dispatcher environment with `python -m pip show dataforge_07_dbt dataforge_07`.
For the [PyPI 0.1.0 adapter](https://pypi.org/project/dataforge-07-dbt/0.1.0/),
use `--mode dry_run` on live relations. Native DuckDB apply can interpret a
valid amount as a misplaced decimal and write a smaller value. A review query
with an amount threshold can then omit the row.

Evaluate native apply on a disposable database with the same schema and rules.
Include a valid outlier that must survive and a correction the data owner has
authorized. Query the rows by stable ID and run the downstream query before and
after apply. If relying on revert, run those queries again after restoring.

## Quick start

### 1. Install the Python dependency

Install the published package:

```bash
python -m pip install dataforge_07_dbt
```

For development from this source checkout:

```bash
python -m pip install -e ".[dev]"
```

The package installs the integration plus the supported `dbt-duckdb` adapter
path for the free local integration-test warehouse.

### 2. Add the dbt package

In `packages.yml`:

```yaml
packages:
  - package: dataforge/dataforge
    version: 0.1.0
```

During local development from a checkout, use:

```yaml
packages:
  - local: ../dataforge-dbt
```

Then run:

```bash
dbt deps
```

### 3. Add a model post-hook

```sql
{{ config(post_hook="{{ dataforge.dataforge_repair('column_x', mode='dry_run') }}") }}

select *
from {{ ref('my_source_model') }}
```

Supported modes:

- **`dry_run`**: logs proposed DataForge findings as warnings and writes no transaction artifact.
- **`apply`**: the native DuckDB path can change the relation. With
  `--input-csv`, the dispatcher records findings for the export.
- **`refuse`**: fails the hook if DataForge detects any `UNSAFE` issue.

### 4. Run dbt through the dispatcher

```bash
dataforge-dbt \
  --relation main.my_model \
  --column column_x \
  --mode dry_run \
  --target-path target \
  --project-dir . \
  --run-dbt
```

The macro emits a stable log line showing the dispatcher command for the
relation and column. The Python dispatcher is the execution boundary: it can
run dbt, export the relation through the adapter, run DataForge detectors, and
write audit artifacts under `target/`. The macro itself remains SQL-only
because dbt post-hooks do not provide a portable, safe shell execution surface.

Starting with 0.1.2, native DuckDB dispatch reports where its rules came from.
With a compiled manifest, a dry run logs the dbt model ID for the physical
catalog, schema and table, followed by the columns covered by its rules.
This also works when dbt gives the table an alias. If the manifest identifies
zero or several models for that address, dry run reports the gap and apply
stops. Regenerate the manifest for the selected target or pass an explicit
DataForge schema with `--schema`. The dispatcher logs that file when it uses it.
An accepted-values rule describes valid values. It does not tell the writer
which value should replace an outlier.

### 5. Check the data that the model serves

Open a separate connection to the same database and query the target relation
by key. Compare the changed values and affected downstream results with the
approved change. With `--input-csv`, a JSONL file under `target/dataforge_txns/`
records issues found in the export. Use a query on the live relation to establish
its current state.

## Python dispatch entrypoint

### Apply an approved DuckDB batch

In 0.1.1, the dispatcher can apply a batch that a local operator
already approved. The active dbt profile's DuckDB path and the requested
relation must both match the approval. This command uses the supplied batch
and does not run detection or a dbt build.

```bash
dataforge-dbt apply-batch <approved-digest> --profiles-path profiles.yml \
  --profile-name demo --relation main.invoices --state-root ./operator-state
```

Query the affected rows in a separate connection. To undo, use
`dataforge undo-batch` with the same digest and state directory. The receipt's
transaction marker lives in the database's `__dataforge` schema. Undo checks that the approved cells
still contain the values the batch wrote.

### Detect issues from Python

The package also ships a Python command used by tests and automation:

```bash
dataforge-dbt \
  --relation main.example_with_dirty_data \
  --column column_x \
  --mode dry_run \
  --input-csv integration_tests/dbt_project/seeds/dirty_decimal_shift.csv \
  --target-path target
```

This command reads the CSV with `dtype=str`, runs DataForge detectors, logs any findings with the prefix `DATAFORGE_DBT`, and enforces the selected mode.

## Configuration block

You may add a conservative integration block to `profiles.yml`:

```yaml
my_profile:
  target: dev
  outputs:
    dev:
      type: duckdb
      path: ./dev.duckdb
  dataforge:
    mode: dry_run
    target_path: target
```

Macro arguments remain the source of truth for the common case. The profile
block is useful for central defaults in CI; an explicit hook or dispatcher
`--mode` always overrides `dataforge.mode` from `profiles.yml`.

## Free-tier test setup

The integration tests use DuckDB only. No Snowflake, BigQuery, or paid warehouse account is required.

```bash
python -m pip install -e ".[dev]"
python -m pytest
```

The test project includes a seed CSV with a known decimal-shift anomaly and asserts that DataForge logs the issue.

## Publishing

The package is published as `dataforge_07_dbt` with PyPI Trusted Publishing
evidence. Future releases should continue to use Trusted Publishing; do not add
PyPI API tokens to GitHub Secrets.

## When this is the wrong tool

Use dbt tests or warehouse constraints first for deterministic rules such as `not_null`, `unique`, accepted values, and referential integrity. Use `dataforge-dbt` when you want DataForge's anomaly detectors and repair audit trail around messy values that are hard to express as static SQL tests.

## Reading hook receipts

On the keyed-workflow development branch, each completed apply-mode hook logs
its own receipt path, requested mode, observed outcome and target. For a CSV
export, `export_inspected` identifies the file the hook examined. For a
committed relation update, `relation_committed` identifies the native store
receipt and its transaction ID. Compare the receiver through its ordinary
query. Earlier JSONL receipts may have only `mode`, which records the request.
