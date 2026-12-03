"""The orchestrator's `overlap_reference` job: a newly limited group's reference, computed by
itself (OVERLAP-EST-8).

A group that `atlas overlap detect` opened has an empty reference, so its counted values stay
served. This job computes the reference the operator used to compute by hand
(`atlas overlap reference`, reference.py), with no new math:

- It runs scripts/db/overlap-combos.sql's statement (packaged as overlap-combos.sql next to this
  module) once per full UTC day of the group's early period, once for the whole early period,
  and once for the recent range: the full UTC days ending at today 00:00, at most RECENT_DAYS,
  starting no earlier than the early period's end; with fewer than MIN_RECENT_DAYS of them it
  waits. No age flags are read (`age_nets` is empty): `age` stays 1.0. The rows are kept in
  memory as Combos, never written to disk.
- The back-test: the non-member network with the most recent addresses is the catcher; every
  other network with at least MIN_IPS recent addresses must be within MAX_ERROR (the release
  gate's rule).
- When the back-test passes and the day check (reference.day_check) finds no difference, the
  group's reference is written with reference.merge. Anything else writes nothing, keeps the
  group without a reference and raises the major alert `overlap_reference` (one per group)
  with the reason and the failing rows.

When it runs (issue text corrected by the architect): builds run back to back, so the job reads
beside a running build rather than in a gap between builds, and never takes the calculation's
lock (a build is never delayed). It starts only between 02:00 and 22:00 UTC, so its reads never
sit in front of the midnight partition work or the archive's drops at 00:40, and only while
the newest `calculate` run has been running for at least BUILD_RUNNING (so not in the minutes
around a build's start). It tries once per UTC day: a run that tried (written or not) is
recorded `ok` or `failed`, and a later fire that day is skipped. Every statement runs in its own
read-only transaction with a STATEMENT_TIMEOUT; the first timeout stops the run.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb

from ..errors import UserError
from . import estimate, reference
from .detect import ALERT_SQL

JOB = "overlap_reference"
KIND = "residential"
WINDOW = (time(2), time(22))  # UTC
BUILD_RUNNING = timedelta(minutes=5)
STATEMENT_TIMEOUT = "10min"
RECENT_DAYS, MIN_RECENT_DAYS = 4, 2
MIN_IPS, MAX_ERROR = 50_000, 0.03  # the release's back-test gate
ONE = timedelta(days=1)

_PACKAGED = Path(__file__).resolve().parent / "overlap-combos.sql"
_CHECKOUT = Path(__file__).resolve().parents[3] / "scripts" / "db" / "overlap-combos.sql"
SQL_FILE = _PACKAGED if _PACKAGED.is_file() else _CHECKOUT

# The running build's row: while it runs, every later fire of calculate adds a 'skipped' row
# ("still running"), so the newest row is not it.
BUILD_SQL = (
    "SELECT started_at FROM job_runs WHERE job='calculate' AND status='running' "
    "AND finished_at IS NULL ORDER BY started_at DESC LIMIT 1"
)
TRIED_SQL = (
    "SELECT 1 FROM job_runs WHERE job=%s AND status IN ('ok','failed') AND started_at>=%s LIMIT 1"
)


class StatementTimeout(UserError):
    """A statement ran past STATEMENT_TIMEOUT."""


def statement(text: str) -> str:
    """The file's one query, its psql variables (:'name') as psycopg parameters (%(name)s)."""
    body = re.sub(r"--[^\n]*", "", text)
    queries = [q.strip() for q in body.split(";") if q.strip()]
    queries = [q for q in queries if not q.upper().startswith("SET ")]
    if len(queries) != 1 or "%" in queries[0]:
        raise UserError(f"{SQL_FILE.name} does not hold exactly one query")
    return re.sub(r":'(\w+)'", r"%(\1)s", queries[0])


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time(), UTC)


def full_days(since: datetime, until: datetime) -> list[date]:
    """The UTC days that lie wholly in [since, until)."""
    since = since.astimezone(UTC)
    first = since.date() + (ONE if since.time() != time() else timedelta())
    return [first + n * ONE for n in range((until.astimezone(UTC).date() - first).days)]


def recent_range(group: dict, today: date) -> tuple[datetime, datetime] | None:
    """The recent range's full days, or None while fewer than MIN_RECENT_DAYS exist."""
    early_end = datetime.fromisoformat(group["early"]["until"])
    days = full_days(max(early_end, _midnight(today - RECENT_DAYS * ONE)), _midnight(today))
    return (_midnight(days[0]), _midnight(today)) if len(days) >= MIN_RECENT_DAYS else None


def pending(groups, today: date) -> list[dict]:
    """The groups to compute: residential, with an open member, an empty reference and a
    recent range."""
    return [
        g
        for g in groups
        if g["kind"] == KIND
        and not g["reference"]
        and any(m["until"] is None for m in g["members"])
        and recent_range(g, today)
    ]


def combos(conn, query: str, label: str, since: datetime, until: datetime) -> list[reference.Row]:
    """One run of the statement, its rows as reference reads them from a CSV file."""
    params = {
        "label": label,
        "since": since.isoformat(),
        "until": until.isoformat(),
        "age_nets": "{}",
        "old_before": until.isoformat(),  # read only for age networks: there are none
    }
    try:
        with conn.cursor(row_factory=tuple_row) as cursor:
            found = cursor.execute(query, params).fetchall()
    except psycopg.errors.QueryCanceled:
        raise StatementTimeout(f"the {label} statement ran past {STATEMENT_TIMEOUT}") from None
    # The columns: label, since, until, then reference.COLUMNS (nets, old_nets, ips).
    return [
        reference.parse_row(dict(zip(reference.COLUMNS, row[3:], strict=True)), label)
        for row in found
    ]


