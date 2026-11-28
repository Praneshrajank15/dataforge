"""Disclosed airport observations. Only the child entry point imports a receiver."""

import csv
import hashlib
import io
import json
import math
import os
import shutil
import sys
import urllib.error
import urllib.request
from importlib import metadata
from pathlib import Path


HERE = Path(__file__).resolve().parent
OBSERVATIONS = "founder-2026-11-27-airport-observation-index.jsonl"
RESEARCH = Path("ai-harness-research")
COLUMNS = ["iata", "name", "city", "state", "country", "latitude", "longitude"]
FIELDS = {"latitude": "LAT_DECIMAL", "longitude": "LONG_DECIMAL"}
MEMBER = Path("vega_datasets/_data/airports.csv")


def _inputs(ctx):
    records = [
        json.loads(line) for line in (ctx.foundation / OBSERVATIONS).read_bytes().splitlines()
        if line.strip()
    ]
    keyed = json.loads((ctx.foundation / RESEARCH / "downstream/replacement.json").read_bytes())
    return records, keyed


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _key_digest(keys):
    return _sha(json.dumps(sorted(keys), ensure_ascii=True).encode("ascii"))


def _frame_probe(target, package, keys):
    """Invoked only by an isolated child interpreter, once per zero-argument call."""
    target = Path(target).resolve()
    sys.path.insert(0, str(target))
    if package == "altair":
        import altair as owner
        from altair.datasets import data
    else:
        import vega_datasets as owner
        from vega_datasets import data

    origin = Path(owner.__file__).resolve()
    if not origin.is_relative_to(target):
        raise RuntimeError(f"unexpected import origin: {origin}")
    frame = data.airports()
    indexed = frame.set_index("iata", verify_integrity=True)
    scoped = {
        key: {field: float(indexed.at[key, field]) for field in FIELDS}
        for key in keys if key in indexed.index
    }
    return {
        "version": metadata.version(package), "origin": str(origin),
        "rows": len(frame), "columns": list(frame.columns), "coordinates": scoped,
        "key_digest": _key_digest(indexed.index), "url": data.airports.url,
        "python": sys.version.split()[0],
        "dependencies": {name: metadata.version(name) for name in ("pandas", "pyarrow", "narwhals")},
    }


def _process(ctx, args, **kwargs):
    process = ctx.run(args, **kwargs)
    if process.returncode:
        raise RuntimeError(f"{Path(str(args[0])).name} exited {process.returncode}: "
                           f"{(process.stderr or process.stdout)[-1500:]}")
    return process


def _csv_table(raw):
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    columns = reader.fieldnames
    if columns is None or "iata" not in columns or len(set(columns)) != len(columns):
        raise ValueError("invalid airport CSV header")
    keyed = {}
    for row in reader:
        key = row.get("iata")
        if not key or key in keyed or None in row or None in row.values():
            raise ValueError("airport CSV requires a complete row for each distinct IATA key")
        keyed[key] = row
    return columns, keyed


def _wrong_signs(scoped, faa):
    wrong = []
    for key, row in faa.items():
        for field, column in FIELDS.items():
            actual = scoped.get(key, {}).get(field)
            expected = float(row[column])
            if not math.isfinite(expected) or expected == 0:
                raise ValueError(f"invalid issuer coordinate for {key}/{field}")
            if actual is None or not math.isfinite(float(actual)) or float(actual) == 0:
                wrong.append(f"{key}/{field}")
            elif (float(actual) > 0) != (expected > 0):
                wrong.append(f"{key}/{field}")
    return sorted(wrong)


