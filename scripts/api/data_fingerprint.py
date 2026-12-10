#!/usr/bin/env python3
"""Fingerprint every row the API can read, and compare two fingerprints (API-DATA-FINGERPRINT-1).

  data_fingerprint.py fingerprint --database-file F --expect-dbname NAME --out FILE
                                  [--tables T,...] [--statement-timeout S] [--any-time]
  data_fingerprint.py compare A B [--report FILE] [--allow-asof-change]

The API's login reads only src/atlas/dbserver/api_tables.txt and schema site (`db-server check`,
TestAPIRoleIsRefused). Per table, in one read-only session: the row count and an order-independent
hash, the sum of hashtextextended() over each row's jsonb without the volatile paths of
fingerprint-volatile.txt. The build tables hold only what the API reads of them (scope()). Nothing
printed or written holds a row or a secret. Exit 0 when done (compare: nothing differs), 1 on a
difference or a build published during the run, 2 on bad use or a refusal. docs/endpoint-snapshot.md
has the rest.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fingerprint_paths import load_volatile, strip, trie  # noqa: E402
from snapshot_diff import write_private  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
API_TABLES = ROOT / "src" / "atlas" / "dbserver" / "api_tables.txt"
VOLATILE = Path(__file__).resolve().parent / "fingerprint-volatile.txt"
APPLICATION = "api-data-fingerprint"
FORMAT = "api-data-fingerprint/1"
QUIET = (15, 53)  # a table starts only at HH:15-HH:53, never in the hour starts
NAME = re.compile(r"[a-z_][a-z0-9_]*\Z")
RANK_HISTORY_DAYS = 30  # api/internal/store/ranks.go RankHistoryDays (a test reads it there)
# The settings a value's text depends on: set, recorded, and equal in two compared runs.
SETTINGS = {
    "TimeZone": "UTC",
    "DateStyle": "ISO, MDY",
    "IntervalStyle": "postgres",
    "extra_float_digits": "1",
    "bytea_output": "hex",
}

# The served build (parts.go snapshotSQL, load.go) and its as-of.
SERVED = (
    "SELECT c.build_id, b.as_of FROM public.current_calculation c "
    "JOIN public.calculation_builds b USING (build_id) WHERE c.singleton"
)
# The builds whose payload the rank history reads (ranks.go rankHistorySQL, the same predicate).
HISTORY = (
    "SELECT b.build_id FROM public.calculation_builds b JOIN public.calculated_snapshots s "
    "ON s.build_id = b.build_id CROSS JOIN public.calculation_builds cur "
    "WHERE cur.build_id = %s AND b.published AND b.as_of < cur.as_of "
    "AND b.as_of >= cur.as_of - make_interval(days => %s)"
)
# The served head as the API reads it (parts.go: api_head, else the payload).
HEAD = (
    "SELECT coalesce(s.api_head::jsonb, s.payload) FROM public.calculated_snapshots s "
    "WHERE s.build_id = %s"
)
# The network lists the served head names (network.go: networks[].windows.<w>.lists.id), each
# with its key; a v4 build reads no other list (netlists.go netCountSQL, lists.go listSQL).
LISTS = (
    "SELECT l.list_id, l.product_id, l.cohort, l.window_hours FROM public.calculated_lists l "
    "WHERE l.list_id IN (SELECT (jsonb_path_query(h, '$.networks[*].windows.*.lists.id') "
    "#>> '{}')::bigint FROM (" + HEAD + ") x(h))"
)
NAMED = (
    "SELECT count(DISTINCT x) FROM jsonb_path_query((" + HEAD + "), "
    "'$.networks[*].windows.*.lists.id') x"
)
# What each build table holds of the API's: (filter, a key added to each row).
SCOPES = {
    "public.calculation_builds": ("t.build_id = ANY(%(builds)s::bigint[])", ""),
    "public.calculated_snapshots": ("t.build_id = ANY(%(builds)s::bigint[])", ""),
    "public.calculated_lists": ("t.list_id = ANY(%(lists)s::bigint[])", ""),
    # A list's id is new in every build: its rows carry the list's own key instead.
    "public.calculated_list_rows": (
        "t.list_id = ANY(%(lists)s::bigint[])",
        "jsonb_build_object('list', %(keys)s::jsonb -> t.list_id::text)",
    ),
}


class Refused(Exception):
    """A run that must not go on: exit 2, nothing more read."""


def api_tables() -> list[str]:
    """The tables and views of api_tables.txt (read each run, never a copy)."""
    names = []
    for line in API_TABLES.read_text(encoding="utf-8").splitlines():
        name = line.split("#", 1)[0].strip()
        schema, _, table = name.partition(".")
        if name and (schema != "public" or not NAME.match(table)):
            raise ValueError(f"api_tables.txt: not a public table name: {name!r}")
        names += [name] if name else []
    return names


def columns(conn, table: str) -> list[str]:
    """`name:type` of each column of a table or view, in order; a missing one is an error."""
    if conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is None:
        raise ValueError(f"{table}: listed but missing")
    query = (
        "SELECT attname || ':' || format_type(atttypid, atttypmod) FROM pg_attribute "
        "WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped ORDER BY attnum"
    )
    return [c for (c,) in conn.execute(query, (table,)).fetchall()]


def statement(table: str, cols: list[str], paths: list[tuple[str, ...]]) -> str:
    """The table's count and hash in one statement, its rows without the volatile paths."""
    types = dict(c.split(":", 1) for c in cols)
    row, ids = "to_jsonb(t)", itertools.count()
    where, key = SCOPES.get(table, ("", ""))
    for path in paths:
        if path[0] not in types:
            raise ValueError(f"fingerprint-volatile.txt: {table} has no column {path[0]}")
    for col in sorted({p[0] for p in paths if len(p) > 1 and types[p[0]] != "jsonb"}):
        row = f"({row} || jsonb_build_object('{col}', t.\"{col}\"::jsonb))"
    row = f"({row} || {key})" if key else row
    row = strip(row, trie(paths), ids) if paths else row
    schema, name = table.split(".")
    return (
        "SELECT count(*), coalesce(sum(hashtextextended(r::text, 0)), 0)::text FROM "
        f'(SELECT {row} AS r FROM "{schema}"."{name}" t{" WHERE " + where if where else ""}) f'
    )