def read(conn, query: str, group: dict, recent: tuple[datetime, datetime]) -> reference.Combos:
    """The group's per-day, early and recent combinations."""
    since = datetime.fromisoformat(group["early"]["since"])
    until = datetime.fromisoformat(group["early"]["until"])
    days = {
        day.isoformat(): combos(conn, query, f"day-{day}", _midnight(day), _midnight(day + ONE))
        for day in full_days(since, until)
    }
    early = combos(conn, query, "early", since, until)
    return reference.Combos(days, early, combos(conn, query, "recent", *recent))


def _limited(groups) -> frozenset[str]:
    return frozenset(
        m["provider"] for g in groups if g["kind"] == KIND for m in g["members"] if not m["until"]
    )


def catcher(combos_: reference.Combos, limited: frozenset[str]) -> str | None:
    """The network not limited with the most addresses in the recent range."""
    totals: dict[str, int] = {}
    for row in combos_.recent:
        for network in row.nets - limited:
            totals[network] = totals.get(network, 0) + row.ips
    return max(sorted(totals), key=totals.__getitem__) if totals else None


def judge(combos_: reference.Combos, group: dict, limited: frozenset[str]) -> dict:
    """The reference and the back-test of one group: {"reference": ...} when both pass, else
    {"problem": reason, "rows": the failing rows}."""
    members = frozenset(m["provider"] for m in group["members"])
    values, _, _ = reference.reference(combos_, members)
    if not values:
        return {"problem": "no network has enough early addresses", "rows": []}
    chosen = catcher(combos_, limited | members)
    if chosen is None:
        return {"problem": "no network to test with in the recent range", "rows": []}
    rows = reference.backtest(combos_, members, chosen, MIN_IPS)
    failed = [row for row in rows if row["error"] > MAX_ERROR]
    if not rows or failed:
        reason = "the back-test failed" if failed else "the back-test has no large network"
        return {"problem": f"{reason} (catcher {chosen})", "rows": failed, "catcher": chosen}
    return {"reference": values, "catcher": chosen, "tested": len(rows)}


def write(conn, group: dict, combos_: reference.Combos, values: dict, now: datetime) -> dict:
    """Write the reference after the day check; refused when the stored group changed meanwhile."""
    problems = reference.day_check(conn, combos_, group["kind"])
    if problems:
        return {"problem": "the day check failed", "rows": problems}
    stored = {g["id"]: g for g in estimate.read(conn).groups}.get(group["id"])
    if stored != group:
        return {"problem": "the group changed during the run", "rows": []}
    computed = now.astimezone(UTC).isoformat(timespec="seconds")
    reference.merge(conn, group | {"reference": values, "computed_at": computed}, apply=True)
    return {"written": True}


def _alert(conn, group: dict, found: dict) -> None:
    message = (
        f"no reference written for group {group['id']}: {found['problem']}; its counted values "
        "stay served (atlas overlap reference computes one by hand)"
    )
    data = {"group": group["id"], "problem": found["problem"], "rows": found["rows"][:20]}
    conn.execute(ALERT_SQL, (JOB, "major", message, Jsonb(data), f"{JOB}-{group['id']}"))


def skip_reason(conn, now: datetime) -> str | None:
    """Why this fire does not run: outside the window, tried today, or no build running long."""
    if not WINDOW[0] <= now.time() < WINDOW[1]:
        return "outside 02:00-22:00 UTC"
    with conn.cursor(row_factory=tuple_row) as cursor:
        if cursor.execute(TRIED_SQL, (JOB, _midnight(now.date()))).fetchone():
            return "already tried today"
        build = cursor.execute(BUILD_SQL).fetchone()
    if build is None or now - build[0] < BUILD_RUNNING:
        return "no build running for 5 minutes"
    return None


def compute(database, query: str, group: dict, groups, now: datetime) -> dict:
    """Read, judge and write one group; {"problem": ...} (alerted) when nothing was written."""
    from ..storage import connect

    recent = recent_range(group, now.date()) or (now, now)  # pending() checked it is there
    settings = ("default_transaction_read_only=on", f"statement_timeout={STATEMENT_TIMEOUT}")
    with connect(database, *settings) as reader:
        reader.autocommit = True  # each statement its own transaction: no lock held between
        try:
            combos_ = read(reader, query, group, recent)
        except StatementTimeout as exc:
            combos_, found = None, {"problem": str(exc), "rows": [], "timeout": True}
    if combos_ is not None:
        found = judge(combos_, group, _limited(groups))
    with connect(database) as conn:
        if "reference" in found:
            found = found | write(conn, group, combos_, found["reference"], now)
        if "problem" in found:
            _alert(conn, group, found)
    return found


def run(database, now: datetime) -> dict[str, Any]:
    """One fire: compute and write each pending group's reference, or alert why not."""
    from ..storage import connect

    now = now.astimezone(UTC)
    with connect(database) as conn:
        groups = estimate.read(conn).groups
        todo = pending(groups, now.date())
        reason = skip_reason(conn, now) if todo else "no group waits for a reference"
    if reason:
        return {"skipped": reason}
    query = statement(SQL_FILE.read_text())
    results = []
    for group in todo:
        found = compute(database, query, group, groups, now)
        results.append({"group": group["id"], "written": bool(found.get("written"))})
        results[-1] |= {"problem": found["problem"]} if "problem" in found else {}
        if found.get("timeout"):
            break  # the first timeout stops the run
    return {"groups": results}


async def job(credentials_file: str, now: datetime | None = None) -> dict[str, Any]:
    """The orchestrator's `overlap_reference` job (every minute; most fires skip at once)."""
    return await asyncio.to_thread(run, credentials_file, now or datetime.now(UTC))
