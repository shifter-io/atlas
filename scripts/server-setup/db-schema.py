#!/usr/bin/env python3
"""The deploy's schema-version reader (scripts/server-setup.sh, `schema_gate`; SETUP-MIGRATE-1).

  db-schema.py <database file>   the database's schema_versions rows, read-only
  db-schema.py --expected        the installed atlas package's own (SCHEMA_VERSION, checksum)

Each row is printed as `<version> <checksum>`, lowest version first. The deploy runs it with a
venv's Python, `-I`: before `uv sync` with the live venv (its atlas only connects: the login file
and TLS rules of storage_read.connect), and in `--migrate-only` with the target's temporary venv,
whose atlas.storage is the code the database must match. The session is read-only with a 10 s
statement timeout, so it never changes or waits on the database for long.
"""

import sys

READ = "SELECT version, checksum FROM schema_versions ORDER BY version"
SETTINGS = ("default_transaction_read_only=on", "statement_timeout=10000")


def recorded(database_file: str) -> list[tuple[int, str]]:
    """The database's schema_versions rows, read in a read-only session."""
    from atlas.storage_read import connect

    with connect(database_file, *SETTINGS) as conn:
        return [(int(v), str(c)) for v, c in conn.execute(READ).fetchall()]


def expected() -> list[tuple[int, str]]:
    """The one row this atlas package's storage.initialize() and migrate() record."""
    from atlas import storage

    return [(storage.SCHEMA_VERSION, storage._schema()[1])]


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: db-schema.py <database file> | --expected", file=sys.stderr)
        return 2
    try:
        rows = expected() if argv[1] == "--expected" else recorded(argv[1])
    except Exception as exc:  # boundary: the deploy stops on exit 1, with the reason on one line
        print(f"db-schema.py: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    for version, checksum in rows:
        print(version, checksum)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
