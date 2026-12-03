"""The daily job that marks a network that limits our account, and ends the mark (OVERLAP-EST-4).

Each residential network's UTC day is judged by two numbers: its distinct addresses (the day's
complete `calculated_unique_ips` row) and its new addresses (`pool.new_ips` of its 24h window in
the newest published build of that day at or after 20:00). A day missing either, or with
GAP_HOURS or more not-measured hours of the provider's products, is not measured: it neither
counts nor breaks a run of days.

- Normal level: the mean of the BEST highest measured days among the LOOKBACK days before a day,
  each number on its own, leaving out the network's own limit periods; fewer than MIN_DAYS such
  days give no decision.
- Open: RUN measured days in a row ending at the judged day, each with distinct below DAY_LOW
  and new below NEW_LOW of the normal level before the first of them. The network joins the group
  `limit-<first day>` of its kind (made with an empty reference and the early period
  [since - 6 days, since - 1 day)), and a major `overlap_limited` alert names the group.
- Close: RUN measured days in a row of distinct at least RECOVER of the member's normal level
  before its since. That level reads the distinct rows alone (kept for good), since the builds
  that hold the new addresses are kept for 30 days only. `until` is the first of those days,
  with an info alert.

The groups are written through estimate.write_limits in one transaction with the alerts. The
thresholds are module constants, not methodology settings: this module is not one of the
calculator's sources and changes no calculation id.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb

from ..errors import UserError
from . import estimate

KIND = "residential"
DAY_LOW, NEW_LOW, RECOVER = 0.30, 0.20, 0.60
RUN, BEST, LOOKBACK, MIN_DAYS = 3, 7, 30, 3
GAP_HOURS = 6
EVENING = time(20)
ONE = timedelta(days=1)
ALERT = "overlap_limited"

DISTINCT_SQL = (
    "SELECT provider,(starts AT TIME ZONE 'UTC')::date,unique_ips FROM calculated_unique_ips "
    "WHERE kind=%s AND period='day' AND complete AND starts>=%s AND starts<%s"
)
NEW_SQL = """WITH newest AS (
 SELECT DISTINCT ON ((as_of AT TIME ZONE 'UTC')::date) build_id,
 (as_of AT TIME ZONE 'UTC')::date AS day
 FROM calculation_builds WHERE published AND as_of>=%(since)s AND as_of<%(until)s
 AND (as_of AT TIME ZONE 'UTC')::time>=%(evening)s
 ORDER BY (as_of AT TIME ZONE 'UTC')::date,as_of DESC)
SELECT n->>'provider',newest.day,(n->'windows'->'24h'->'pool'->>'new_ips')::bigint
FROM newest JOIN calculated_snapshots s USING(build_id)
CROSS JOIN jsonb_array_elements(s.payload->'networks') n WHERE n->>'kind'=%(kind)s"""
GAPS_SQL = (
    "SELECT p.provider,(h.hour AT TIME ZONE 'UTC')::date FROM not_measured_hours h "
    "JOIN products p USING(product_id) WHERE h.hour>=%s AND h.hour<%s "
    "GROUP BY 1,2 HAVING count(DISTINCT h.hour)>=%s"
)
ALERT_SQL = (
    "INSERT INTO alerts(kind,severity,message,data,dedupe_key) VALUES (%s,%s,%s,%s,%s) "
    "ON CONFLICT(dedupe_key) DO UPDATE SET occurrences=alerts.occurrences+1,last_at=now(),"
    "message=excluded.message,severity=excluded.severity,data=excluded.data,acknowledged_at=NULL"
)


def _utc(day: date) -> datetime:
    return datetime.combine(day, time(), UTC)


def _day(value: str) -> date:
    return datetime.fromisoformat(value).astimezone(UTC).date()


def read_history(conn, first: date, last: date) -> dict[str, dict[date, tuple[int, int | None]]]:
    """{provider: {day: (distinct, new or None)}} of the residential days in [first, last]; a
    day without its distinct row or with GAP_HOURS not-measured hours is left out."""
    since, until = _utc(first), _utc(last + ONE)
    new_params = {"since": since, "until": until, "evening": EVENING, "kind": KIND}
    with conn.cursor(row_factory=tuple_row) as cursor:
        distinct = cursor.execute(DISTINCT_SQL, (KIND, since, until)).fetchall()
        new = {(p, d): n for p, d, n in cursor.execute(NEW_SQL, new_params).fetchall()}
        gaps = set(cursor.execute(GAPS_SQL, (since, until, GAP_HOURS)).fetchall())
    found: dict[str, dict[date, tuple[int, int | None]]] = {}
    for provider, day, ips in distinct:
        if (provider, day) not in gaps:
            found.setdefault(provider, {})[day] = (ips, new.get((provider, day)))
    return found


def periods(groups, provider: str) -> list[tuple[date, date | None]]:
    """The provider's residential limit periods as days: [since, until), until None when open."""
    return [
        (_day(m["since"]), m["until"] and _day(m["until"]))
        for g in groups
        if g["kind"] == KIND
        for m in g["members"]
        if m["provider"] == provider
    ]


