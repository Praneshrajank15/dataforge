"""The FD group vote memo shares work while the group and its values stay current."""

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pandas as pd

from dataforge.detectors.base import FunctionalDependency, Issue, Schema, Severity
from dataforge.repairers.base import RetryContext
from dataforge.repairers.fd_violation import FDViolationRepairer
from dataforge.table import Table, set_cell_value

_SCHEMA = Schema(
    functional_dependencies=(FunctionalDependency(determinant=("code",), dependent="name"),)
)


def _issue(row: int, name: str) -> Issue:
    return Issue(
        row=row,
        column="name",
        issue_type="fd_violation",
        severity=Severity.UNSAFE,
        confidence=0.95,
        actual=name,
        reason="Functional dependency violated",
    )


def test_vote_is_reused_until_the_dependent_is_written() -> None:
    records = [
        {"code": "A", "name": "Beta", "other": ""},
        {"code": "A", "name": "Alpha", "other": ""},
        {"code": "A", "name": "Alpha", "other": ""},
    ]
    table = Table(tuple(records[0]), records)
    repairer = FDViolationRepairer(cache_dir=None)
    issue = _issue(0, "Beta")

    first = repairer.propose(issue, table, _SCHEMA)
    assert first is not None
    assert first.fix.new_value == "Alpha"
    set_cell_value(table, 0, "other", "irrelevant write")
    assert repairer.propose(issue, table, _SCHEMA) == first
    assert repairer.propose(_issue(2, "Alpha"), table, _SCHEMA) is None
    assert repairer.vote_computations == 1

    set_cell_value(table, 1, "name", "Beta")
    assert repairer.propose(issue, table, _SCHEMA) is None
    after = repairer.propose(_issue(2, "Alpha"), table, _SCHEMA)
    assert after is not None
    assert after.fix.new_value == "Beta"
    assert repairer.vote_computations == 2


def test_determinant_write_updates_membership_for_the_same_key() -> None:
    table = Table(
        ("code", "name"),
        [
            {"code": "A", "name": "Beta"},
            {"code": "A", "name": "Alpha"},
            {"code": "A", "name": "Alpha"},
        ],
    )
    repairer = FDViolationRepairer(cache_dir=None)
    issue = _issue(0, "Beta")

    assert repairer.propose(issue, table, _SCHEMA) is not None
    set_cell_value(table, 1, "code", "B")
    assert repairer.propose(issue, table, _SCHEMA) is None
    assert repairer.vote_computations == 2


def test_memo_is_scoped_to_the_table_object() -> None:
    columns = ("code", "name")
    first = Table(columns, ({"code": "A", "name": name} for name in ("Beta", "Alpha", "Alpha")))
    second = Table(columns, ({"code": "A", "name": name} for name in ("Beta", "Gamma", "Gamma")))
    repairer = FDViolationRepairer(cache_dir=None)
    issue = _issue(0, "Beta")

    for table, expected in ((first, "Alpha"), (second, "Gamma")):
        proposal = repairer.propose(issue, table, _SCHEMA)
        assert proposal is not None
        assert proposal.fix.new_value == expected
    assert repairer.vote_computations == 2


def test_pandas_bypasses_the_memo_and_matches_native_proposals() -> None:
    records = [{"code": " A ", "name": name} for name in ("Beta", "Alpha", "Alpha")]
    frame = pd.DataFrame(records)
    table = Table(tuple(records[0]), records)
    repairer = FDViolationRepairer(cache_dir=None)
    issue = _issue(0, "Beta")
    retry = RetryContext(issue=issue, rejected_values=frozenset({"Alpha"}))

    expected = repairer.propose(issue, table, _SCHEMA)
    assert expected is not None and expected.fix.new_value == "Alpha"
    assert repairer.propose(issue, table, _SCHEMA, retry_context=retry) is None

    with patch.object(repairer, "_table_vote", side_effect=AssertionError("pandas consulted memo")):
        assert repairer.propose(issue, frame, _SCHEMA) == expected
        assert repairer.propose(issue, frame, _SCHEMA, retry_context=retry) is None
        set_cell_value(frame, 1, "name", "Beta")
        assert repairer.propose(issue, frame, _SCHEMA) is None


def test_native_llm_fallback_keeps_the_pandas_prompt_bytes(tmp_path: Path) -> None:
    records = [{"code": " A ", "name": "Álpha"}, {"code": " A ", "name": "Beta"}]
    issue = _issue(1, "Beta")
    table = Table(tuple(records[0]), records)
    frame = pd.DataFrame(records)
    native_dir = tmp_path / "native"
    pandas_dir = tmp_path / "pandas"
    native = FDViolationRepairer(cache_dir=native_dir, allow_llm=True, model="test/model")
    legacy = FDViolationRepairer(cache_dir=pandas_dir, allow_llm=True, model="test/model")
    provider = AsyncMock(return_value='{"chosen_value": "Álpha"}')

    with patch("dataforge.repairers.fd_violation.complete", provider):
        native_proposal = native.propose(issue, table, _SCHEMA)
        pandas_proposal = legacy.propose(issue, frame, _SCHEMA)
        cached_proposal = native.propose(issue, table, _SCHEMA)

    assert native_proposal is not None and native_proposal.provenance == "llm_live"
    assert native_proposal == pandas_proposal
    assert cached_proposal is not None and cached_proposal.provenance == "llm_cache"
    assert native.vote_computations == 1
    assert provider.await_count == 2
    assert provider.await_args_list[0] == provider.await_args_list[1]
    native_cache = next(native_dir.glob("*.json"))
    assert native_cache.read_bytes() == (pandas_dir / native_cache.name).read_bytes()