def relations(conn) -> list[str]:
    """api_tables.txt's tables, then every table and view of schema site."""
    site = conn.execute(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'site' AND c.relkind IN ('r', 'v', 'm', 'p', 'f') "
        "AND NOT c.relispartition ORDER BY 1"
    ).fetchall()
    for (name,) in site:
        if not NAME.match(name):
            raise ValueError(f"site: unexpected table name {name!r}")
    return api_tables() + [f"site.{name}" for (name,) in site]


def scope(conn) -> dict:
    """The served build, the builds and lists the API reads with it, and each list's key; Refused
    without a served v4 build, when the head names a list not stored, or two lists share a key."""
    found = conn.execute(SERVED).fetchone()
    if found is None:
        raise Refused("no served build (current_calculation is empty)")
    build = found[0]
    if not conn.execute(f"SELECT coalesce(({HEAD}) ? 'networks', false)", (build,)).fetchone()[0]:
        raise Refused("the served head has no networks: not a v4 build, which this tool reads")
    history = [b for (b,) in conn.execute(HISTORY, (build, RANK_HISTORY_DAYS)).fetchall()]
    lists = conn.execute(LISTS, (build,)).fetchall()
    if conn.execute(NAMED, (build,)).fetchone()[0] != len(lists):
        raise Refused("the served head names a list that is not stored")
    keys = {str(i): [p, c, h] for i, p, c, h in lists}
    if len({json.dumps(k) for k in keys.values()}) != len(keys):
        raise Refused("two served lists share (product_id, cohort, window_hours): not merged")
    return {
        "build": {"id": build, "asOf": found[1].isoformat()},
        "params": {"builds": [build, *history], "lists": [i for i, *_ in lists]}
        | {"keys": json.dumps(keys)},
    }


