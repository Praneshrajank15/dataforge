# Quickstart

This walkthrough takes about five minutes.

## 1. Install

For the released CLI/library package:

```bash
python -m pip install dataforge_07
```

For development from this source checkout:

```bash
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

On Windows PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

The installed import namespace and CLI command remain `dataforge`.

### Correct an invoice and inspect the recipient

Use the development checkout above for the keyed workflow. The public 0.1.3
wheel predates this command. `dataforge quickstart` runs the complete example
in a temporary directory. `dataforge quickstart --json` returns the measured
source and recipient observations.

To walk it yourself, save the following as `invoices.csv`. Keep a copy named
`original.csv` and give the recipient a separate copy named `received.csv`.

```csv
invoice_id,amount
004,100
4,1000
```

The owner authorized only invoice `004` to change from `100` to `90`.
Save the following as `corrections.json`. Keep identifiers and values as strings.

```json
[{"where":{"invoice_id":"004"},"column":"amount","expected_old_value":"100","new_value":"90"}]
```

```bash
dataforge plan-batch invoices.csv --changes corrections.json --out plan.json
dataforge approve-batch plan.json
dataforge apply-batch <reviewed-digest>
python -m dataforge.examples.check_invoices original.csv received.csv --after-correction
```

Read the keyed preview and enter its digest at the approval prompt. The last
command exits 1 while the recipient still has the original file. Refresh
`received.csv` from `invoices.csv` and repeat the check. It exits 0 when the
full table matches the authorized outcome, including invoice `4`. Reordering
the source between preview and apply requires a fresh plan.

```bash
dataforge undo-batch <reviewed-digest>
python -m dataforge.examples.check_invoices original.csv received.csv
```

The recipient check again exits 1 until you refresh the copy. Undo restores
the local source bytes. The example checker uses Python's standard library
and an explicit expectation for this invoice. Use the actual downstream query
or export for your own workflow. Keep plans and approval records in a private
directory because they contain reviewed values. To approve the same correction
again after undo, rerun the planner with a new output path and a fresh
`--review-id`, then review and approve the new digest.

### Explore the detector and attestation demos

Run `dataforge quickstart --detector-demo` for the bundled repair preview.
To see a verified change, attestation and byte-for-byte rollback, run:

```bash
dataforge quickstart --disaster-demo --json
```

The report includes the number of applied fixes, whether the attestation
verified and whether undo restored the original bytes. Use a checkout of the
repository for the walkthrough below. It uses fixture paths from the
repository root.

## 2. Profile the hospital fixture

```bash
dataforge profile fixtures/hospital_10rows.csv --schema fixtures/hospital_schema.yaml
```

The command prints a Rich table of detected issues, including issue type,
severity, confidence, and reason.

For machine-readable CI or agent calls:

```bash
dataforge profile fixtures/hospital_10rows.csv --schema fixtures/hospital_schema.yaml --json
dataforge profile fixtures/hospital_10rows.csv --schema fixtures/hospital_schema.yaml --fail-on unsafe
dataforge profile fixtures/hospital_10rows.csv --constraints-out constraints.json
dataforge constraints review constraints.json
```

## 3. Preview repairs

A repair has to be earned by a premise that constrains the column being written. Hospital's
schema declares mostly `str` columns, and a `str` declaration constrains nothing, so it
proves nothing and this command reports zero fixes:

```bash
dataforge repair fixtures/hospital_10rows.csv --schema fixtures/hospital_schema.yaml --dry-run
```

Use the premised fixture to see a repair actually proven. `state -> city` is a declared
functional dependency, so `fd_violation` can derive the fix:

```bash
dataforge repair fixtures/premised_fd_10rows.csv \
  --schema fixtures/premised_fd_10rows.schema.yaml --dry-run
```

Dry-run mode exercises detection, repair proposal, safety, and verification without writing
to disk. Comparing the two commands is the fastest way to see the product's central rule:
no discriminating premise, no write.

## 4. Watch once for CI

```bash
dataforge watch fixtures/hospital_10rows.csv --schema fixtures/hospital_schema.yaml --once --json
```

Without `--once`, watch polls the path and reruns `profile` or dry-run repair
when the file changes. It does not mutate files unless `--action repair --apply`
is passed explicitly.

## 5. Apply and revert on a copy

This step uses the premised fixture, because a file with nothing provable produces no
transaction and the `audit` and `revert` steps below would have no id to consume.

```bash
cp fixtures/premised_fd_10rows.csv /tmp/readings.csv
dataforge repair /tmp/readings.csv \
  --schema fixtures/premised_fd_10rows.schema.yaml --apply
# The apply output prints the transaction id. The journal is written beside the DATA,
# so audit and revert need --search-root when you are not in that directory.
dataforge audit <txn-id> --search-root /tmp
dataforge revert <txn-id> --search-root /tmp
```

Applied repairs write a transaction journal and source snapshot before the CSV is mutated.
Audit verifies the local hash chain for newly written logs. Revert restores the original
bytes when the current file still matches the recorded post-state hash.

This whole sequence is executed as a test, including the id handoff and a byte-identity
assertion, in `tests/integration/test_persona_acceptance.py`. It is run rather than trusted
because an earlier version of this page documented an `apply` that produced no transaction
id, making the next two commands impossible.

## 6. Regenerate benchmark docs

```bash
python scripts/bench/refresh_benchmark_truth.py --seed-list 0,1,2
```

The README benchmark block, docs homepage block, and `BENCHMARK_REPORT.md` are
generated from committed JSON evidence. Public benchmark numbers should not be
edited by hand.
