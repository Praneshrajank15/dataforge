"""Capture disposable delta-rs writes and read back the committed versions."""

import json
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns

import pyarrow as pa
import pyarrow.parquet as pq
from deltalake import DeltaTable, write_deltalake
from deltalake.schema import Field, PrimitiveType, StructType

BEFORE = [{"id": 1, "s": {"x": 1}}, {"id": 2, "s": {"x": 2}}]
SOURCE = [{"id": 1, "s": {"x": 9, "y": "a"}}]
WITH_NULL = [BEFORE[0], {"id": 2, "s": None}]
TRANSFER_BEFORE = [
    {"id": 44, "s": {"x": 4}, "amount": 100},
    {"id": 8, "s": {"x": 2}, "amount": 3},
    {"id": 27, "s": {"x": 7}, "amount": 10},
]
TRANSFER_SOURCE = [{"id": 8, "s": {"x": 9, "y": "a"}, "amount": 20}]


def field_type(arrow_type):
    if pa.types.is_struct(arrow_type):
        return {field.name: field_type(field.type) for field in arrow_type}
    if pa.types.is_string(arrow_type) or pa.types.is_large_string(arrow_type):
        return "string"
    return str(arrow_type)


def receive(root):
    table = DeltaTable(root.as_posix())
    data = table.to_pyarrow_table()
    files = []
    for uri in table.file_uris():
        file = Path(uri).resolve()
        if not file.is_relative_to(root.resolve()):
            raise ValueError(f"Active file is outside the fixture: {file}")
        files.append({"name": file.name, "rows": pq.read_table(file).to_pylist()})
    return {
        "version": table.version(),
        "schema": str(data.schema),
        "fields": {field.name: field_type(field.type) for field in data.schema},
        "rows": data.to_pylist(),
        "active_files": files,
    }


def read_fresh(root):
    """Open a new catalog handle in a process independent of the writer."""
    result = subprocess.check_output(
        [sys.executable, "-I", __file__, "receive", str(root)], text=True, timeout=35
    )
    return json.loads(result)


def replay(root, before, source, *, widen_first=False, scalar_only=False):
    write_deltalake(root.as_posix(), pa.Table.from_pylist(before))
    initial = read_fresh(root)
    table = DeltaTable(root.as_posix())
    if widen_first:
        table.alter.add_columns(
            Field(
                "s",
                StructType(
                    [Field("x", PrimitiveType("long")), Field("y", PrimitiveType("string"))]
                ),
            )
        )
        table = DeltaTable(root.as_posix())
    start = perf_counter_ns()
    merger = table.merge(
        pa.Table.from_pylist(source),
        "target.id = source.id",
        source_alias="source",
        target_alias="target",
        merge_schema=not widen_first,
    )
    if scalar_only:
        merger = merger.when_matched_update({"amount": "source.amount"})
        merger = merger.when_not_matched_insert(
            {"id": "source.id", "s": "source.s", "amount": "source.amount"}
        )
    else:
        merger = merger.when_matched_update_all().when_not_matched_insert_all()
    metrics = merger.execute()
    elapsed = perf_counter_ns() - start
    return {
        "before": initial,
        "source": source,
        "after": read_fresh(root),
        "metrics": metrics,
        "matched_fields": ["amount"] if scalar_only else ["s"],
        "merge_elapsed_ns": elapsed,
    }


def run_replay(output):
    edition = version("deltalake")
    with TemporaryDirectory(prefix="delta-merge-") as directory:
        root = Path(directory)
        cases = {
            "direct": replay(root / "direct", BEFORE, SOURCE),
            "workaround": replay(root / "workaround", BEFORE, SOURCE, widen_first=True),
            "transfer": replay(
                root / "transfer", TRANSFER_BEFORE, TRANSFER_SOURCE, scalar_only=True
            ),
            "transfer_workaround": replay(
                root / "transfer-workaround",
                TRANSFER_BEFORE,
                TRANSFER_SOURCE,
                widen_first=True,
                scalar_only=True,
            ),
        }
        if edition == "1.7.0":
            cases["legitimate_null"] = replay(root / "legitimate-null", WITH_NULL, SOURCE)
    result = {"python": sys.version, "deltalake": edition, "cases": cases}
    Path(output).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


def main():
    args = sys.argv[1:]
    if len(args) == 2 and args[0] == "receive":
        print(json.dumps(receive(Path(args[1]))))
        return
    (output,) = args
    run_replay(output)


if __name__ == "__main__":
    main()
