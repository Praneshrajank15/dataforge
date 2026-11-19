"""Small string-preserving table primitives for DataForge core paths.

The CLI hot path should not need pandas just to profile or repair a CSV.
This module provides the narrow DataFrame-like surface that DataForge's
detectors, repairers, and verifier actually need.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol, cast, overload

SUPPORTED_TABLE_EXTENSIONS: tuple[str, ...] = (".csv", ".parquet", ".jsonl", ".ndjson")


class TableLike(Protocol):
    """Protocol for the tabular surface consumed by DataForge core logic.

    Two implementations satisfy this: `Table` below, and `pandas.DataFrame`. They are **not**
    interchangeable for performance, and the split in practice is total:

    * the CLI reads CSV through `read_csv`, so user-facing runs always use `Table`;
    * benchmarks and evaluation harnesses in `scripts/` build a `pandas.DataFrame`.

    The consequence worth knowing about is `column_revision`, which `Table` provides and
    `DataFrame` does not. `DeterminantGroupIndex` uses it as a cache stamp, so a `DataFrame`
    silently takes the uncached branch -- one scan per fix -- while `Table` reuses the grouping.
    A harness measuring a `DataFrame` is therefore not measuring the shipped path.

    Verdict parity between the two is asserted by `tests/property/test_representation_parity.py`
    and must stay asserted; cost parity does not hold and is not claimed. New performance
    measurements should use `Table`. See `docs/trust/fd-repair-scalability.md` for which published
    figures are affected.
    """

    @property
    def columns(self) -> Any: ...

    @property
    def index(self) -> Any: ...

    @property
    def at(self) -> Any: ...

    def __getitem__(self, key: str) -> Any: ...

    def copy(self, deep: bool = True) -> Any: ...

    def to_csv(
        self,
        buffer: io.StringIO,
        *,
        index: bool = False,
        lineterminator: str = "\n",
    ) -> None: ...


class ColumnView(Sequence[str]):
    """Read-only column view with the small API repairers expect."""

    def __init__(self, values: Sequence[str]) -> None:
        self._values = values

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    @overload
    def __getitem__(self, index: int) -> str: ...

    @overload
    def __getitem__(self, index: slice) -> Sequence[str]: ...

    def __getitem__(self, index: int | slice) -> str | Sequence[str]:
        return self._values[index]

    def tolist(self) -> list[str]:
        """Return a list copy, matching pandas Series enough for detectors."""
        return list(self._values)


class _AtIndexer:
    """``table.at[row, column]`` getter/setter compatibility shim."""

    def __init__(self, table: Table) -> None:
        self._table = table

    def __getitem__(self, key: tuple[int, str]) -> str:
        row, column = key
        return self._table.cell(row, column)

    def __setitem__(self, key: tuple[int, str], value: object) -> None:
        row, column = key
        self._table.set_cell(row, column, value)


class Table:
    """In-memory CSV table with string-preserving cells."""

    def __init__(self, columns: Sequence[str], rows: Iterable[dict[str, object]]) -> None:
        self._columns = [str(column) for column in columns]
        # Membership is checked on EVERY cell read and write. `column not in self._columns` is a
        # linear scan of a list, so at 100 columns it cost 100 string comparisons to fetch one
        # value -- and it multiplied every per-row loop in the detectors, the repairers and both
        # verifiers. The set is derived from the same list in the same place, so the two cannot
        # disagree; `_columns` is kept because CSV column ORDER is part of the output contract.
        self._column_set = frozenset(self._columns)
        self._rows: list[dict[str, str]] = [
            {
                column: "" if row.get(column) is None else str(row.get(column, ""))
                for column in self._columns
            }
            for row in rows
        ]
        # Per-column write counter, so a cache over this table can prove it is not stale instead
        # of hoping. An index that groups rows by a set of columns is invalidated by a write to
        # one of THOSE columns and by nothing else -- notably, an FD repair writes the dependent
        # column, which cannot change a grouping keyed on the determinant. Without a stamp the
        # only safe options are rebuilding per call (no reuse) or caching over a mutable table
        # (unsound), which is exactly why docs/trust/fd-repair-scalability.md declined the index.
        self._column_revision: dict[str, int] = dict.fromkeys(self._columns, 0)
        self.at = _AtIndexer(self)

    @property
    def columns(self) -> list[str]:
        """Return column names in CSV order."""
        return list(self._columns)

    @property
    def index(self) -> range:
        """Return zero-based row positions."""
        return range(len(self._rows))

    @property
    def empty(self) -> bool:
        """Return whether the table has no rows."""
        return not self._rows

    @overload
    def __getitem__(self, key: str) -> ColumnView: ...

    @overload
    def __getitem__(self, key: list[str]) -> Table: ...

    @overload
    def __getitem__(self, key: tuple[str, ...]) -> Table: ...

    def __getitem__(self, key: str | list[str] | tuple[str, ...]) -> ColumnView | Table:
        if isinstance(key, str):
            if key not in self._column_set:
                raise KeyError(key)
            return ColumnView([row.get(key, "") for row in self._rows])
        columns = [str(column) for column in key]
        for column in columns:
            if column not in self._column_set:
                raise KeyError(column)
        return Table(
            columns, ({column: row.get(column, "") for column in columns} for row in self._rows)
        )

    def __len__(self) -> int:
        return len(self._rows)

    def copy(self, deep: bool = True) -> Table:
        """Return an independent table copy."""
        del deep
        return Table(self._columns, (dict(row) for row in self._rows))

    def cell(self, row: int, column: str) -> str:
        """Return a cell value."""
        if column not in self._column_set:
            raise KeyError(column)
        return self._rows[row].get(column, "")

    def set_cell(self, row: int, column: str, value: object) -> None:
        """Set a cell value after validating the column."""
        if column not in self._column_set:
            raise KeyError(column)
        self._rows[row][column] = "" if value is None else str(value)
        self._column_revision[column] = self._column_revision.get(column, 0) + 1

    def column_revision(self, column: str) -> int:
        """Return how many times this column has been written.

        Monotonic and per column. A cache keyed on a tuple of these for the columns it depends on
        is invalidated exactly when one of those columns changes.
        """
        if column not in self._column_set:
            raise KeyError(column)
        return self._column_revision.get(column, 0)

    def iter_records(self, columns: Sequence[str] | None = None) -> Iterator[dict[str, str]]:
        """Yield row dictionaries in table order."""
        selected = self._columns if columns is None else [str(column) for column in columns]
        for row in self._rows:
            yield {column: row.get(column, "") for column in selected}

    def to_dict(self, orient: str = "records") -> list[dict[str, str]]:
        """Return records in the pandas-compatible orientation used by DataForge."""
        if orient != "records":
            raise ValueError("Only orient='records' is supported.")
        return list(self.iter_records())

    def to_csv(
        self, buffer: io.StringIO, *, index: bool = False, lineterminator: str = "\n"
    ) -> None:
        """Write the table as CSV to a text buffer."""
        if index:
            raise ValueError("Table.to_csv does not support index=True.")
        writer = csv.DictWriter(buffer, fieldnames=self._columns, lineterminator=lineterminator)
        writer.writeheader()
        for row in self._rows:
            writer.writerow({column: row.get(column, "") for column in self._columns})


def read_parquet(path: Path) -> Table:
    """Read a Parquet file as a string-preserving ``Table``."""
    import pyarrow.parquet as pq  # type: ignore[import-untyped]

    arrow_table = pq.read_table(path)
    columns = [str(name) for name in arrow_table.column_names]
    pydict = arrow_table.to_pydict()
    num_rows = arrow_table.num_rows
    rows: list[dict[str, object]] = [
        {col: "" if pydict[col][row_idx] is None else str(pydict[col][row_idx]) for col in columns}
        for row_idx in range(num_rows)
    ]
    return Table(columns, rows)


def table_to_parquet_bytes(table: TableLike) -> bytes:
    """Serialize a table-like object to deterministic Parquet bytes with string columns."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    cols = column_names(table)
    arrays = [
        pa.array([str(val) for val in column_values(table, col)], type=pa.string()) for col in cols
    ]
    arrow_table = pa.Table.from_arrays(arrays, names=cols)
    buffer = io.BytesIO()
    pq.write_table(arrow_table, buffer, compression="snappy", write_statistics=False)
    return buffer.getvalue()


