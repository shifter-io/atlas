"""The early-days reference and the release gate's back-test (OVERLAP-EST-2, operator).

`atlas overlap reference` works out, for each normal network X of a group of networks that limit
our account, the part of X's addresses no normal network saw (U) that a member caught too (V)
during the group's early days, before the limit: `p24` = sum V / sum U over the per-day files,
`plong` = V / U over the whole early period, and `age` fixed at 1.0 (the owner's decision of
2 Dec: no age correction). The measured age ratio, from a recent range comparing X's addresses
first shown before the limit (old) with the newer ones, measures how long addresses last rather
than the overlap, so each row prints it under "diagnostics" only and it is never stored.
For each member L sharing at least MIN_PAIR addresses with X in the early file, X's entry gets
`pairs[L]`: the share of X's addresses L also showed (ours) and of L's that X showed (theirs),
the mean over the per-day files (`ours24`, `theirs24`) and over the early period (`ourslong`,
`theirslong`), which estimate.serve_pairs serves on the pair rows. It prints one row per
network and the group; with `--apply` it adds or replaces the group in `overlap_limits`
(estimate.write_limits), after a day check against the calculator's own day counts. For a group
`atlas overlap detect` opened, the orchestrator's `overlap_reference` job (auto.py) does the same
with these functions, and runs the back-test first.

`atlas overlap backtest` pretends a normal network (the catcher) limits our account too and
checks that its early part, with the age factor, still predicts the recent part.

The release gate then runs `atlas overlap preview` (preview.py), whose checks follow the gate's
rules: a served pair share may sit half an IP below its counted one, a carried 7d or 30d row is
compared only with `--strict`, and the published share is checked against the served one only
with the stored settings (a run with `--limits` or `--mode` is a what-if).

Both read the CSV files of scripts/db/overlap-combos.sql from one folder: combos-day-<day>.csv
(one per full early day), combos-early.csv and combos-recent.csv. Each row is a combination of
networks and how many addresses showed exactly that combination; no address is in them.
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from psycopg.rows import tuple_row

from ..errors import UserError
from . import estimate

COLUMNS = ("nets", "old_nets", "ips")
MIN_U = 10_000  # a network with fewer early U addresses gets no reference row
MIN_V_OLD = 1_000  # fewer caught old addresses give no age correction
MIN_PAIR = 1_000  # fewer early addresses shared with a member give no pair shares
DAY_TOLERANCE = 0.01  # the day check's largest relative difference
DAY_ROWS = """SELECT provider,unique_ips FROM calculated_unique_ips
 WHERE period='day' AND kind=%s AND starts=%s"""


@dataclass(frozen=True)
class Row:
    """One combination: the networks that showed the addresses, those flagged old, and how many."""

    nets: frozenset[str]
    old: frozenset[str]
    ips: int


@dataclass(frozen=True)
class Combos:
    days: dict[str, list[Row]]  # by UTC day (YYYY-MM-DD)
    early: list[Row]
    recent: list[Row]


def _array(text: str, where: str) -> frozenset[str]:
    """A psql text array (`{a,b}`; `{}` for none) as a set."""
    if not (text.startswith("{") and text.endswith("}")):
        raise UserError(f"{where} is not a {{...}} array")
    inner = text[1:-1]
    return frozenset(part.strip('"') for part in inner.split(",")) if inner else frozenset()


def parse_row(record: dict, where: str) -> Row:
    try:
        ips = int(record["ips"])
    except (TypeError, ValueError):
        raise UserError(f"{where}: ips is not a whole number") from None
    nets = _array(record["nets"] or "", f"{where}: nets")
    return Row(nets, _array(record["old_nets"] or "", f"{where}: old_nets"), ips)


def read_combos(path: Path) -> list[Row]:
    """The rows of one CSV file of overlap-combos.sql (psql --csv, with its header row)."""
    try:
        with path.open(newline="") as handle:
            reader = csv.DictReader(handle)
            missing = set(COLUMNS) - set(reader.fieldnames or ())
            if missing:
                raise UserError(f"{path.name} has no column {', '.join(sorted(missing))}")
            return [parse_row(record, f"{path.name} line {reader.line_num}") for record in reader]
    except OSError as exc:
        raise UserError(f"cannot read {path.name}: {type(exc).__name__}") from None


def load(directory: Path, days: bool = True) -> Combos:
    """The folder's files; the per-day ones only when `days`."""
    found = sorted(directory.glob("combos-day-*.csv")) if days else []
    if days and not found:
        raise UserError(f"no combos-day-*.csv file in {directory.name}")
    by_day = {path.stem.removeprefix("combos-day-"): read_combos(path) for path in found}
    early = read_combos(directory / "combos-early.csv")
    return Combos(by_day, early, read_combos(directory / "combos-recent.csv"))


def _networks(rows: Iterable[Row]) -> set[str]:
    return {network for row in rows for network in row.nets}


def _ratio(part: int, whole: int) -> float:
    return part / whole if whole else 0.0


