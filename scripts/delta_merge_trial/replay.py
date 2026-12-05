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
        "rows": data.to_pylist(),
        "active_files": files,
    }


def read_fresh(root):
    """Open a new catalog handle in a process independent of the writer."""
    result = subprocess.check_output(
        [sys.executable, "-I", __file__, "receive", str(root)], text=True, timeout=35
    )
    return json.loads(result)


def replay(root, before, source, *, widen_first=False):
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
    metrics = (
        table.merge(
            pa.Table.from_pylist(source),
            "target.id = source.id",
            source_alias="source",
            target_alias="target",
            merge_schema=not widen_first,
        )
        .when_matched_update_all()
        .when_not_matched_insert_all()
        .execute()
    )
    elapsed = perf_counter_ns() - start
    return {
        "before": initial,
        "source": source,
        "after": read_fresh(root),
        "metrics": metrics,
        "merge_elapsed_ns": elapsed,
    }


def main():
    args = sys.argv[1:]
    if len(args) == 2 and args[0] == "receive":
        print(json.dumps(receive(Path(args[1]))))
        return
    (output,) = args
    with TemporaryDirectory(prefix="delta-merge-") as directory:
        root = Path(directory)
        cases = {
            "direct": replay(root / "direct", BEFORE, SOURCE),
            "workaround": replay(root / "workaround", BEFORE, SOURCE, widen_first=True),
        }
    result = {"python": sys.version, "deltalake": version("deltalake"), "cases": cases}
    Path(output).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
