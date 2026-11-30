"""OUTAGE-STALE-1 backfill (#1443): close the open outages of countries no longer tested.

The pulse evaluator applies the rule at each tick once it runs this code
(orchestrator/pulse_stale.close_untested()): an open per-country outage whose network has had
no test of its kind in its country for pulse.untested_close_hours (default 48) closes at its
last test there as 'not_measured'. This script applies the same rule to the outages open now,
for the operator to run with the owner's GO. Without --apply it only reads (a read-only
session): it prints each outage (network, country, since, last test, minutes counted) and
writes the CSV. --apply writes the CSV first, then closes them in one transaction. --undo
reopens exactly the outages of such a CSV that are still as the script closed them.

  python scripts/close_untested_outages.py --database-file <database.toml> --csv <out.csv>
  python scripts/close_untested_outages.py --database-file <database.toml> --csv <out.csv> --apply
  python scripts/close_untested_outages.py --database-file <database.toml> --undo <out.csv>
"""

from __future__ import annotations

import argparse
import csv
from datetime import UTC, datetime
from pathlib import Path

from psycopg.rows import dict_row

FIELDS = (
    "outage_id",
    "network",
    "country",
    "source",
    "since",
    "last_test",
    "ends_at",
    "minutes_counted",
    "minutes_open_now",
)
SETTING = "pulse.untested_close_hours"
NAMES_SQL = "SELECT product_id,provider||' / '||name AS network FROM products"
REOPEN_SQL = (
    "UPDATE outages SET ended_at=NULL,end_reason=NULL WHERE outage_id=%s "
    "AND end_reason='not_measured' AND ended_at=%s RETURNING outage_id"
)


def _minutes(start: datetime, end: datetime) -> float:
    return round((end - start).total_seconds() / 60, 1)


def close_hours(cur) -> float:
    """The evaluator's pulse.untested_close_hours: the settings row, else the built-in default."""
    from atlas.orchestrator.db import DEFAULTS

    row = cur.execute("SELECT value FROM settings WHERE key=%s", (SETTING,)).fetchone()
    return float(row["value"] if row else DEFAULTS[SETTING])


def candidates(cur, now: datetime, hours: float) -> list[dict]:
    """The open outages the rule closes at `now`, each as a CSV row (FIELDS)."""
    from atlas.orchestrator import pulse_stale

    names = {r["product_id"]: r["network"] for r in cur.execute(NAMES_SQL).fetchall()}
    found = cur.execute(pulse_stale.UNTESTED_SQL, pulse_stale.untested_params(now, hours))
    rows = []
    for row in found.fetchall():
        end = pulse_stale.untested_end(row)
        rows.append(
            {
                "outage_id": row["outage_id"],
                "network": names.get(row["product_id"], str(row["product_id"])),
                "country": row["country_code"].strip(),
                "source": row["source"],
                "since": row["started_at"].isoformat(),
                "last_test": row["last_test"].isoformat() if row["last_test"] else "",
                "ends_at": end.isoformat(),
                "minutes_counted": _minutes(row["started_at"], end),
                "minutes_open_now": _minutes(row["started_at"], now),
            }
        )
    return rows


def close(cur, rows: list[dict]) -> int:
    """Close each listed outage at its `ends_at` (pulse_stale.UNTESTED_CLOSE_SQL); how many."""
    from atlas.orchestrator import pulse_stale

    closed = 0
    for row in rows:
        params = (datetime.fromisoformat(row["ends_at"]), row["outage_id"])
        closed += cur.execute(pulse_stale.UNTESTED_CLOSE_SQL, params).fetchone() is not None
    return closed


def reopen(cur, rows: list[dict]) -> int:
    """Reopen each outage of a CSV this script wrote that is still closed as it closed it."""
    reopened = 0
    for row in rows:
        params = (int(row["outage_id"]), datetime.fromisoformat(row["ends_at"]))
        reopened += cur.execute(REOPEN_SQL, params).fetchone() is not None
    return reopened


def write_csv(path: Path, rows: list[dict]) -> None:
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def read_csv(path: Path) -> list[dict]:
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def table(rows: list[dict]) -> str:
    lines = [" | ".join(FIELDS[1:])]
    lines += [" | ".join(str(r[f]) for f in FIELDS[1:]) for r in rows]
    return "\n".join(lines)


def run(conn, args) -> str:
    """One invocation on an open connection; the report to print."""
    cur = conn.cursor(row_factory=dict_row)
    if args.undo:
        return f"reopened {reopen(cur, read_csv(args.undo))} outages"
    now = args.now or datetime.now(UTC)
    hours = args.hours if args.hours is not None else close_hours(cur)
    rows = candidates(cur, now, hours)
    write_csv(args.csv, rows)
    report = f"{table(rows)}\n{len(rows)} outages without a test for {hours:g} h, CSV {args.csv}"
    if args.apply:
        report += f"\nclosed {close(cur, rows)} outages (undo: --undo {args.csv})"
    return report


def parse(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database-file", type=Path, required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--csv", type=Path, help="write the list here (dry run unless --apply)")
    action.add_argument("--undo", type=Path, help="reopen the outages of a CSV from --apply")
    parser.add_argument("--apply", action="store_true", help="close the listed outages")
    parser.add_argument("--hours", type=float, help="hours without a test (default: setting)")
    parser.add_argument("--now", type=datetime.fromisoformat, help="ISO time with zone")
    args = parser.parse_args(argv)
    if args.apply and not args.csv:
        parser.error("--apply needs --csv")
    return args


def main(argv=None) -> None:
    from atlas.storage_read import connect

    args = parse(argv)
    with connect(args.database_file) as conn:
        conn.read_only = not (args.apply or args.undo)
        print(run(conn, args))


if __name__ == "__main__":
    main()
