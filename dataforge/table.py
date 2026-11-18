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

    def __init__(
        self,
        columns: Sequence[str],
        rows: Iterable[dict[str, object]],
        *,
        _trusted_rows: list[dict[str, str]] | None = None,
    ) -> None:
        self._columns = [str(column) for column in columns]
        # Membership is checked on EVERY cell read and write. `column not in self._columns` is a
        # linear scan of a list, so at 100 columns it cost 100 string comparisons to fetch one
        # value -- and it multiplied every per-row loop in the detectors, the repairers and both
        # verifiers. The set is derived from the same list in the same place, so the two cannot
        # disagree; `_columns` is kept because CSV column ORDER is part of the output contract.
        self._column_set = frozenset(self._columns)
        if _trusted_rows is not None:
            self._rows = _trusted_rows
        else:
            self._rows = [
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
        self._column_cache: dict[str, list[str]] = {}
        self._cached_row_count: int = len(self._rows)
        self.at = _AtIndexer(self)

    def _get_column_list(self, column: str) -> list[str]:
        """Return the cached column vector, rebuilding if missing or if row count changed."""
        if column not in self._column_set:
            raise KeyError(column)
        if len(self._rows) != self._cached_row_count:
            self._column_cache.clear()
            self._cached_row_count = len(self._rows)
        cached = self._column_cache.get(column)
        if cached is None:
            cached = [row.get(column, "") for row in self._rows]
            self._column_cache[column] = cached
        return cached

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
            return ColumnView(self._get_column_list(key))
        columns = [str(column) for column in key]
        for column in columns:
            if column not in self._column_set:
                raise KeyError(column)
        return Table(
            columns,
            (),
            _trusted_rows=[
                {column: row.get(column, "") for column in columns} for row in self._rows
            ],
        )

    def __len__(self) -> int:
        return len(self._rows)

    def copy(self, deep: bool = True) -> Table:
        """Return an independent table copy."""
        del deep
        return Table(
            self._columns,
            (),
            _trusted_rows=[row.copy() for row in self._rows],
        )

    def cell(self, row: int, column: str) -> str:
        """Return a cell value."""
        if column not in self._column_set:
            raise KeyError(column)
        return self._rows[row].get(column, "")

    def set_cell(self, row: int, column: str, value: object) -> None:
        """Set a cell value after validating the column."""
        if column not in self._column_set:
            raise KeyError(column)
        str_val = "" if value is None else str(value)
        self._rows[row][column] = str_val
        self._column_revision[column] = self._column_revision.get(column, 0) + 1
        if len(self._rows) != self._cached_row_count:
            self._column_cache.clear()
            self._cached_row_count = len(self._rows)
        else:
            cached_col = self._column_cache.get(column)
            if cached_col is not None:
                cached_col[row] = str_val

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
        cols = self._columns
        writer = csv.writer(buffer, lineterminator=lineterminator)
        writer.writerow(cols)
        for row in self._rows:
            writer.writerow([row.get(column, "") for column in cols])


def read_parquet(path: Path) -> Table:
    """Read a Parquet file as a string-preserving ``Table``."""
    import pyarrow.parquet as pq  # type: ignore[import-untyped]

    arrow_table = pq.read_table(path)
    columns = [str(name) for name in arrow_table.column_names]
    pydict = arrow_table.to_pydict()
    num_rows = arrow_table.num_rows
    trusted_rows = [
        {col: "" if pydict[col][row_idx] is None else str(pydict[col][row_idx]) for col in columns}
        for row_idx in range(num_rows)
    ]
    return Table(columns, (), _trusted_rows=trusted_rows)


def table_to_parquet_bytes(table: TableLike) -> bytes:
    """Serialize a table-like object to deterministic Parquet bytes with string columns."""
    import pyarrow as pa  # type: ignore[import-untyped]
    import pyarrow.parquet as pq  # type: ignore[import-untyped]

    cols = column_names(table)
    arrays = [
        pa.array([str(val) for val in column_values(table, col)], type=pa.string()) for col in cols
    ]
    arrow_table = pa.Table.from_arrays(arrays, names=cols)
    buffer = io.BytesIO()
    pq.write_table(arrow_table, buffer, compression="snappy", write_statistics=False)
    return buffer.getvalue()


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
        raw_reader = csv.reader(handle)
        try:
            raw_header = next(raw_reader)
        except StopIteration:
            return Table([], (), _trusted_rows=[])
        columns = [str(col) for col in raw_header]
        num_cols = len(columns)
        trusted_rows: list[dict[str, str]] = []
        for raw_row in raw_reader:
            if not raw_row:
                continue
            row_len = len(raw_row)
            if row_len == num_cols:
                trusted_rows.append(dict(zip(columns, raw_row, strict=True)))
            elif row_len > num_cols:
                trusted_rows.append(dict(zip(columns, raw_row[:num_cols], strict=True)))
            else:
                padded = list(raw_row) + [""] * (num_cols - row_len)
                trusted_rows.append(dict(zip(columns, padded, strict=True)))
        return Table(columns, (), _trusted_rows=trusted_rows)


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
    if isinstance(table, Table):
        return list(table._get_column_list(column))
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