def _coerce_string_to_arrow_scalar(
    raw_value: str,
    arrow_type: Any,
    *,
    nullable: bool,
    column: str,
) -> Any:
    """Coerce a repaired string cell value back to its column's original Arrow type.

    Untouched columns are never passed through this function; only modified cells are coerced,
    and unsupported or unconvertible types fail closed with ``ValueError`` rather than silently
    downgrading the column schema to ``string``.
    """
    import pyarrow as pa

    if pa.types.is_dictionary(arrow_type):
        return _coerce_string_to_arrow_scalar(
            raw_value, arrow_type.value_type, nullable=nullable, column=column
        )
    if pa.types.is_string(arrow_type) or pa.types.is_large_string(arrow_type):
        return raw_value
    if raw_value == "":
        if nullable:
            return None
        raise ValueError(
            f"Cannot write empty/null value to non-nullable Parquet column '{column}' ({arrow_type})."
        )
    if pa.types.is_boolean(arrow_type):
        lowered = raw_value.strip().lower()
        if lowered in {"true", "1"}:
            return True
        if lowered in {"false", "0"}:
            return False
        raise ValueError(
            f"Cannot coerce {raw_value!r} to boolean for Parquet column '{column}'."
        )
    if pa.types.is_integer(arrow_type):
        stripped = raw_value.strip()
        try:
            return int(stripped)
        except ValueError as exc:
            raise ValueError(
                f"Cannot coerce {raw_value!r} to integer ({arrow_type}) for Parquet column '{column}'."
            ) from exc
    if pa.types.is_floating(arrow_type):
        try:
            return float(raw_value.strip())
        except ValueError as exc:
            raise ValueError(
                f"Cannot coerce {raw_value!r} to float ({arrow_type}) for Parquet column '{column}'."
            ) from exc
    if pa.types.is_decimal(arrow_type):
        try:
            return Decimal(raw_value.strip())
        except InvalidOperation as exc:
            raise ValueError(
                f"Cannot coerce {raw_value!r} to decimal ({arrow_type}) for Parquet column '{column}'."
            ) from exc
    if pa.types.is_date(arrow_type):
        text = raw_value.strip()
        try:
            return date.fromisoformat(text)
        except ValueError:
            try:
                return datetime.fromisoformat(text).date()
            except ValueError as exc:
                raise ValueError(
                    f"Cannot coerce {raw_value!r} to date ({arrow_type}) for Parquet column '{column}'."
                ) from exc
    if pa.types.is_timestamp(arrow_type):
        try:
            return datetime.fromisoformat(raw_value.strip())
        except ValueError as exc:
            raise ValueError(
                f"Cannot coerce {raw_value!r} to timestamp ({arrow_type}) for Parquet column '{column}'."
            ) from exc
    raise ValueError(
        f"Unsupported Parquet Arrow type '{arrow_type}' for cell mutation in column '{column}'."
    )