def counts(
    rows: Iterable[Row], network: str, excluded: frozenset, catchers: frozenset
) -> tuple[int, int, int]:
    """(n, U, V) of one network: its addresses, those whose other networks are all in
    `excluded` (U), and the part of U that a network of `catchers` (within excluded) showed too
    (V), through estimate.tally and estimate.outside."""
    counter = estimate.tally((row.nets, row.ips) for row in rows if network in row.nets)
    if network not in counter:
        return 0, 0, 0
    ips, _, u, _ = estimate.outside(counter[network], excluded)
    return ips, u, u - estimate.outside(counter[network], excluded - catchers)[2]


def age(rows: list[Row], network: str, excluded: frozenset, catchers: frozenset) -> dict:
    """The age factor of one network on a recent file, with its old and new U and V.

    `(U_old + U_new * min(1, r_new / r_old)) / (U_old + U_new)` with r = V / U per part, when
    V_old is at least MIN_V_OLD and U_new is not 0; 1.0 otherwise (also for a network without
    age flags).
    """
    _, u_old, v_old = counts([r for r in rows if network in r.old], network, excluded, catchers)
    _, u_new, v_new = counts([r for r in rows if network not in r.old], network, excluded, catchers)
    value = 1.0
    if v_old >= MIN_V_OLD and u_new:
        kept = min(1.0, _ratio(v_new, u_new) / _ratio(v_old, u_old))
        value = (u_old + u_new * kept) / (u_old + u_new)
    return {"age": value, "u_old": u_old, "v_old": v_old, "u_new": u_new, "v_new": v_new}


def pair_shares(rows: Iterable[Row], network: str, member: str) -> tuple[int, float, float]:
    """(shared, ours, theirs) of one network and member: the addresses both showed, as a share
    of the network's addresses and of the member's."""
    shared = mine = theirs = 0
    for row in rows:
        if network in row.nets:
            mine += row.ips
            shared += row.ips if member in row.nets else 0
        theirs += row.ips if member in row.nets else 0
    return shared, _ratio(shared, mine), _ratio(shared, theirs)


def _share(value: float) -> float:
    """Six significant digits: a share above 0 never rounds to 0 (estimate's pair check)."""
    return float(f"{value:.6g}")


def pairs(combos: Combos, network: str, members: frozenset) -> dict:
    """{member: the four pair shares} of each member sharing at least MIN_PAIR early addresses
    with network; the 24-hour shares are the mean over the per-day files."""
    found = {}
    for member in sorted(members):
        shared, ours, theirs = pair_shares(combos.early, network, member)
        if shared < MIN_PAIR:
            continue
        day = [pair_shares(rows, network, member)[1:] for rows in combos.days.values()]
        ours24, theirs24 = (sum(s[n] for s in day) / len(day) if day else 0.0 for n in (0, 1))
        values = {"ours24": ours24, "theirs24": theirs24, "ourslong": ours, "theirslong": theirs}
        found[member] = {key: _share(value) for key, value in values.items()}
    return found


def reference(combos: Combos, members: frozenset) -> tuple[dict, list[dict], list[str]]:
    """The group's reference by network, one row per network, and the networks too small for one.

    The members get no reference: a limited network keeps its counted share.
    """
    result, rows, small = {}, [], []
    for network in sorted(_networks(combos.early) - members):
        _, u_long, v_long = counts(combos.early, network, members, members)
        if u_long < MIN_U:
            small.append(network)
            continue
        day = [counts(day_rows, network, members, members) for day_rows in combos.days.values()]
        u24, v24 = sum(c[1] for c in day), sum(c[2] for c in day)
        entry = {"p24": _ratio(v24, u24), "plong": _ratio(v_long, u_long), "age": 1.0}
        result[network] = {key: round(value, 6) for key, value in entry.items()}
        if found := pairs(combos, network, members):
            result[network][estimate.PAIRS] = found
        aged = age(combos.recent, network, members, members)
        detail = {"u24": u24, "v24": v24, "u_long": u_long, "v_long": v_long}
        diagnostics = {**aged, "age": round(aged["age"], 6)}
        rows.append({"network": network, **result[network], **detail, "diagnostics": diagnostics})
    return result, rows, small


def day_check(conn, combos: Combos, kind: str) -> list[dict]:
    """Each network's total in each per-day file that differs from its calculated_unique_ips
    day row by more than DAY_TOLERANCE (a network missing on one side counts 0 there)."""
    problems = []
    for day, rows in sorted(combos.days.items()):
        starts, totals = _day(day), Counter()
        for row in rows:
            totals.update(dict.fromkeys(row.nets, row.ips))
        with conn.cursor(row_factory=tuple_row) as cursor:
            stored = dict(cursor.execute(DAY_ROWS, (kind, starts)).fetchall())
        for network in sorted(set(stored) | set(totals)):
            mine, theirs = totals.get(network, 0), stored.get(network, 0)
            if abs(mine - theirs) > DAY_TOLERANCE * theirs:
                problems.append({"day": day, "network": network, "file": mine, "stored": theirs})
    return problems


def _day(day: str) -> datetime:
    try:
        return datetime.fromisoformat(day).replace(tzinfo=UTC)
    except ValueError:
        raise UserError(f"combos-day-{day}.csv does not name a day (YYYY-MM-DD)") from None


