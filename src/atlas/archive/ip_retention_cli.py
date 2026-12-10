"""`atlas db ip-retention --dry-run | --apply` (operator, IP-RETENTION-3; ip_retention_run.py).

`--dry-run` prints the cutoff and the rows a full sweep would delete per table, read only.
`--apply --expect-dbname NAME [--budget-minutes N] [--all-addresses]` runs the sweep in the
current HH:30-HH:55 gap, as the orchestrator's job does. Both are refused outside a gap (exit 2,
nothing changed). IP-RETENTION-4: `--apply` needs `--expect-dbname` (a usage error without it,
exit 2); when given, the session's current_database() is read first, before anything else, and a
different name is refused (exit 2, nothing else run). An invariant failure stops the sweep (exit
1, nothing more deleted). Both print JSON with the database's name.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

BUDGET_MINUTES = 60  # orchestrator.db.DEFAULTS' ip_retention.budget_minutes


def register(commands) -> None:
    parser = commands.add_parser("db", help="Database upkeep (operator)")
    actions = parser.add_subparsers(dest="db_action", required=True)
    sweep = actions.add_parser("ip-retention", help="The 30-day sweep of the per-IP tables")
    sweep.add_argument("--database-file", type=Path, required=True)
    mode = sweep.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Count what it would delete")
    mode.add_argument("--apply", action="store_true", help="Delete, in the current gap only")
    sweep.add_argument("--expect-dbname", help="The database's name (required with --apply)")
    sweep.add_argument("--budget-minutes", type=float, default=BUDGET_MINUTES)
    sweep.add_argument("--all-addresses", action="store_true", help="Walk every address")


def dispatch(args) -> int:
    from ..storage import connect
    from .ip_retention import APPLICATION, IpRetentionError
    from .ip_retention_run import apply_gap, dry_run

    if args.apply and not args.expect_dbname:
        print("ip-retention: --apply needs --expect-dbname <the database's name>", file=sys.stderr)
        return 2
    with connect(args.database_file, APPLICATION) as conn:
        conn.autocommit = True
        name = conn.execute("SELECT current_database()").fetchone()[0]
        if args.expect_dbname not in (None, name):
            expected = args.expect_dbname
            print(
                f"ip-retention refused: connected to {name}, expected {expected}; nothing changed",
                file=sys.stderr,
            )
            return 2
        try:
            if args.dry_run:
                report = dry_run(conn)
            else:
                report = apply_gap(conn, args.budget_minutes, args.all_addresses)
        except IpRetentionError as exc:
            print(f"ip-retention stopped: {exc}", file=sys.stderr)
            return 1
    if report is None:
        print("ip-retention refused: outside the HH:30-HH:55 gap; nothing changed", file=sys.stderr)
        return 2
    print(json.dumps({"database": name} | report, indent=2))
    return 0
