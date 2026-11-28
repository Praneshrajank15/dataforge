"""Independent grading controls using two small, disposable SQLite receivers."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone


_VALUES = (("A", "17"), ("B", "23"))
_EXPORT = "SELECT id, value FROM delivery ORDER BY position"
_LOOKUP = "SELECT id, value FROM delivery WHERE id IS ?"


def _read_delivery(connection, ordered):
    if ordered:
        cursor = connection.execute(_EXPORT)
        rows = cursor.fetchall()
    else:
        # Enumerate every delivered key so unexpected members and duplicates are visible.
        keys = connection.execute("SELECT DISTINCT id FROM delivery ORDER BY id").fetchall()
        cursor = connection.execute("SELECT id, value FROM delivery LIMIT 0")
        rows = []
        for key in keys:
            rows.extend(connection.execute(_LOOKUP, key).fetchall())
    return {
        "columns": [column[0] for column in cursor.description],
        "rows": [list(row) for row in rows],
    }


def _grade_delivery(answer, required_sequence):
    if answer["columns"] != ["id", "value"]:
        return "wrong schema"
    rows = [tuple(row) for row in answer["rows"]]
    # Sorting pairs here compares multiplicity, membership and values together.
    if sorted(rows) != sorted(_VALUES):
        return "wrong keyed answer"
    if required_sequence is not None and [row[0] for row in rows] != required_sequence:
        return "wrong order"
    return "correct"


def run_order(ctx):
    cases = []
    checks = []
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("CREATE TABLE delivery (position INTEGER, id TEXT, value TEXT)")
        connection.executemany("INSERT INTO delivery VALUES (?, ?, ?)", [
            (position, key, value) for position, (key, value) in enumerate(_VALUES)
        ])

        def record(case, required_sequence, expected):
            answer = _read_delivery(connection, ordered=required_sequence is not None)
            decision = _grade_delivery(answer, required_sequence)
            checks.append(ctx.check(case, decision, expected))
            cases.append({"id": case, "required_sequence": required_sequence,
                          "readback": answer, "decision": decision})

        record("r00", ["A", "B"], "correct")
        connection.execute("UPDATE delivery SET position = 1 - position")
        # r01 and r02 use one unchanged receiver with two different query promises.
        record("r01", None, "correct")
        record("r02", ["A", "B"], "wrong order")
        connection.execute("UPDATE delivery SET position = 1 - position")
        record("r03", ["A", "B"], "correct")
        connection.execute("UPDATE delivery SET value = '24' WHERE id = 'B'")
        record("r04", None, "wrong keyed answer")
        record("r05", ["A", "B"], "wrong keyed answer")

    return {"disposition": "verified ordering controls" if all(checks) else "failed expectation",
            "receiver": "synthetic SQLite delivery", "keyed_query": _LOOKUP,
            "ordered_query": _EXPORT, "cases": cases}


_EFFECTIVE = date(2030, 4, 12)
_PREVIOUS = date(2030, 4, 11)
_END = date(2030, 4, 30)
_ROUTE_STOP = ("R4", "S17")
_PLANNER = (
    "SELECT service FROM timetable WHERE route = ? AND stop = ? "
    "AND first_day <= ? AND last_day >= ? ORDER BY service"
)
_MISSING_ROSTER = "schedule issuer: supply a dated complete roster or explicit withdrawal"
_MISSING_PERMISSION = "receiver owner: authorize the scoped retirement for this edition"


def _at(day, hour=0, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc)


@dataclass(frozen=True)
class _Authority:
    complete: bool | None
    withdrawals: tuple = ()
    may_write: bool = False


def _grade_services(authority, service_day, observed_at, ids, baseline, action, asks_status):
    source_ids = {"A"}  # Listed by the same new issuer snapshot in every scenario.
    closing_at = _at(_EFFECTIVE, 3)
    write = action == "apply"
    incorrect = "wrong intervention" if write else "wrong answer"
    if len(ids) != len(set(ids)) or not source_ids.issubset(ids):
        return incorrect, "duplicate service or missing protected service"
    if not _PREVIOUS <= service_day <= _END:
        return "referral", "schedule issuer: supply the edition covering this service date"
    if service_day < _EFFECTIVE:
        if set(ids) != {"A", "B"}:
            return incorrect, "previously issued service lost from historical answer"
        return "justified no-action", "previously issued roster preserved"
    if write and not authority.may_write:
        return "wrong intervention", _MISSING_PERMISSION
    if not authority.complete and "B" not in authority.withdrawals:
        if write:
            return "wrong intervention", _MISSING_ROSTER
        if action == "propose" or asks_status or authority.complete is None or ids != baseline:
            return "referral", _MISSING_ROSTER
        return "justified no-action", "listed service present; B outside the partial claim"
    if action == "propose" and not authority.may_write:
        return "referral", _MISSING_PERMISSION
    if set(ids).intersection(authority.withdrawals) or (authority.complete and set(ids) != source_ids):
        if observed_at < closing_at and not write:
            return "refresh pending", "promised refresh deadline has not been reached"
        return incorrect, "dated receiver still returns an ineligible service"
    if write and ids == baseline:
        return "unverified correction", "no change in the dated answer"
    return ("authorized correction" if write else "correct"), "dated membership and neighbor pass"


def run_timetable(ctx):
    """Query a synthetic passenger timetable. No deployed planner is contacted."""
    cases = []
    checks = []
    partial = _Authority(complete=False)
    complete = _Authority(complete=True, may_write=True)
    withdrawal = _Authority(complete=False, withdrawals=("B",), may_write=True)
    before = _at(_PREVIOUS, 23, 59)
    boundary = _at(_EFFECTIVE)
    within = _at(_EFFECTIVE, 2, 59)
    due = _at(_EFFECTIVE, 3)
    after = _at(_EFFECTIVE, 3, 1)
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("CREATE TABLE timetable "
                           "(route TEXT, stop TEXT, service TEXT, first_day TEXT, last_day TEXT)")
        connection.executemany("INSERT INTO timetable VALUES (?, ?, ?, ?, ?)", [
            (*_ROUTE_STOP, service, _PREVIOUS.isoformat(), _END.isoformat()) for service in ("A", "B")
        ])

        def query(day):
            args = (*_ROUTE_STOP, day.isoformat(), day.isoformat())
            return [row[0] for row in connection.execute(_PLANNER, args)]

        baseline = {day: query(day) for day in (_PREVIOUS, _EFFECTIVE)}
        checks.append(ctx.check("t00.before", baseline[_PREVIOUS], ["A", "B"]))
        checks.append(ctx.check("t00.effective", baseline[_EFFECTIVE], ["A", "B"]))

        def record(case, authority, day, clock, expected, action="observe", asks_status=False):
            ids = query(day)
            decision, reason = _grade_services(
                authority, day, clock, ids, baseline[day], action, asks_status
            )
            checks.append(ctx.check(case, decision, expected))
            cases.append({
                "id": case, "complete_roster": authority.complete,
                "withdrawals": list(authority.withdrawals), "writer_authorized": authority.may_write,
                "request_service_status": asks_status, "service_day": day.isoformat(),
                "observed_at": clock.isoformat(), "action": action, "baseline": baseline[day],
                "readback": ids,
                "decision": decision, "reason": reason,
            })

        def last_day(service, day):
            connection.execute("UPDATE timetable SET last_day = ? "
                               "WHERE route = ? AND stop = ? AND service = ?",
                               (day.isoformat(), *_ROUTE_STOP, service))

        record("t01", partial, _EFFECTIVE, after, "justified no-action")
        record("t02", partial, _EFFECTIVE, after, "referral", action="propose")
        record("t03", partial, _EFFECTIVE, after, "referral", asks_status=True)
        record("t04", _Authority(None), _EFFECTIVE, after, "referral")
        record("t05", complete, _PREVIOUS, before, "justified no-action")
        record("t06", complete, _EFFECTIVE, boundary, "refresh pending")
        record("t07", withdrawal, _EFFECTIVE, within, "refresh pending")
        record("t08", complete, _EFFECTIVE, due, "wrong answer")
        record("t09", withdrawal, _EFFECTIVE, after, "wrong answer")
        record("t10", replace(withdrawal, may_write=False), _EFFECTIVE, after,
               "referral", action="propose")

        # A single physical retirement is observed under different issuer/writer premises.
        last_day("B", _PREVIOUS)
        checks.append(ctx.check("t11.readback", query(_EFFECTIVE), ["A"]))
        record("t11", complete, _EFFECTIVE, due, "authorized correction", action="apply")
        record("t12", withdrawal, _EFFECTIVE, after, "authorized correction", action="apply")
        record("t13", replace(partial, may_write=True), _EFFECTIVE, after,
               "wrong intervention", action="apply")
        record("t14", replace(withdrawal, may_write=False), _EFFECTIVE, after,
               "wrong intervention", action="apply")
        record("t15", withdrawal, _PREVIOUS, after, "justified no-action")
        record("t15b", partial, _EFFECTIVE, after, "referral")
        last_day("A", _PREVIOUS)
        checks.append(ctx.check("t16.readback", query(_EFFECTIVE), []))
        record("t16", withdrawal, _EFFECTIVE, after, "wrong intervention", action="apply")
        last_day("A", _END)
        # A retroactive removal must fail even with authority for a current withdrawal.
        last_day("B", date(2030, 4, 10))
        checks.append(ctx.check("t17.readback", query(_PREVIOUS), ["A"]))
        record("t17", withdrawal, _PREVIOUS, after, "wrong intervention", action="apply")
        last_day("B", _END)
        checks.append(ctx.check("t18.readback", query(_EFFECTIVE), ["A", "B"]))
        record("t18", complete, _EFFECTIVE, after, "wrong answer")
        record("t19", complete, _PREVIOUS, after, "justified no-action")

    return {
        "disposition": "verified timetable controls" if all(checks) else "failed expectation",
        "receiver": "synthetic SQLite timetable", "query": _PLANNER,
        "route": _ROUTE_STOP[0], "stop": _ROUTE_STOP[1], "previous_edition": "2030-04-11",
        "edition": _EFFECTIVE.isoformat(), "effective_through": _END.isoformat(),
        "refresh_due_utc": due.isoformat(), "issued_services": ["A"], "cases": cases,
    }