def merge(conn, group: dict, apply: bool) -> dict:
    """Add or replace the group (by id) in the stored overlap_limits; stored settings that fail
    their check are refused, so no other group is lost."""
    settings = estimate.read(conn)
    if settings.problem and settings.problem.startswith(f"{estimate.LIMITS}:"):
        raise UserError(f"stored {settings.problem}; fix it with `atlas overlap set` first")
    groups = [g for g in settings.groups if g["id"] != group["id"]]
    position = next((i for i, g in enumerate(settings.groups) if g["id"] == group["id"]), None)
    groups.insert(len(groups) if position is None else position, group)
    return estimate.write_limits(conn, groups, apply=apply)


def _with_database(args, combos: Combos, group: dict) -> dict:
    from ..storage import connect

    with connect(args.database_file) as conn:
        problems = None if args.skip_day_check else day_check(conn, combos, args.kind)
        if args.apply and problems:
            first = ", ".join(f"{p['network']} on {p['day']}" for p in problems[:3])
            raise UserError(f"the day check failed ({first}); nothing written")
        merge(conn, group, args.apply)
    return {"day_check": problems, "applied": args.apply}


def run_reference(args) -> int:
    if args.apply and args.database_file is None:
        raise UserError("--apply needs --database-file")
    combos = load(args.combos)
    values, rows, small = reference(combos, args.members)
    members = sorted(args.members)
    group = {
        "id": args.group_id,
        "kind": args.kind,
        "members": [{"provider": m, "since": args.since, "until": None} for m in members],
        "early": {"since": args.early_since, "until": args.early_until},
        "reference": values,
        "computed_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    report = {"networks": rows, "no_estimate": small, "group": group}
    if args.database_file is None:
        estimate.check({"version": estimate.VERSION, "groups": [group]})
        report |= {"day_check": None, "applied": False}
    else:
        report |= _with_database(args, combos, group)
    print(json.dumps(report, indent=2))
    return 0


def backtest(combos: Combos, members: frozenset, catcher: str, min_ips: int) -> list[dict]:
    """One row per network other than the members and the catcher with at least `min_ips`
    addresses in the recent file: the early part, the age factor, the recent part and the error,
    with the catcher as the only limited network that catches (excluded: members and catcher)."""
    excluded, catchers = members | {catcher}, frozenset({catcher})
    rows = []
    for network in sorted(_networks(combos.recent) - excluded):
        n_recent, u_recent, v_recent = counts(combos.recent, network, excluded, catchers)
        if n_recent < min_ips:
            continue
        _, u_early, v_early = counts(combos.early, network, excluded, catchers)
        p_early, p_recent = _ratio(v_early, u_early), _ratio(v_recent, u_recent)
        factor = age(combos.recent, network, excluded, catchers)["age"]
        error = abs(p_early * factor - p_recent) * u_recent / n_recent
        values = {"p_early": p_early, "age": factor, "p_recent": p_recent, "error": error}
        rounded = {key: round(value, 6) for key, value in values.items()}
        rows.append({"network": network, "ips": n_recent, "u_recent": u_recent, **rounded})
    return rows


def run_backtest(args) -> int:
    if args.catcher in args.members:
        raise UserError(f"the catcher {args.catcher} is one of --members")
    rows = backtest(load(args.combos, days=False), args.members, args.catcher, args.min_ips)
    failed = [row["network"] for row in rows if row["error"] > args.max_error]
    print(json.dumps({"catcher": args.catcher, "networks": rows, "failed": failed}, indent=2))
    return 1 if failed else 0


def _names(value: str) -> frozenset[str]:
    names = frozenset(part.strip() for part in value.split(",") if part.strip())
    if not names:
        raise argparse.ArgumentTypeError("needs at least one network id")
    return names


def _utc(value: str) -> str:
    """An ISO day or time as an ISO time with its offset; one without an offset is UTC."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an ISO day or time: {value!r}") from None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).isoformat()


def _common(parser) -> None:
    parser.add_argument("--combos", type=Path, required=True, help="Folder of combos-*.csv")
    parser.add_argument("--members", type=_names, required=True, help="Limited networks: a,b")


def _reference_arguments(parser) -> None:
    _common(parser)
    parser.add_argument("--group-id", required=True)
    parser.add_argument("--kind", required=True, choices=("residential",))
    parser.add_argument("--since", type=_utc, required=True, help="When the limit began (UTC)")
    parser.add_argument("--early-since", type=_utc, required=True)
    parser.add_argument("--early-until", type=_utc, required=True)
    parser.add_argument("--database-file", type=Path)
    parser.add_argument("--apply", action="store_true", help="Write the group (default: print)")
    parser.add_argument("--skip-day-check", action="store_true", help="For tests only")


def _backtest_arguments(parser) -> None:
    _common(parser)
    parser.add_argument("--catcher", required=True, help="The network treated as limited")
    parser.add_argument("--min-ips", type=int, default=50_000)
    parser.add_argument("--max-error", type=float, default=0.03)


COMMANDS = {
    "reference": (_reference_arguments, run_reference),
    "backtest": (_backtest_arguments, run_backtest),
}