def connect(database_file: Path, timeout: float):
    """A read-only session (each statement its own transaction) with a statement timeout."""
    from atlas.storage_read import connect as pg_connect

    conn = pg_connect(
        database_file,
        "default_transaction_read_only=on",
        f"statement_timeout={int(timeout * 1000)}",
        "lock_timeout=10000",
        f"application_name={APPLICATION}",
        *(f"{k}={v}".replace(" ", "\\ ") for k, v in SETTINGS.items()),  # a space escaped for libpq
    )
    conn.autocommit = True
    return conn


def session(conn) -> dict[str, str]:
    """The settings a value's text depends on, as the session has them, and the server version."""
    names = [*SETTINGS, "server_version_num"]
    return {n: conn.execute("SELECT current_setting(%s)", (n,)).fetchone()[0] for n in names}


def wait_quiet(clock=time.time, sleep=time.sleep) -> None:
    """Return at once at HH:15-HH:53, else sleep until HH:15."""
    while not QUIET[0] <= (minute := int(clock() // 60 % 60)) < QUIET[1]:
        wait = (QUIET[0] - minute) % 60 * 60 - clock() % 60
        print(f"waiting {wait / 60:.0f} min: the hour start", file=sys.stderr)
        sleep(max(1.0, wait))


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def begin(out: Path, header: dict) -> dict:
    """The output so far: an earlier run's finished tables when it read the same build."""
    if not out.exists():
        return header | {"tables": {}}
    done = json.loads(out.read_text(encoding="utf-8"))
    if {k: done.get(k) for k in header} != header:
        raise Refused(f"{out.name} holds another database, build or list: use a new --out")
    return done


def prepare(conn, args: argparse.Namespace) -> tuple[dict, dict, dict]:
    """(header, statements, scope) after the name check, before any table is read."""
    name = conn.execute("SELECT current_database()").fetchone()[0]
    if name != args.expect_dbname:
        raise Refused(f"connected to {name}, expected {args.expect_dbname}; nothing read")
    volatile, tables = load_volatile(args.volatile), relations(conn)
    if unknown := sorted(set(volatile) - set(tables)):
        raise ValueError(f"fingerprint-volatile.txt: not a table the API reads: {unknown}")
    if missing := sorted(set(args.tables or []) - set(tables)):
        raise Refused(f"--tables: not a table the API reads: {missing}")
    cols = {t: columns(conn, t) for t in tables}
    statements = {t: statement(t, cols[t], volatile.get(t, [])) for t in tables}
    found = scope(conn)
    header = {"format": FORMAT, "database": name, "build": found["build"]}
    header |= {"session": session(conn), "columns": cols}
    header |= {"apiTables": digest(API_TABLES), "volatile": digest(args.volatile)}
    return header, statements, found


def fingerprint(args: argparse.Namespace) -> int:
    with connect(args.database_file, args.statement_timeout) as conn:
        header, statements, found = prepare(conn, args)
        doc = begin(args.out, header)
        doc["scope"] = {k: len(found["params"][k]) for k in ("builds", "lists")}
        for table in args.tables or list(statements):
            if table in doc["tables"]:
                print(f"{table}: resumed", file=sys.stderr)
                continue
            if not args.any_time:
                wait_quiet()
            start = time.monotonic()
            params = found["params"] if table in SCOPES else None
            rows, total = conn.execute(statements[table], params).fetchone()
            seconds = round(time.monotonic() - start, 1)
            doc["tables"][table] = {"rows": rows, "hash": total, "seconds": seconds}
            doc["partial"] = set(doc["tables"]) != set(statements)
            write_private(args.out, json.dumps(doc, indent=1, sort_keys=True))
            print(f"{table}: {rows} rows, {seconds} s", file=sys.stderr)
        if conn.execute(SERVED).fetchone()[0] != header["build"]["id"]:
            print("a build was published during the run: take it again", file=sys.stderr)
            args.out.unlink()
            return 1
    seconds = round(sum(t["seconds"] for t in doc["tables"].values()), 1)
    print(
        json.dumps(
            {"database": header["database"], "asOf": header["build"]["asOf"]}
            | {"tables": len(doc["tables"]), "partial": doc["partial"], "seconds": seconds}
        )
    )
    return 0


def comparable(a: dict, b: dict) -> None:
    """Refused when two fingerprints were taken in ways whose hashes do not compare."""
    if a.get("format") != FORMAT or b.get("format") != FORMAT:
        raise Refused("not a data fingerprint file")
    if a.get("partial", True) or b.get("partial", True):
        raise Refused("a partial fingerprint (--tables, or a stopped run: resume it first)")
    for key in ("session", "apiTables", "volatile"):
        if a[key] != b[key]:
            raise Refused(f"taken with different {key}: the hashes do not compare")
    for table in sorted(a["columns"].keys() & b["columns"].keys()):
        x, y = set(a["columns"][table]), set(b["columns"][table])
        if x != y:
            raise Refused(f"{table} columns differ: A only {sorted(x - y)}, B only {sorted(y - x)}")


def compare(args: argparse.Namespace) -> int:
    a, b = (json.loads(p.read_text(encoding="utf-8")) for p in (args.a, args.b))
    comparable(a, b)
    lines, bad = {}, 0
    for table in sorted(a["tables"].keys() | b["tables"].keys()):
        x, y = a["tables"].get(table), b["tables"].get(table)
        if x is None or y is None:
            lines[table] = f"ONLY  in {'A' if y is None else 'B'}"
        elif (x["rows"], x["hash"]) == (y["rows"], y["hash"]):
            lines[table] = f"ok    rows {x['rows']}"
        else:
            hashed = "hash differs" if x["hash"] != y["hash"] else "hash equal"
            lines[table] = f"DIFF  rows {x['rows']} -> {y['rows']}, {hashed}"
        bad += not lines[table].startswith("ok")
        print(f"{lines[table][:6]}{table}  {lines[table][6:]}")
    as_of = [a["build"]["asOf"], b["build"]["asOf"]]
    same_t = as_of[0] == as_of[1]
    print(f"{len(lines)} tables: {bad} differ or are in one only")
    print(f"as-of: A {as_of[0]}, B {as_of[1]}: " + ("same" if same_t else "DIFFERS"))
    report = args.report or _private(str(args.b.with_name(f"{args.b.stem}-compare.json")))
    write_private(report, json.dumps({"tables": lines, "asOf": as_of}, indent=1, sort_keys=True))
    return 1 if bad or not (same_t or args.allow_asof_change) else 0


def _private(value: str) -> Path:
    out = Path(value).expanduser().resolve()
    if out == ROOT or ROOT in out.parents:
        raise argparse.ArgumentTypeError(
            "must be outside the repository (fingerprints are private)"
        )
    return out


def _tables(value: str) -> list[str]:
    return [t.strip() for t in value.split(",") if t.strip()]


def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fingerprint", help="count and hash every table the API reads")
    f.add_argument("--database-file", type=Path, required=True)
    f.add_argument("--expect-dbname", required=True, help="refused unless current_database()")
    f.add_argument("--out", type=_private, required=True, help="private file outside the repo")
    f.add_argument("--tables", type=_tables, help="only these (schema.table, comma separated)")
    f.add_argument("--statement-timeout", type=float, default=1800.0, help="seconds per table")
    f.add_argument("--any-time", action="store_true", help="also start tables in HH:53-HH:15")
    f.add_argument("--volatile", type=Path, default=VOLATILE, help="the volatile-path list")
    c = sub.add_parser("compare", help="compare two fingerprints table by table")
    c.add_argument("a", type=Path)
    c.add_argument("b", type=Path)
    c.add_argument("--report", type=_private, help="report file outside the repository")
    c.add_argument("--allow-asof-change", action="store_true", help="builds at different as-ofs")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        return fingerprint(args) if args.cmd == "fingerprint" else compare(args)
    except Refused as e:
        print(f"data_fingerprint refused: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # boundary: psycopg, OS and value errors end the run on one line
        print(f"data_fingerprint: {type(e).__name__}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
