# Reference

## CLI

```bash
dataforge profile <csv> [--schema schema.yaml]
dataforge profile <csv> --constraints-out constraints.json
dataforge constraints review constraints.json
dataforge constraints review constraints.json --accept cnd-... --no-tui --json
dataforge repair <csv> [--schema schema.yaml] --dry-run
dataforge repair <csv> --constraints constraints.json --dry-run
dataforge repair <csv> [--schema schema.yaml] --apply
dataforge watch <csv> [--schema schema.yaml] --once --json
dataforge audit <txn-id>
dataforge revert <txn-id>
dataforge bench --methods heuristic --datasets hospital --seeds 1
```

### Review a CSV release

```bash
dataforge review-release packet.json --authority-lock trusted-lock.json
```

Use this command when a producer has generated a CSV and a consumer can retrieve the
delivered copy. It compares the copies and checks field values against retained issuer
data. It reads local files and prints a JSON report.

1. Have a trusted reviewer pin `dataset`, `key`, `parent_sha256`, and `sources` in
   `trusted-lock.json` before reviewing the producer's packet. Each source identifies the
   issuing authority and the cells it covers. For a CSV issuer, the lock records `kind` as
   `keyed-csv`, the issuer URL, edition and SHA-256, the issuer's `source_key`, the
   dataset keys in `keys`, and the dataset-to-issuer field names in `columns`. The
   `iso4217` and `wikidata-p297` adapters use `bindings` to map dataset keys to issuer
   country names and Wikidata entity IDs, respectively.
   For a composite CSV key, declare the dataset's columns in order, for example
   `"key": ["site", "bin"]`. Declare the issuer's corresponding column names in the
   same order in `source_key`. Each entry in `keys` supplies one complete row identity,
   for example `"keys": [["west", "A1"], ["east", "A1"]]`. Use the same array form
   for an evidence entry's `key`. Each component must be a nonempty string, and the
   full tuple must uniquely identify a row in each CSV.
   To check every row in the pinned issuer table, set `"keys": "all-source"`.
   This also checks unchanged values and issuer rows absent from the download.
   Unchanged download-only rows fall outside this source's scope.
2. Retain the parent, generated, and consumer-delivered CSV bytes. Record their paths,
   URLs, revisions, and SHA-256 digests under `parent`, `generated`, and `delivered` in
   `packet.json`. Include the dataset identifier, edition, and row key. Use paths relative
   to the packet file.
3. Retain the raw issuer response for each source. Each packet `evidence` entry identifies
   the dataset `key`, `field`, and asserted `value`, together with the source `url`,
   `edition`, `path`, and `sha256`. Supply the trusted reviewer's lock separately from this
   packet. The command uses the lock's mapping to read the value from the raw response.
4. Check the report's `action` and `findings`. `release` (exit 0) covers the compared
   delivery, changed cells, and cells the lock names. A `hold` (exit 1) identifies a
   contradiction. Correct the candidate or delivery and review the new bytes. A `refer`
   (exit 2) identifies evidence the reviewer still needs. Retain both reports when retrying.

The authority lock may define a comparison policy for an exact delivered header.
For example, `"field_policies": {"family": {"ascii_case_insensitive": true,
"trim_ascii_space": true}, "measurement": {"missing_values": ["", "N/A"]}}`
ignores case and outer ASCII spaces for the family name and treats the two markers
as missing measurements. Other fields keep exact string comparison. A missing
issuer measurement triggers referral. The JSON retains the raw values. Use
`scope.locked_claim.action` for the registered cells and `action` for the
decision about the whole delivery.

If the registered requirement is the hemisphere of a coordinate, a field policy can
specify `{"hemisphere": "latitude"}` or `{"hemisphere": "longitude"}`. Both sides
must supply signed decimal degrees. The check validates the coordinate range and
reports the derived hemispheres beside the original values. Zero is the equator or
prime meridian. Both representations of 180° longitude identify the antimeridian.
This rule certifies direction only. Use an exact comparison for an exact-position requirement.

To open the same decision and issuer receipts in a browser, save the offline HTML
output. The command uses the same exit codes for both formats.

```bash
dataforge review-release packet.json --authority-lock trusted-lock.json --format html > review.html
```

### Check a published resource descriptor

```bash
dataforge release verify-resource datapackage.json airports airports.csv
```

Supply the descriptor and the retained downloaded file from the same edition. The command
prints each declared byte count or digest, its observed value, and SHA-256 receipts for
both inputs. Exit 0 means the declared assertions match, 1 means at least one contradicts
the download, and 2 means the evidence is insufficient. A length-only match covers length
alone. A full identity match can coexist with incorrect cell values.

The default hashes raw file bytes. Add `--hash-convention git-blob` only when the publisher
documents Git object IDs. A Git blob hash includes the object header. For a mismatch,
reacquire both files at the same release and rerun to distinguish stale delivery from stale
metadata before changing either one.

## Public modules

| Module | Purpose |
| --- | --- |
| `dataforge.detectors` | Detector registry and detector implementations |
| `dataforge.repairers` | Deterministic repair proposal generation |
| `dataforge.safety` | Constitution-backed repair policy |
| `dataforge.verifier` | SMT-backed repair verification |
| `dataforge.transactions` | Hash-chained journals, snapshots, audit, and revert |
| `dataforge.env` | OpenEnv-compatible environment |
| `dataforge.causal` | Causal DAG and root-cause utilities |
| `dataforge.bench` | Benchmark runners, metrics, and reports |

## Version support

DataForge 0.1.0 supports Python 3.11 and 3.12. The core package is
intentionally separate from playground, training, and model-demo dependencies.
