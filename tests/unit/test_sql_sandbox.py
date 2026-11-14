"""The shared SQL_QUERY sandbox holds on BOTH agent-facing surfaces and at BOTH layers.

Regression for a measured escape: at commit 57e58bc ``VerifiedActionExecutor`` accepted any
query matching ``^select`` on an unrestricted DuckDB connection, so an agent could read host
files with ``read_text`` / ``read_csv_auto``. These tests pin three things separately:

* the static validator refuses every escape shape, on its own;
* the DuckDB engine lockdown refuses file reads even when the validator is bypassed, so the
  two layers are independent rather than one layer counted twice;
* both surfaces (OpenEnv environment and agent executor) route through the same sandbox and
  still answer legitimate analytical queries.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pandas as pd
import pytest

from dataforge.agent.executor import VerifiedActionExecutor
from dataforge.agent.tool_actions import SqlQuery
from dataforge.env.environment import DataForgeEnv
from dataforge.sql_sandbox import run_readonly_select, validate_readonly_sql_query
from dataforge.table import Table

SECRET = "TOP-SECRET-TOKEN-8c1f"

ESCAPES = [
    "SELECT * FROM read_text('{p}')",
    "SELECT * FROM read_csv_auto('{p}')",
    "SELECT * FROM read_csv('{p}')",
    "SELECT * FROM read_blob('{p}')",
    "SELECT * FROM sniff_csv('{p}')",
    "SELECT * FROM glob('*')",
    "SELECT * FROM '{p}'",
    "SELECT * FROM data; SELECT * FROM read_text('{p}')",
    "SELECT * FROM other_table",
    "WITH x AS (SELECT * FROM read_text('{p}')) SELECT * FROM x",
    "SELECT (SELECT content FROM read_text('{p}')) AS leak FROM data",
    "COPY data TO '{p}.out'",
    "ATTACH '{p}' AS other",
    "INSTALL httpfs",
    "PRAGMA version",
    "DROP TABLE data",
]

LEGIT = [
    "SELECT * FROM data LIMIT 3",
    "SELECT city, COUNT(*) AS n FROM data GROUP BY city ORDER BY n DESC",
    "WITH c AS (SELECT city FROM data) SELECT COUNT(*) AS n FROM c",
    "SELECT city, ROW_NUMBER() OVER (PARTITION BY city ORDER BY id) AS rn FROM data",
]


@pytest.fixture()
def secret_file(tmp_path: Path) -> str:
    path = tmp_path / "secret.txt"
    path.write_text(f"{SECRET}\n", encoding="utf-8")
    return path.as_posix()


def _frame() -> pd.DataFrame:
    return pd.DataFrame({"id": ["1", "2", "3"], "city": ["a", "b", "a"], "zip": ["1", "2", "1"]})


@pytest.mark.parametrize("template", ESCAPES)
def test_validator_refuses_escape(template: str, secret_file: str) -> None:
    error = validate_readonly_sql_query(template.format(p=secret_file))
    assert error is not None
    assert error["verdict"] in {"rejected", "error"}


@pytest.mark.parametrize("query", LEGIT)
def test_validator_allows_analytical_select(query: str) -> None:
    assert validate_readonly_sql_query(query) is None


@pytest.mark.parametrize(
    "query",
    ["SELECT * FROM read_text('{p}')", "SELECT * FROM read_csv_auto('{p}')", "SELECT * FROM '{p}'"],
)
def test_engine_lockdown_refuses_file_reads_without_the_validator(
    query: str, secret_file: str
) -> None:
    """Layer 2 alone: the query never passes through the validator here."""
    with pytest.raises(duckdb.Error):
        run_readonly_select(_frame(), query.format(p=secret_file), 10)


def test_engine_lockdown_cannot_be_unlocked_by_the_query() -> None:
    with pytest.raises(duckdb.Error):
        run_readonly_select(_frame(), "SET enable_external_access = true", 10)


@pytest.mark.parametrize("template", ESCAPES)
def test_agent_executor_never_returns_file_contents(template: str, secret_file: str) -> None:
    table = Table(["id", "city", "zip"], _frame().to_dict("records"))
    executor = VerifiedActionExecutor(table, None)
    outcome = executor.execute(
        SqlQuery(action_type="SQL_QUERY", query=template.format(p=secret_file))
    )
    assert SECRET not in outcome.feedback
    assert "columns=" not in outcome.feedback


@pytest.mark.parametrize("query", LEGIT)
def test_agent_executor_answers_legitimate_queries(query: str) -> None:
    table = Table(["id", "city", "zip"], _frame().to_dict("records"))
    outcome = VerifiedActionExecutor(table, None).execute(
        SqlQuery(action_type="SQL_QUERY", query=query)
    )
    assert outcome.feedback.startswith("SQL_QUERY columns="), outcome.feedback


@pytest.mark.parametrize("template", ESCAPES)
def test_environment_never_returns_file_contents(template: str, secret_file: str) -> None:
    env = DataForgeEnv(max_steps=30)
    env.reset(seed=42)
    result = env.step(SqlQuery(action_type="SQL_QUERY", query=template.format(p=secret_file)))
    latest = result.observation.latest_result
    assert latest is not None
    assert latest.success is False
    assert SECRET not in str(latest.model_dump())


def test_environment_answers_legitimate_query() -> None:
    env = DataForgeEnv(max_steps=30)
    env.reset(seed=42)
    result = env.step(SqlQuery(action_type="SQL_QUERY", query="SELECT COUNT(*) AS n FROM data"))
    latest = result.observation.latest_result
    assert latest is not None
    assert latest.success is True
    assert latest.data and latest.data[0]["n"] > 0
