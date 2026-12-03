# Reproduce the historical write-safety regression

The replay runs the same historical certificate test against two public Git
revisions with identical synthetic CSV input and schema. It independently
checks which amounts were stored.

Use a checkout containing both revisions, Git, uv, and CPython 3.12.10.

```sh
uv run --no-project --python 3.12.10 --index-url https://pypi.org/simple --with-requirements scripts/ci/replay_certificate_requirements.txt python scripts/ci/replay_certificate.py --evidence-dir certificate-output
```

Use a new output directory or omit `--evidence-dir` to use temporary files.
The command exits with an error if the test outcome, stored values, unchanged
rows, or restoration differs from what the replay expects.

- On `ec2abfea`, the certificate test passes and the CSV amount for ID 4
  changes from 1,020 to 102.
- On `c207617a`, the original assertion that a repair was applied fails. The
  write is held and the file is unchanged.
- The positive control requires a declared state-to-city dependency, applies
  the corresponding correction, and checks that undo restores the original
  bytes. Run with `--without-dependency` to verify that removing the rule holds
  the correction.

The two amounts both meet the historical schema range. The authorized write
depends on evidence for the specific value. See the
[original test](https://github.com/praneshrajan15/dataforge/blob/ec2abfea65489d7bf4d4924f5f618c8b005c1e05/tests/integration/test_surface_uniformity.py#L421)
and the
[write guard](https://github.com/praneshrajan15/dataforge/commit/c207617a6754e83d57ffc9939d94ad91f1b966c9).
