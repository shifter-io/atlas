#!/usr/bin/env python3
"""RETENTION-REHEARSAL-1: the dataset steps of docs/runbooks/ip-retention-rehearsal.md.

  retention_rehearsal.py fetch --spaces-file <toml> --networks a,b --from D --to D --out ROOT
  retention_rehearsal.py purge --database-file <staging toml> --work-dir DIR [--apply]

fetch downloads, read-only, every network-hour's raw files of the UTC days from..to into the
spool layout under ROOT (rawhours.fetch: each object checked against its sha256), for
`atlas archive rebuild --spool ROOT`. A network-hour listed in ROOT/fetched.txt is skipped, so a
stopped fetch resumes; one with no object in the bucket is listed as missing.

purge does to the staging database what production's daily archive does, without Spaces: each
due day (archive.job.waiting), oldest first, is exported to a local file in DIR (never uploaded,
removed after) and, with --apply, deleted by the archive's own purge_day (its due rule, the
manifest's row counts, one transaction). The dry run (the default) prints the same days with
their per-table rows and deletes nothing. It refuses every database but proxy_reviews_staging.
A day that fails (a refusal of purge_day, a lock timeout) ends the run with exit 1; the summary
still lists the days purged before it, and that day stays in the database. Each prints one JSON
summary; exit 2: refused, nothing changed.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import psycopg

from atlas.archive import ArchiveError, job, rawhours
from atlas.archive.spaces import Spaces
from atlas.storage import connect

STAGING = "proxy_reviews_staging"  # scripts/scale/target.STAGING
DONE = "fetched.txt"


def _record(out: Path, name: str) -> None:
    with (out / DONE).open("a") as log:
        log.write(name + "\n")


def _fetch_hour(spaces, hour: datetime, networks: list[str], out: Path, report: dict) -> None:
    done = set((out / DONE).read_text().split()) if (out / DONE).exists() else set()
    keys = rawhours.listing(spaces, hour)
    present = {rawhours.PART.fullmatch(k.rsplit("/", 1)[1])["network"] for k in keys}
    for network in networks:
        name = f"{hour:%Y-%m-%dT%H}/{network}"
        if name in done:
            report["skipped"] += 1
        elif network not in present:
            report["missing"].setdefault(network, []).append(f"{hour:%Y-%m-%dT%H}")
        else:
            rawhours.fetch(spaces, hour, network, out)
            _record(out, name)
            report["fetched"] += 1


def fetch(spaces, networks: list[str], first: date, last: date, out: Path) -> dict:
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    report = {"fetched": 0, "skipped": 0, "missing": {}}
    hour = datetime.combine(first, time(), UTC)
    while hour.date() <= last:
        _fetch_hour(spaces, hour, networks, out, report)
        hour += timedelta(hours=1)
    return report


def purge(database: Path, work: Path, apply: bool, now: datetime) -> dict:
    with connect(database) as conn:
        name = conn.execute("SELECT current_database()").fetchone()[0]
    if name != STAGING:
        raise ArchiveError(f"purge runs only on {STAGING}, not {name!r}")
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    report = {"applied": apply, "days": []}
    try:
        return report | _due_days(database, work, apply, now, report["days"])
    except (ArchiveError, psycopg.Error) as exc:  # the days before it stay purged and listed
        return report | {"failed": f"{type(exc).__name__}: {exc}"}


def _due_days(database: Path, work: Path, apply: bool, now: datetime, days: list) -> dict:
    """Export (and with apply purge) each due day, oldest first, into `days`; where it stopped."""
    day, reason = job.oldest_day(database), None
    while day is not None and not (reason := job.waiting(database, day, now)):
        path, manifest = job.export_day(database, day, work)
        try:
            rows = {t["name"]: t["rows"] for t in manifest["tables"] if t["role"] == "fact"}
            entry = {"day": day.isoformat(), "rows": rows}
            if apply:
                entry["purged"] = job.purge_day(database, day, manifest, now)
        finally:
            path.unlink(missing_ok=True)
        days.append(entry)
        day += timedelta(days=1)
    return {"stopped_at": day and day.isoformat(), "not_due": reason}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    actions = parser.add_subparsers(dest="action", required=True)
    get = actions.add_parser("fetch")
    get.add_argument("--spaces-file", type=Path, required=True)
    get.add_argument("--networks", required=True, help="comma-separated network folders")
    get.add_argument("--from", dest="first", type=date.fromisoformat, required=True)
    get.add_argument("--to", dest="last", type=date.fromisoformat, required=True)
    get.add_argument("--out", type=Path, required=True)
    cut = actions.add_parser("purge")
    cut.add_argument("--database-file", type=Path, required=True)
    cut.add_argument("--work-dir", type=Path, required=True)
    cut.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.action == "fetch":
            spaces = Spaces.from_file(args.spaces_file, attempts=3)
            names = [n for n in args.networks.split(",") if n]
            report = fetch(spaces, names, args.first, args.last, args.out)
        else:
            report = purge(args.database_file, args.work_dir, args.apply, datetime.now(UTC))
    except ArchiveError as exc:
        print(json.dumps({"refused": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps(report, default=str))
    return 1 if "failed" in report else 0


if __name__ == "__main__":
    sys.exit(main())