def apply_cell_fixes_to_parquet_bytes(source_bytes: bytes, fixes: Sequence[Any]) -> bytes:
    """Apply cell fixes in-place onto Parquet bytes while preserving Arrow schema, types, and NULLs.

    Every untouched column retains its exact original Arrow array, type, nullability, and
    metadata. Only modified columns are rebuilt, coercing each edited cell back into the
    column's declared Arrow type and failing closed on incompatible values.
    """
    import pyarrow as pa
    import pyarrow.parquet as pq

    source_buf = io.BytesIO(source_bytes)
    parquet_file = pq.ParquetFile(source_buf)
    metadata = parquet_file.metadata
    compression: str = "snappy"
    if metadata is not None and metadata.num_row_groups > 0 and metadata.num_columns > 0:
        raw_codec = str(metadata.row_group(0).column(0).compression).lower()
        if raw_codec == "uncompressed":
            compression = "none"
        elif raw_codec in {"snappy", "gzip", "brotli", "lz4", "zstd"}:
            compression = raw_codec

    arrow_table = parquet_file.read()
    fixes_by_col: dict[str, list[Any]] = {}
    for fix in fixes:
        fixes_by_col.setdefault(str(fix.column), []).append(fix)

    updated = arrow_table
    for col, col_fixes in fixes_by_col.items():
        col_idx = updated.schema.get_field_index(col)
        if col_idx < 0:
            raise ValueError(f"Column '{col}' not found in Parquet schema.")
        field = updated.schema.field(col_idx)
        py_values = updated.column(col_idx).to_pylist()
        for fix in col_fixes:
            row_idx = int(fix.row)
            if row_idx < 0 or row_idx >= len(py_values):
                raise ValueError(f"Row {row_idx} is out of bounds for Parquet table.")
            py_values[row_idx] = _coerce_string_to_arrow_scalar(
                str(fix.new_value),
                field.type,
                nullable=field.nullable,
                column=col,
            )
        try:
            new_array = pa.array(py_values, type=field.type)
        except (pa.ArrowInvalid, pa.ArrowTypeError, OverflowError, ValueError) as exc:
            raise ValueError(
                f"Failed to encode repaired values for Parquet column '{col}' ({field.type}): {exc}"
            ) from exc
        updated = updated.set_column(col_idx, field, new_array)

    out_buf = io.BytesIO()
    pq.write_table(updated, out_buf, compression=compression)
    return out_buf.getvalue()