def _inside(day: date, own) -> bool:
    return any(since <= day and (until is None or day < until) for since, until in own)


def _mean_best(values: list[int]) -> float:
    best = sorted(values, reverse=True)[:BEST]
    return sum(best) / len(best)


def level(days, own, before: date, new: bool = True) -> tuple[float, float] | None:
    """(normal distinct, normal new) before `before`, or None with fewer than MIN_DAYS days or a
    zero level. new=False: the days with a distinct row count too and normal new is 0."""
    usable = [
        v
        for d, v in days.items()
        if before - LOOKBACK * ONE <= d < before
        and not _inside(d, own)
        and (v[1] is not None or not new)
    ]
    if len(usable) < MIN_DAYS:
        return None
    normal = (_mean_best([v[0] for v in usable]), _mean_best([v[1] for v in usable]) if new else 0)
    return normal if normal[0] > 0 and (normal[1] > 0 or not new) else None


def _measured(days, day: date) -> bool:
    return day in days and days[day][1] is not None


def run(days, day: date) -> list[date]:
    """The RUN last measured days ending at `day` within LOOKBACK; [] when `day` is not measured
    or there are fewer."""
    start = day - LOOKBACK * ONE
    found = sorted(d for d in days if start < d <= day and _measured(days, d))[-RUN:]
    return found if len(found) == RUN and found[-1] == day else []


def _ratios(value: tuple[int, int | None], normal: tuple[float, float]) -> dict:
    ratios = {"distinct": round(value[0] / normal[0], 3)}
    if normal[1] and value[1] is not None:
        ratios["new"] = round(value[1] / normal[1], 3)
    return ratios


def _low(value, normal) -> bool:
    return value[0] < DAY_LOW * normal[0] and value[1] < NEW_LOW * normal[1]


def _judge_normal(days, own, day: date) -> dict:
    if not _measured(days, day):
        return {"skipped": "not measured"}
    found = run(days, day)
    normal = level(days, own, found[0] if found else day)
    if normal is None:
        return {"skipped": "no normal level"}
    entry = _ratios(days[day], normal) | {"decision": None}
    if found and all(_low(days[d], normal) for d in found):
        entry |= {"decision": "open", "since": found[0].isoformat()}
    return entry


def _judge_limited(days, own, day: date, since: date) -> dict:
    if not _measured(days, day):
        return {"skipped": "not measured"}
    found = [d for d in run(days, day) if d >= since]
    normal = level(days, own, since, new=False)
    if normal is None:
        return {"skipped": "no normal level"}
    entry = _ratios(days[day], normal) | {"limited_since": since.isoformat(), "decision": None}
    if len(found) == RUN and all(days[d][0] >= RECOVER * normal[0] for d in found):
        entry |= {"decision": "close", "until": found[0].isoformat()}
    return entry


def _open_members(groups) -> dict[str, tuple[dict, dict]]:
    """{provider: (group, member)} of the open residential members."""
    return {
        m["provider"]: (g, m)
        for g in groups
        if g["kind"] == KIND
        for m in g["members"]
        if m["until"] is None
    }


def judge(history, groups, day: date) -> dict[str, dict]:
    """Each network's ratios on `day` and its decision ("open", "close" or None), or why none."""
    limited = _open_members(groups)
    report = {}
    for provider, days in sorted(history.items()):
        own = periods(groups, provider)
        if provider in limited:
            since = _day(limited[provider][1]["since"])
            report[provider] = _judge_limited(days, own, day, since)
        else:
            report[provider] = _judge_normal(days, own, day)
    return report


def _group(groups: list[dict], since: date) -> dict:
    """The group of `since` (made, with an empty reference, when there is none)."""
    group_id = f"limit-{since.isoformat()}"
    ids = {g["id"]: g for g in groups}
    if group_id in ids and ids[group_id]["kind"] != KIND:
        group_id = f"limit-{KIND}-{since.isoformat()}"
    if group_id in ids:
        return ids[group_id]
    early = {"since": _utc(since - 6 * ONE).isoformat(), "until": _utc(since - ONE).isoformat()}
    group = {"id": group_id, "kind": KIND, "members": [], "early": early, "reference": {}}
    groups.append(group | {"note": "opened by atlas overlap detect"})
    return groups[-1]


def _opened_alert(group: dict, providers: list[str]) -> tuple:
    since = min(m["since"] for m in group["members"] if m["provider"] in providers)[:10]
    message = (
        f"{', '.join(providers)} limit our account since {since} (group {group['id']}). No "
        "estimate is served until the group has a reference: the overlap_reference job computes "
        "it after 02:00 UTC, or alerts why not (by hand: scripts/db/overlap-combos.sql, then "
        f"atlas overlap reference --group-id {group['id']} ... --apply)"
    )
    data = {"group": group["id"], "providers": providers, "since": since}
    return (ALERT, "major", message, Jsonb(data), f"overlap-limit-{group['id']}")


