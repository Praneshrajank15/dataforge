"""The one read-only SQL sandbox for every agent-facing SQL_QUERY surface.

Two surfaces let an untrusted model run SQL over the working table: the OpenEnv
environment (``dataforge.env.environment``) and the verified agent executor
(``dataforge.agent.executor``). Until 2026-11-10 they had separate checks, and they had
drifted: the environment parsed with sqlglot and restricted relations, while the executor
accepted anything matching ``^select`` -- so ``SELECT * FROM read_text('.env')`` returned
host file contents into the agent's observation. Measured, not inferred.

The defence is two independent layers, so a gap in either is not a breach:

1. **Static.** sqlglot must parse exactly one ``SELECT``; every relation must be ``data`` or
   a CTE defined in the same statement; known file/network/extension fragments are refused.
2. **Engine.** The DuckDB connection is opened in-memory, the table is registered, and only
   then is ``enable_external_access`` turned off and the configuration locked, so DuckDB
   itself refuses filesystem and network I/O even for a function layer 1 never heard of.
"""

from __future__ import annotations

from typing import Any

__all__ = ["run_readonly_select", "validate_readonly_sql_query"]

_BLOCKED_SQL_FRAGMENTS = (
    "attach",
    "call ",
    "copy ",
    "csv_scan",
    "delta_scan",
    "detach",
    "duckdb_databases",
    "duckdb_extensions",
    "duckdb_files",
    "duckdb_secrets",
    "duckdb_settings",
    "filename",
    "from_csv_auto",
    "from_json",
    "from_parquet",
    "glob(",
    "http://",
    "https://",
    "httpfs",
    "iceberg_scan",
    "install",
    "json_scan",
    "load ",
    "mysql_scan",
    "parquet_scan",
    "postgres_scan",
    "pragma",
    "read_blob",
    "read_csv",
    "read_json",
    "read_ndjson",
    "read_parquet",
    "read_text",
    "s3://",
    "sniff_csv",
    "sqlite_scan",
)


def _rejected(reason: str, suggestion: str) -> dict[str, str]:
    return {"verdict": "rejected", "reason": reason, "suggested_constraint": suggestion}


def validate_readonly_sql_query(query: str) -> dict[str, str] | None:
    """Return ``None`` if ``query`` is a single read-only SELECT over ``data``.

    Otherwise return an error payload with ``verdict`` (``"rejected"`` for a policy refusal,
    ``"error"`` for unparseable SQL), ``reason`` and ``suggested_constraint``.
    """
    import sqlglot
    import sqlglot.expressions as exp

    stripped = query.strip()
    single = _rejected(
        "Exactly one SELECT statement is allowed.", "Use a single read-only SELECT statement."
    )
    if not stripped or ";" in stripped.rstrip(";"):
        return single
    try:
        parsed = [stmt for stmt in sqlglot.parse(stripped, read="duckdb") if stmt is not None]
    except sqlglot.errors.ParseError as exc:
        return {
            "verdict": "error",
            "reason": str(exc),
            "suggested_constraint": "Use valid SQL syntax",
        }
    if len(parsed) != 1:
        return single

    normalized = f" {stripped.lower()} "
    if any(fragment in normalized for fragment in _BLOCKED_SQL_FRAGMENTS):
        return _rejected(
            "SQL_QUERY may only read from the registered data relation.",
            "Query the in-memory data table without file, network, extension, or table functions.",
        )

    stmt = parsed[0]
    if stmt.key != "select":
        return _rejected(
            f"Only SELECT queries allowed, got {stmt.key.upper()}", "Use SELECT statements only"
        )
    allowed = {"data"} | {
        cte.alias_or_name.lower() for cte in stmt.find_all(exp.CTE) if cte.alias_or_name
    }
    for table in stmt.find_all(exp.Table):
        if not table.name or table.name.lower() not in allowed:
            return _rejected(
                "SQL_QUERY may only reference the registered data relation; "
                f"got '{table.name or table.sql()}'.",
                "Use FROM data for tabular queries.",
            )
    return None


def run_readonly_select(
    relation: Any, query: str, max_rows: int
) -> tuple[list[str], list[tuple[Any, ...]]]:
    """Execute an already-validated query against ``relation`` registered as ``data``.

    External access is disabled and the configuration locked AFTER registration and BEFORE
    the query runs. Raises ``duckdb.Error`` on engine errors (including a refused file read).
    """
    import duckdb

    connection = duckdb.connect(":memory:")
    try:
        connection.register("data", relation)
        connection.execute("SET enable_external_access = false")
        connection.execute("SET lock_configuration = true")
        cursor = connection.execute(query)
        columns = [c[0] for c in cursor.description] if cursor.description else []
        rows = cursor.fetchmany(max_rows)
    finally:
        connection.close()
    return columns, rows
