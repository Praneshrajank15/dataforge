"""Check native relation binding through a dbt-generated manifest and installed consoles."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import duckdb
from dataforge_dbt import dispatch as native

MODEL_UNITS = {"bench": "ampere", "field": "volt"}
MODEL_RULES = {
    "bench": {"instrument": ["meter"], "unit": ["ampere", "unset"]},
    "field": {"unit": ["volt", "unset"]},
}


def run(project, console, *args, success=True):
    script = Path(sys.executable).with_name(console + (".exe" if os.name == "nt" else ""))
    result = subprocess.run(
        [script, *args], cwd=project, capture_output=True, text=True, timeout=120, check=False
    )
    print(f"{console} {' '.join(map(str, args))} -> {result.returncode}\n{result.stderr}")
    if (result.returncode == 0) != success:
        raise AssertionError(result.stdout + result.stderr)
    return result.stderr


def write_project(project, database):
    models = project / "models"
    models.mkdir()
    (project / "dbt_project.yml").write_text(
        "name: meters\nversion: '1.0'\nconfig-version: 2\nprofile: meters\n", encoding="utf-8"
    )
    output = {"type": "duckdb", "path": str(database), "schema": "lab", "threads": 1}
    (project / "profiles.yml").write_text(
        json.dumps({"meters": {"target": "dev", "outputs": {"dev": output}}}), encoding="utf-8"
    )
    declarations = []
    for model, unit in MODEL_UNITS.items():
        (models / f"{model}.sql").write_text(
            "{{ config(materialized='table', alias='readings', schema='" + model + "') }}\n"
            "select id::varchar as id, 'meter' as instrument, "
            f"case when id = 4 then 'unset' else '{unit}' end as unit from range(1, 5) t(id)",
            encoding="utf-8",
        )
        columns = []
        for column, values in MODEL_RULES[model].items():
            rule = {"accepted_values": {"arguments": {"values": values}}}
            columns.append({"name": column, "data_tests": [rule]})
        declarations.append({"name": model, "columns": columns})
    (models / "schema.yml").write_text(
        json.dumps({"version": 2, "models": declarations}), encoding="utf-8"
    )
    run(project, "dbt", "run", "--project-dir", ".", "--profiles-dir", ".")


def read_rows(database):
    with duckdb.connect(str(database), read_only=True) as connection:
        return {
            model: connection.execute(
                f"select id, instrument, unit from lab_{model}.readings order by id"
            ).fetchall()
            for model in MODEL_UNITS
        }


def ownership_controls(nodes):
    """Vary attachment metadata on copies of the dbt-generated generic tests."""
    controls = dict(nodes)
    bench_id = "model.meters.bench"
    field_id = "model.meters.field"
    for key, test in nodes.items():
        if test.get("resource_type") != "test":
            continue
        owners = test["depends_on"]["nodes"]
        if owners == [field_id]:
            # Older manifests identify this test's subject by its sole dependency.
            controls[key] = {k: v for k, v in test.items() if k != "attached_node"}
        if owners == [bench_id] and test["column_name"] == "instrument":
            both = {**test["depends_on"], "nodes": [bench_id, field_id]}
            controls[key] = {**test, "attached_node": bench_id, "depends_on": both}
            # With two dependencies and no attachment, neither table owns this id rule.
            extra_id = "test.meters.unattached_id"
            metadata = {**test["test_metadata"], "kwargs": {"column_name": "id", "values": ["1"]}}
            controls[extra_id] = {
                **test,
                "unique_id": extra_id,
                "attached_node": None,
                "depends_on": both,
                "column_name": "id",
                "test_metadata": metadata,
            }
    assert "test.meters.unattached_id" in controls, "required bench test missing from dbt manifest"
    return controls


def check_store_rules(project):
    """Observe the schema passed to the installed repair engine while it runs normally."""
    request = native.DispatchRequest(
        relation="lab_field.readings",
        column="unit",
        mode="dry_run",
        input_csv=None,
        project_dir=project,
        profiles_path=project / "profiles.yml",
        target_path=project / "target",
    )
    with patch.object(
        native, "run_table_store_repair", wraps=native.run_table_store_repair
    ) as repair:
        native.dispatch(request)
    repair.assert_called_once()
    schema = repair.call_args.kwargs["schema"]
    assert schema is not None
    actual = [(rule.column, list(rule.values)) for rule in schema.accepted_values]
    assert actual == [("unit", ["volt", "unset"])], actual


def check(project):
    database = project / "meters.duckdb"
    write_project(project, database)
    original = read_rows(database)
    for model, unit in MODEL_UNITS.items():
        assert original[model] == [
            (str(i), "meter", unit if i < 4 else "unset") for i in range(1, 5)
        ]

    manifest = project / "target" / "manifest.json"
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    nodes = payload["nodes"]

    def dispatch(model, mode="dry_run", *extra, success=True):
        return run(
            project,
            "dataforge-dbt",
            "--project-dir",
            ".",
            "--profiles-path",
            "profiles.yml",
            "--target-path",
            "target",
            "--relation",
            f"lab_{model}.readings",
            "--column",
            "unit",
            "--mode",
            mode,
            *extra,
            success=success,
        )

    for ordered in (nodes, dict(reversed(nodes.items())), ownership_controls(nodes)):
        manifest.write_text(json.dumps({**payload, "nodes": ordered}), encoding="utf-8")
        for model in MODEL_UNITS:
            expected = (
                f"dbt model=model.meters.{model} authoritative columns={sorted(MODEL_RULES[model])}"
            )
            logs = dispatch(model)
            assert any(line.endswith(expected) for line in logs.splitlines()), logs
            assert read_rows(database) == original
    check_store_rules(project)
    assert read_rows(database) == original
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    held = dispatch("field", "apply", success=False)
    assert "no operations" in held.lower(), held
    assert read_rows(database) == original

    field_id = "model.meters.field"
    missing = {key: node for key, node in nodes.items() if key != field_id}
    extra_id = "model.meters.extra"
    duplicate = {**nodes, extra_id: {**nodes[field_id], "name": "extra", "unique_id": extra_id}}
    for incomplete in (missing, duplicate):
        manifest.write_text(json.dumps({**payload, "nodes": incomplete}), encoding="utf-8")
        assert "no unique dbt model" in dispatch("field").lower()
        assert "no unique dbt model" in dispatch("field", "apply", success=False).lower()
        assert read_rows(database) == original

    manifest.unlink()
    manifest.mkdir()
    assert "readable file" in dispatch("field", "apply", success=False)
    assert read_rows(database) == original
    manifest.rmdir()
    manifest.write_text(json.dumps({**payload, "nodes": duplicate}), encoding="utf-8")

    # The owner supplies a separate premise for one calibration correction.
    schema = project / "calibration.json"
    schema.write_text(
        json.dumps(
            {
                "columns": {"id": "str", "instrument": "str", "unit": "str"},
                "functional_dependencies": [{"determinant": ["instrument"], "dependent": "unit"}],
            }
        ),
        encoding="utf-8",
    )
    assert schema.name in dispatch("field", "apply", "--schema", str(schema))
    expected = {**original, "field": [*original["field"][:3], ("4", "meter", "volt")]}
    assert read_rows(database) == expected
    (receipt,) = (project / "target" / "dataforge_txns").glob("*.jsonl")
    txn = json.loads(receipt.read_text(encoding="utf-8"))["apply_receipt"]["txn_id"]
    run(project, "dataforge", "revert", txn, "--search-root", "target", "--json")
    assert read_rows(database) == original
    if os.name == "posix":
        state = project / "target" / ".dataforge"
        for private in (
            state / "snapshots" / f"{txn}.bin",
            state / "transactions" / f"{txn}.jsonl",
        ):
            mode = stat.S_IMODE(private.stat().st_mode)
            print(f"Restored both relations. {private.parent.name} mode {oct(mode)}")
            assert mode == 0o600, (private.parent.name, oct(mode))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        check(Path(directory))