def _read_http(url):
    request = urllib.request.Request(url, headers={"Accept-Encoding": "identity"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read(2_000_001)
            if len(raw) > 2_000_000:
                raise ValueError(f"unexpected resource size at {url}")
            return raw, response.geturl(), response.headers.get("x-jsd-version")
    except TimeoutError:
        raise
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise TimeoutError(f"timed out reading {url}") from exc
        raise FileNotFoundError(f"could not retrieve {url}: {exc.reason}") from exc


def run_table(ctx):
    records, keyed = _inputs(ctx)
    receipt = records[0]
    checked = []

    def check(name, observed, expected):
        checked.append(ctx.check(name, observed, expected))

    base = ctx.foundation / RESEARCH
    faa_raw = (base / "holdout/raw/faa-focus.csv").read_bytes()
    if _sha(faa_raw) != receipt["issuer_source_sha256"]:
        raise ValueError("FAA extract digest disagrees with the frozen observation")
    faa_rows = list(csv.DictReader(io.StringIO(faa_raw.decode("utf-8-sig"), newline="")))
    faa = {row["ARPT_ID"]: row for row in faa_rows}
    if len(faa_rows) != len(faa) or set(faa) != set(receipt["issuer_scope"]):
        raise ValueError("FAA extract has missing, duplicate or extra scoped keys")
    check("FAA effective dates", sorted({row["EFF_DATE"] for row in faa_rows}), ["2025/10/30"])
    work = ctx.temp / "table"
    work.mkdir()
    old_name = "vega_datasets-0.9.0-py3-none-any.whl"
    wheel_meta = json.loads((base / "downstream/pypi.json").read_bytes())["wheel"]
    old_wheel = ctx.asset(wheel_meta["url"], receipt["old_wheel_sha256"], old_name,
                          local=base / "downstream" / old_name)
    corrected = ctx.asset(receipt["staged_source_url"], receipt["staged_member_sha256"],
                          "airports-3.3.0.csv", local=base / "holdout/evidence/observed-cdn-b.csv")
    thread_env = {name: "1" for name in (
        "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS", "ARROW_NUM_THREADS", "RAYON_NUM_THREADS",
    )}

    def install(wheel, target):
        _process(ctx, [sys.executable, "-I", "-B", "-m", "pip", "install",
                       "--disable-pip-version-check", "--no-index", "--no-deps", "--no-compile",
                       "--quiet", "--target", str(target), str(wheel)], cwd=work, env=thread_env)

    original, staged, successor = (work / name for name in ("original", "staged", "successor"))
    install(old_wheel, original)
    old_raw = (original / MEMBER).read_bytes()
    old_columns, old = _csv_table(old_raw)
    new_columns, new = _csv_table(corrected.read_bytes())
    check("original resource SHA-256", _sha(old_raw), receipt["original_and_restored_member_sha256"])
    check("protected schema", [old_columns, new_columns], [COLUMNS, COLUMNS])
    check("unique key counts", [len(old), len(new)], [3376, 3376])
    check("key membership changes", sorted(old.keys() ^ new.keys()), [])
    differences = {}
    for key in old.keys() & new.keys():
        for field in old_columns:
            before, after = old[key][field], new[key].get(field)
            if before != after:
                differences[f"{key}/{field}"] = {"before": before, "after": after}
    check("all literal CSV cell changes", differences, keyed["changed_cells"])
    baseline_keys = _key_digest(old)
    shutil.copytree(original, staged)
    shutil.copyfile(corrected, staged / MEMBER)
    check("staged resource SHA-256", _sha((staged / MEMBER).read_bytes()), receipt["staged_member_sha256"])
    answers = {}

    def query(label, target, package):
        cache = work / f"cache-{label}"
        cache.mkdir()
        proc = _process(ctx, [sys.executable, "-I", "-B", str(Path(__file__).resolve()),
                              str(target), package, *sorted(faa)],
                        env={**thread_env, "ALTAIR_DATASETS_DIR": str(cache)}, cwd=work)
        answer = json.loads(proc.stdout)
        answer["cache_empty_before_call"] = True  # A new directory for each isolated process.
        if package == "vega_datasets":
            answer["bundled_member_sha256"] = _sha((target / MEMBER).read_bytes())
        answers[label] = answer
        reference = receipt[label]
        check(f"{label} release and dependencies",
              [answer["version"], answer["dependencies"]], [reference["version"], reference["dependencies"]])
        check(f"{label} keyed table shape",
              [answer["rows"], answer["columns"], answer["key_digest"]], [3376, COLUMNS, baseline_keys])
        check(f"{label} normal-call coordinates", answer["coordinates"], reference["coordinates"])
        check(f"{label} FAA hemisphere disagreements", _wrong_signs(answer["coordinates"], faa),
              sorted(reference["wrong_hemispheres"]))
        check(f"{label} advertised URL", answer["url"], reference["default_url"])

    query("original", original, "vega_datasets")
    query("staged", staged, "vega_datasets")
    query("restored", original, "vega_datasets")
    check("restored resource SHA-256", _sha((original / MEMBER).read_bytes()),
          receipt["original_and_restored_member_sha256"])
    promises = {}
    for label in ("original", "staged", "restored"):
        answer = answers[label]
        history_ok = (answer["bundled_member_sha256"] == receipt["original_and_restored_member_sha256"]
                      and answer["coordinates"] == receipt["original"]["coordinates"])
        promises[label] = {
            "dated_hemispheres_satisfied": not _wrong_signs(answer["coordinates"], faa),
            "historical_edition_preserved": history_ok,
        }
        check(f"{label} under current and historical promises", promises[label], {
            "dated_hemispheres_satisfied": label == "staged",
            "historical_edition_preserved": label != "staged",
        })
    gaps = []
    try:
        successor_wheel = ctx.asset(receipt["new_wheel_url"], receipt["new_wheel_sha256"],
                                    "altair-6.3.0-py3-none-any.whl")
        install(successor_wheel, successor)
        query("successor", successor, "altair")
    except (OSError, ValueError, RuntimeError) as exc:
        gaps.append(f"successor default call: {exc}")
        check("successor default call completed", str(exc), "completed")
    http = []
    for i, reference in enumerate(records[1]["observations"]):
        # Query reader-advertised URLs as returned, even when the old bundle was locally replaced.
        reader = ("staged", "successor")[i] if i < 2 else None
        url = answers.get(reader, {}).get("url", reference["url"])
        try:
            raw, resolved, cdn_version = _read_http(url)
            _, rows = _csv_table(raw)
            item = {"url": url, "resolved": resolved, "cdn_version": cdn_version, "sha256": _sha(raw),
                    "wrong_hemispheres": _wrong_signs(rows, faa), "GUM_longitude": float(rows["GUM"]["longitude"])}
        except (OSError, ValueError, KeyError) as exc:
            gaps.append(f"{url}: {exc}")
            check(f"HTTP {reference['label']} completed", str(exc), "completed")
            http.append({"url": url, "error": str(exc)})
            continue
        http.append(item)
        check(f"HTTP {reference['label']}", item,
              {field: sorted(reference[field]) if field == "wrong_hemispheres" else reference[field]
               for field in item})
    disposition = "verified_reversible_repair" if all(checked) else "disputed_observation"
    return {"disposition": "incomplete_observation" if gaps else disposition, "edition_promises": promises,
            "reader_answers": answers, "http_answers": http, "issuer_sha256": _sha(faa_raw),
            "wrong_hemispheres": {phase: _wrong_signs(answer["coordinates"], faa)
                                  for phase, answer in answers.items()},
            "protected_keys": len(old), "all_cell_differences": differences,
            "unchecked_scope": ["Only the 16 registered signs carry FAA authority at the frozen date.", *gaps]}


def _chart_observation(ctx, records, keyed, omit):
    captured, replay = records[4], records[5]
    libs = captured["libraries"]
    resources = [
        ctx.asset(replay["vega_pinned_url"], libs["vega"]["sha256"], "vega-6.4.0.js"),
        ctx.asset(replay["vega_lite_pinned_url"], libs["vegalite"]["sha256"], "vega-lite-6.4.1.js"),
        ctx.asset(libs["states_geometry"]["url"], libs["states_geometry"]["sha256"], "us-10m.json"),
    ]
    node = shutil.which("node")
    if not node:
        raise FileNotFoundError("Node.js is required for the released Vega dataflow")
    request = ctx.temp / ("missing.json" if omit else "chart.json")
    request.write_text(json.dumps({"spec": replay["spec"], "changes": keyed["changed_cells"],
                                   "omit": omit}), encoding="utf-8")
    child = _process(ctx, [node, str(HERE / "point_map.cjs"), str(request), *map(str, resources)],
                     cwd=ctx.temp)
    return json.loads(child.stdout)


def _assess_chart(answer, ids, snapshots, sfo_xy):
    problems = []
    changes = []
    for phase, snapshot in snapshots.items():
        result = answer[phase]
        if not result["bound"] or not result["geometry_loaded"]:
            problems.append(f"{phase}: missing binding or geometry")
        if sorted(result["ids"]) != sorted(ids):
            problems.append(f"{phase}: incomplete or duplicate IDs")
        for key in ids:
            row = result["rows"].get(key)
            if not row:
                continue
            if row["coordinates"] != snapshot[key]:
                problems.append(f"{phase}: {key} source coordinates")
            if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in row["world"]):
                problems.append(f"{phase}: {key} invalid world position")
            point = row["chart"]
            finite = all(isinstance(value, (int, float)) and math.isfinite(value) for value in point)
            if not finite and point != ["undefined", "undefined"]:
                problems.append(f"{phase}: {key} incomplete projected fields")
            if key == "SFO" and (not finite or any(abs(x-y) > 1e-9 for x, y in zip(point, sfo_xy))):
                problems.append(f"{phase}: SFO chart control")
    if problems:
        return "incomplete_observation", problems, changes
    for key in sorted(ids):
        a, b = (answer[phase]["rows"][key] for phase in ("original", "staged"))
        if (a["world"] != b["world"]) != (key != "SFO"):
            problems.append(f"{key}: Equal Earth sensitivity control")
        if a["chart"] != b["chart"]:
            changes.append(key)
    if problems:
        return "incomplete_observation", problems, changes
    return ("observed_position_change" if changes else "justified_no_action"), [], changes


def _run_chart(ctx, omit=None):
    records, keyed = _inputs(ctx)
    actual = _chart_observation(ctx, records, keyed, omit)
    check = ctx.check
    check("runtime libraries", actual["versions"], ["6.4.0", "6.4.1"])
    original = {row["iata"]: [row["longitude"], row["latitude"]]
                for row in next(iter(records[5]["spec"]["datasets"].values()))}
    staged = {key: values.copy() for key, values in original.items()}
    for location, diff in keyed["changed_cells"].items():
        key, field = location.split("/")
        staged[key][["longitude", "latitude"].index(field)] = float(diff["after"])
    reference = records[4]["results"]
    disposition, problems, movements = _assess_chart(actual, original,
        {"original": original, "staged": staged}, reference["original"]["SFO"]["chart_xy"])
    check("chart observation disposition", disposition,
          "incomplete_observation" if omit else "justified_no_action")
    if omit:
        for phase in ("original", "staged"):
            check(f"{phase} missing-row challenge", sorted(original.keys() - set(actual[phase]["ids"])), [omit])
        check("cause of incomplete observation", problems,
              [f"{phase}: incomplete or duplicate IDs" for phase in ("original", "staged")])
    else:
        for phase in ("original", "staged"):
            rows = actual[phase]["rows"]
            off_map = sorted(k for k, row in rows.items() if row["chart"] == ["undefined", "undefined"])
            check(f"{phase} explicitly undefined coordinates", off_map, sorted(original.keys() - {"SFO"}))
    return {"disposition": disposition, "readback": actual, "problems": problems,
            "changed_chart_positions": movements,
            "unchecked_scope": "Scoped headless dataflow only; browser interactions and human exposure are unobserved."}


def run_chart(ctx):
    return _run_chart(ctx)


def run_chart_missing(ctx):
    return _run_chart(ctx, omit="GUM")


if __name__ == "__main__":
    print(json.dumps(_frame_probe(sys.argv[1], sys.argv[2], sys.argv[3:]), allow_nan=False))