def change(groups, report) -> tuple[list[dict], list[tuple], list[dict], list[dict]]:
    """The groups after the report's decisions, their alerts, and what opened and closed."""
    groups = copy.deepcopy(list(groups))
    limited = _open_members(groups)
    joined: dict[str, tuple[dict, list[str]]] = {}
    alerts, opened, closed = [], [], []
    for provider, entry in report.items():
        if entry.get("decision") == "open":
            group = _group(groups, date.fromisoformat(entry["since"]))
            since = _utc(date.fromisoformat(entry["since"])).isoformat()
            group["members"].append({"provider": provider, "since": since, "until": None})
            joined.setdefault(group["id"], (group, []))[1].append(provider)
            opened.append({"provider": provider, "group": group["id"], "since": entry["since"]})
        elif entry.get("decision") == "close":
            group, member = limited[provider]
            member["until"] = _utc(date.fromisoformat(entry["until"])).isoformat()
            message = f"{provider} no longer limits our account from {entry['until']}"
            data = {"group": group["id"], "provider": provider, "until": entry["until"]}
            key = f"overlap-limit-{group['id']}-{provider}-until-{entry['until']}"
            alerts.append((ALERT, "info", f"{message} (group {group['id']})", Jsonb(data), key))
            closed.append({"provider": provider, "group": group["id"], "until": entry["until"]})
    alerts += [_opened_alert(group, providers) for group, providers in joined.values()]
    return groups, alerts, opened, closed


def _has_open(group: dict) -> bool:
    return any(m["until"] is None for m in group["members"])


def _first(groups, day: date) -> date:
    """The first day read: the lookback of a run's first day, and of each open member's since."""
    starts = [_day(m["since"]) for _, m in _open_members(groups).values()]
    return min([day - 2 * LOOKBACK * ONE, *(s - LOOKBACK * ONE for s in starts)])


def detect(conn, day: date, apply: bool = False) -> dict[str, Any]:
    """Judge `day`; with apply, write the changed groups and their alerts in one transaction."""
    settings = estimate.read(conn)
    if settings.problem and settings.problem.startswith(f"{estimate.LIMITS}:"):
        # A stored value that fails its check is the operator's to fix: never overwrite it.
        nothing = {"opened": [], "closed": [], "open_groups": [], "applied": False}
        return {"day": day.isoformat(), "skipped": {"*": settings.problem}} | nothing
    report = judge(read_history(conn, _first(settings.groups, day), day), settings.groups, day)
    groups, alerts, opened, closed = change(settings.groups, report)
    estimate.write_limits(conn, groups)  # checks the new groups before anything is written
    if apply and alerts:
        with conn.transaction():
            estimate.write_limits(conn, groups, apply=True)
            for alert in alerts:
                conn.execute(ALERT_SQL, alert)
    return {
        "day": day.isoformat(),
        "networks": report,
        "opened": opened,
        "closed": closed,
        "open_groups": sorted(g["id"] for g in groups if _has_open(g)),
        "skipped": {p: e["skipped"] for p, e in report.items() if "skipped" in e},
        "applied": apply and bool(alerts),
    }


def replay(conn, first: date, last: date) -> list[dict]:
    """Each day of [first, last]: the networks the rule alone (from no groups) opens and closes.
    It only reads."""
    return simulate(read_history(conn, first - 2 * LOOKBACK * ONE, last), first, last)


def simulate(history, first: date, last: date) -> list[dict]:
    """replay() on a history read already."""
    groups: list[dict] = []
    days, day = [], first
    while day <= last:
        groups, _, opened, closed = change(groups, judge(history, groups, day))
        days.append({"day": day.isoformat(), "open": opened, "close": closed})
        day += ONE
    return days


async def job(credentials_file: str, now: datetime | None = None) -> dict[str, Any]:
    """The orchestrator's `overlap_limits` job: judge yesterday (UTC) and apply it."""
    from ..storage import connect

    day = ((now or datetime.now(UTC)).astimezone(UTC) - ONE).date()

    def work() -> dict[str, Any]:
        with connect(credentials_file) as conn:
            return detect(conn, day, apply=True)

    found = await asyncio.to_thread(work)
    return {key: found[key] for key in ("opened", "closed", "open_groups", "skipped")}


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--database-file", type=Path, required=True)
    parser.add_argument("--day", type=date.fromisoformat, help="UTC day (default: yesterday)")
    parser.add_argument("--apply", action="store_true", help="Write it (default: only print)")
    parser.add_argument(
        "--replay",
        nargs=2,
        type=date.fromisoformat,
        metavar=("FROM", "TO"),
        help="Print each day's openings and closings from no groups; reads only",
    )


def run_command(args) -> int:
    from ..storage import connect

    if args.replay and (args.apply or args.day):
        raise UserError("--replay only reads: it takes no --day or --apply")
    if args.replay and args.replay[0] > args.replay[1]:
        raise UserError("--replay FROM is after TO")
    yesterday = datetime.now(UTC).date() - ONE
    with connect(args.database_file) as conn:
        if args.replay:
            report: Any = replay(conn, *args.replay)
        else:
            report = detect(conn, args.day or yesterday, apply=args.apply)
    print(json.dumps(report, indent=2))
    return 0


COMMANDS = {"detect": (add_arguments, run_command)}
