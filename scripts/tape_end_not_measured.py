"""TAPE-NOTMEASURED-1 backfill (#1450): the tape ends of outages closed as not measured earlier.

The pulse evaluator writes the neutral end of each outage it closes as 'not_measured'
(orchestrator/tape_unmeasured.write_ends()). This script writes, with the same query
(tape_unmeasured.ENDS_SQL), the ends of the outages closed before that rule ran, for the
operator to run with the owner's GO. Without --apply it only reads (a read-only session): it
prints each end (kind, network, country, down since, end, minutes measured down) and writes the
CSV. --apply writes them in one transaction, then the CSV with their event ids. --undo removes
exactly the events of such a CSV and takes them off the tape's counts (test_event_buckets).

  python scripts/tape_end_not_measured.py --database-file <database.toml> --csv <out.csv>
  python scripts/tape_end_not_measured.py --database-file <database.toml> --csv <out.csv> --apply
  python scripts/tape_end_not_measured.py --database-file <database.toml> --undo <out.csv>
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime
from pathlib import Path

from psycopg.rows import dict_row

FIELDS = ("event_id", "kind", "network", "country", "down_since", "ends_at", "minutes_down")
NAMES_SQL = "SELECT product_id,provider||' / '||name AS network FROM products"
# The listed events of the two kinds, and their counts on the tape's buckets (the insert
# trigger's, test_event_buckets_add: signal 0 counts in `events` only).
UNDO_SQL = """
WITH gone AS (
 DELETE FROM test_events WHERE event_id=ANY(%s) AND kind IN ('pulse_end_not_measured',
 'end_not_measured') RETURNING at,product_id,kind
), counts AS (
 SELECT date_bin('30 minutes',at,'2000-01-01 00:00+00') AS bucket_start,
 coalesce(product_id,0) AS product_id,CASE WHEN left(kind,6)='pulse_' THEN 'pulse'
 ELSE 'incident' END AS category,count(*)::integer AS n FROM gone GROUP BY 1,2,3
), fixed AS (
 UPDATE test_event_buckets b SET events=b.events-c.n FROM counts c
 WHERE b.bucket_start=c.bucket_start AND b.product_id=c.product_id AND b.category=c.category
 RETURNING 1
)
SELECT (SELECT count(*) FROM gone) AS removed,(SELECT count(*) FROM fixed) AS buckets
"""


def ends(cur, since: datetime | str) -> list:
    """The ends the tape lacks since `since`: (CSV row, tape event) pairs, oldest first."""
    from atlas.orchestrator import tape_unmeasured

    names = {r["product_id"]: r["network"] for r in cur.execute(NAMES_SQL).fetchall()}
    found = []
    params = {"ids": None, "since": since}
    for row in cur.execute(tape_unmeasured.ENDS_SQL, params).fetchall():
        event = tape_unmeasured.end_event(row)
        line = {
            "event_id": "",
            "kind": event.kind,
            "network": names.get(row["product_id"], str(row["product_id"])),
            "country": event.country_code or "",
            "down_since": row["down_since"].isoformat(),
            "ends_at": event.at.isoformat(),
            "minutes_down": round(event.data["duration_s"] / 60, 1),
        }
        found.append((line, event))
    return found


def write(conn, found: list) -> int:
    """Insert each end's event (ENDS_SQL lists only ends whose month's partition exists); sets
    each line's event_id."""
    from atlas.orchestrator.events import INSERT_SQL, columns

    cur = conn.cursor(row_factory=dict_row)
    for line, event in found:
        line["event_id"] = cur.execute(INSERT_SQL, columns(event)).fetchone()["event_id"]
    return len(found)


def write_csv(path: Path, lines: list[dict]) -> None:
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(lines)


def read_csv(path: Path) -> list[dict]:
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def undo(cur, path: Path) -> str:
    """Remove the events of a CSV from --apply, and their counts; a second undo removes none."""
    ids = [int(r["event_id"]) for r in read_csv(path) if r["event_id"]]
    done = cur.execute(UNDO_SQL, (ids,)).fetchone()
    return f"removed {done['removed']} events ({done['buckets']} tape count buckets corrected)"


def run(conn, args) -> str:
    """One invocation on an open connection; the report to print."""
    cur = conn.cursor(row_factory=dict_row)
    if args.undo:
        return undo(cur, args.undo)
    from atlas.orchestrator.tape_unmeasured import ALL_TIME

    found = ends(cur, args.since or ALL_TIME)
    lines = [line for line, _ in found]
    report = "\n".join(" | ".join(str(r[f]) for f in FIELDS[1:]) for r in lines)
    report += f"\n{len(found)} ends not on the tape, CSV {args.csv}"
    if args.apply:
        report += f"\nwrote {write(conn, found)} events (undo: --undo {args.csv})"
    write_csv(args.csv, lines)
    return report


def parse(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database-file", type=Path, required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--csv", type=Path, help="write the list here (dry run unless --apply)")
    action.add_argument("--undo", type=Path, help="remove the events of a CSV from --apply")
    parser.add_argument("--apply", action="store_true", help="write the listed events")
    parser.add_argument(
        "--since", type=datetime.fromisoformat, help="only ends from then (ISO time with zone)"
    )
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