def _infer_jsonl_column_type(records: list[dict[str, Any]], column: str) -> str:
    """Return dominant JSON scalar type for ``column`` across non-null cells."""
    counts: dict[str, int] = {"bool": 0, "int": 0, "float": 0, "str": 0}
    for rec in records:
        if column not in rec or rec[column] is None:
            continue
        val = rec[column]
        if isinstance(val, bool):
            counts["bool"] += 1
        elif isinstance(val, int):
            counts["int"] += 1
        elif isinstance(val, float):
            counts["float"] += 1
        elif isinstance(val, str):
            counts["str"] += 1
    if counts["str"] > 0 and counts["str"] >= max(counts["bool"], counts["int"], counts["float"]):
        return "str"
    if counts["float"] > 0 and counts["float"] + counts["int"] > counts["str"]:
        return "float"
    if counts["int"] > 0 and counts["int"] >= counts["bool"]:
        return "int"
    if counts["bool"] > 0:
        return "bool"
    return "str"


def _coerce_jsonl_cell(
    raw_value: str,
    *,
    original_value: Any,
    has_original: bool,
    dominant_type: str,
    column: str,
) -> Any:
    """Coerce a repaired string cell back to its JSONL column's native JSON type."""
    if has_original and isinstance(original_value, (list, dict)):
        try:
            parsed = json.loads(raw_value)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"Refusing to overwrite structured JSON field '{column}' with non-JSON string."
            ) from exc
        if type(parsed) is not type(original_value):
            raise ValueError(
                f"Refusing to change structured JSON field '{column}' from "
                f"{type(original_value).__name__} to {type(parsed).__name__}."
            )
        return parsed

    if has_original and original_value is not None:
        if isinstance(original_value, bool):
            target = "bool"
        elif isinstance(original_value, int):
            target = "int"
        elif isinstance(original_value, float):
            target = "float"
        else:
            target = dominant_type if dominant_type != "str" else "str"
    else:
        target = dominant_type

    if raw_value == "":
        if (has_original and original_value is None) or target in {"bool", "int", "float"}:
            return None
        return ""
    if target == "bool":
        lowered = raw_value.strip().lower()
        if lowered in {"true", "1"}:
            return True
        if lowered in {"false", "0"}:
            return False
        raise ValueError(f"Cannot coerce {raw_value!r} to JSON boolean for column '{column}'.")
    if target == "int":
        try:
            return int(raw_value.strip())
        except ValueError as exc:
            raise ValueError(
                f"Cannot coerce {raw_value!r} to JSON integer for column '{column}'."
            ) from exc
    if target == "float":
        stripped = raw_value.strip()
        if has_original and isinstance(original_value, int) and not isinstance(original_value, bool):
            try:
                return int(stripped)
            except ValueError:
                pass
        try:
            return float(stripped)
        except ValueError as exc:
            raise ValueError(
                f"Cannot coerce {raw_value!r} to JSON float for column '{column}'."
            ) from exc
    return raw_value


def apply_cell_fixes_to_jsonl_bytes(source_bytes: bytes, fixes: Sequence[Any]) -> bytes:
    """Apply cell fixes onto UTF-8 JSONL bytes while preserving native JSON types and sparse keys."""
    text = source_bytes.decode("utf-8-sig")
    records: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        parsed = json.loads(stripped)
        if not isinstance(parsed, dict):
            raise ValueError(
                f"JSONL line {line_no} must be a JSON object, got {type(parsed).__name__}."
            )
        records.append(parsed)

    dominant_types: dict[str, str] = {}
    for fix in fixes:
        col = str(fix.column)
        if col not in dominant_types:
            dominant_types[col] = _infer_jsonl_column_type(records, col)

    for fix in fixes:
        row_idx = int(fix.row)
        col = str(fix.column)
        if row_idx < 0 or row_idx >= len(records):
            raise ValueError(f"Row {row_idx} is out of bounds for JSONL table.")
        rec = records[row_idx]
        has_original = col in rec
        original_value = rec.get(col)
        rec[col] = _coerce_jsonl_cell(
            str(fix.new_value),
            original_value=original_value,
            has_original=has_original,
            dominant_type=dominant_types[col],
            column=col,
        )

    lines = [
        json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        for record in records
    ]
    payload = ("\n".join(lines) + "\n") if lines else ""
    return payload.encode("utf-8")


def read_jsonl(path: Path) -> Table:
    """Read a UTF-8 JSON Lines (``.jsonl`` / ``.ndjson``) file as a string-preserving ``Table``."""
    columns: list[str] = []
    seen_columns: set[str] = set()
    records: list[dict[str, object]] = []
    with path.open("r", encoding="utf-8-sig") as handle:
        for line_no, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            parsed = json.loads(stripped)
            if not isinstance(parsed, Mapping):
                raise ValueError(
                    f"JSONL line {line_no} in '{path}' must be a JSON object, got {type(parsed).__name__}."
                )
            row_dict: dict[str, object] = {}
            for key, val in parsed.items():
                col_name = str(key)
                if col_name not in seen_columns:
                    seen_columns.add(col_name)
                    columns.append(col_name)
                row_dict[col_name] = "" if val is None else str(val)
            records.append(row_dict)
    return Table(columns, records)


def table_to_jsonl_bytes(table: TableLike) -> bytes:
    """Serialize a table-like object to deterministic UTF-8 JSON Lines bytes."""
    cols = column_names(table)
    total = row_count(table)
    lines = [
        json.dumps(
            {col: cell_value(table, row_idx, col) for col in cols},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        for row_idx in range(total)
    ]
    payload = ("\n".join(lines) + "\n") if lines else ""
    return payload.encode("utf-8")


def read_table(path: Path) -> Table:
    """Read a tabular file (``.csv``, ``.parquet``, ``.jsonl``, ``.ndjson``) as a ``Table``."""
    suffix = Path(path).suffix.lower()
    if suffix == ".parquet":
        return read_parquet(Path(path))
    if suffix in {".jsonl", ".ndjson"}:
        return read_jsonl(Path(path))
    with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        columns = list(reader.fieldnames or [])
        return Table(columns, reader)


def read_csv(path: Path) -> Table:
    """Read a tabular file (CSV, Parquet, or JSONL) as a string-preserving ``Table``."""
    return read_table(Path(path))


def table_to_csv_bytes(table: TableLike) -> bytes:
    """Serialize a table-like object to UTF-8 CSV bytes."""
    output = io.StringIO()
    if isinstance(table, Table):
        table.to_csv(output, index=False, lineterminator="\n")
    else:
        # pandas-compatible fallback for tests and optional integrations.
        table.to_csv(output, index=False, lineterminator="\n")
    return output.getvalue().encode("utf-8")


def table_to_bytes(table: TableLike, path: Path | str | None = None) -> bytes:
    """Serialize a table-like object to bytes matching ``path``'s file extension."""
    if path is not None:
        suffix = Path(path).suffix.lower()
        if suffix == ".parquet":
            return table_to_parquet_bytes(table)
        if suffix in {".jsonl", ".ndjson"}:
            return table_to_jsonl_bytes(table)
    return table_to_csv_bytes(table)


def column_names(table: TableLike) -> list[str]:
    """Return table column names as strings."""
    return [str(column) for column in table.columns]


def row_count(table: TableLike) -> int:
    """Return the number of rows in a table-like object."""
    return len(table.index)


def column_values(table: TableLike, column: str) -> list[Any]:
    """Return all values for one column."""
    values = table[column]
    if hasattr(values, "tolist"):
        return list(values.tolist())
    return list(values)


def cell_value(table: TableLike, row: int, column: str) -> str:
    """Return a cell value as a string."""
    return str(table.at[row, column])


def set_cell_value(table: TableLike, row: int, column: str, value: object) -> None:
    """Set a cell value on a table-like object."""
    table.at[row, column] = value


def copy_table(table: TableLike) -> TableLike:
    """Return a deep copy of a table-like object."""
    copied = table.copy(deep=True)
    return cast(TableLike, copied)
