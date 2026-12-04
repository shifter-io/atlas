"""UPLOAD-PEAK-2's hour-start burst: about 2,000 small pulse uploads over 17 networks in 2 minutes.

Each network (burst-00 to burst-16) has one node with a running pulse run in each of
ceil(uploads / networks) batches; every run's archive is made beforehand. The uploads then start
at random moments over --spread seconds, as runs finishing near HH:00 do, and each behaves as a
node: a try that gets no reply in 60 s is given up, a 503 is retried after its Retry-After (at
most 300 s) or a doubling backoff capped at 60 s with jitter, whichever is longer. One JSON line:
the reply times of every answer and of the first tries (p50, p99), the answers by status, the
share that was not 2xx, the uploads stored and lost, how long until all were in, the kernel's
ListenOverflows and ListenDrops during the burst, and the database sessions waiting on a
network's import lock (storage.NETWORK_LOCK, sampled every 0.5 s: most and mean).

Two ways to run it, never on a workstation:
- Self-contained, on a disposable server: tests/upload_burst.sh makes a throwaway PostgreSQL;
  this script then starts `atlas orchestrator` over HTTPS on loopback, as production runs it,
  with --env for its environment and --server-src for another tree's code (the code before the
  change, for the "before" numbers).
- Against a running staging orchestrator: --database-file (staging's, never production's) and
  --url. The burst's nodes and batches are added to that database; ListenOverflows are the
  local kernel's, so run it on the orchestrator's machine.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import ssl
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))  # run as a script

from malloc_soak import RandomIPs  # noqa: E402

from atlas.orchestrator.archive import pack  # noqa: E402
from atlas.orchestrator.nodes import issue_token  # noqa: E402
from atlas.regions import region_id  # noqa: E402
from atlas.storage import NETWORK_LOCK, connect  # noqa: E402

COUNTRIES = ("DE", "FR", "GB", "US", "NL", "ES", "IT", "PL")
READ_TIMEOUT = 60  # the node's reply timeout for a pulse upload
RETRY_AFTER_MAX, BACKOFF_MAX = 300, 60
WAITING = (
    "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND NOT granted "
    f"AND classid={NETWORK_LOCK}::oid AND objsubid=2"
)


def network(index: int) -> str:
    return f"burst-{index:02d}"


def query(database, statement, params=None):
    with connect(database) as conn:
        return conn.execute(statement, params).fetchall()


def make_upload(job: tuple[int, str, int]) -> bytes:
    """One pulse run archive of network `index`, as its node uploads it."""
    from storage_cases import enrichment, measurement

    index, base, requests = job
    with tempfile.TemporaryDirectory(dir=base) as temporary:
        directory = Path(temporary)
        run = asyncio.run(
            measurement(
                directory, requests=requests, provider=network(index), transport_factory=RandomIPs
            )
        )
        enrichment(run, release="b" * 64)
        return pack(run, directory / "run.tar.gz").read_bytes()


def own_database(work: Path) -> Path:
    """A scratch database of the throwaway cluster (tests/upload_burst.sh), seeded."""
    from helpers import scratch_database
    from orchestrator_cases import prepare
    from storage_cases import credentials_file

    from atlas.providers.credentials import read_credentials
    from atlas.storage import initialize

    admin = read_credentials(os.environ["PG_TEST_ADMIN_FILE"], "postgres")
    database = credentials_file(admin, scratch_database(admin), work)
    initialize(database)
    prepare(database, COUNTRIES)
    return database


def plan(database: Path, networks: int, uploads: int) -> list[tuple[int, str, int]]:
    """A node per network (made once) and a running pulse run of each in ceil(uploads /
    networks) new batches: (network index, token, batch id) per upload, `uploads` of them."""
    tokens = [
        issue_token(database, provider=network(i), product="residential", region="fra1")["token"]
        for i in range(networks)
    ]
    rows = query(
        database,
        "SELECT n.provider,n.node_id,p.product_id FROM nodes n JOIN products p "
        "ON p.provider=n.provider AND p.name=n.product WHERE n.provider LIKE 'burst-%%'",
    )
    nodes = {provider: (node_id, product_id) for provider, node_id, product_id in rows}
    now, runs, fra1 = datetime.now(UTC), [], region_id("fra1")
    for b in range(math.ceil(uploads / networks)):
        ((batch_id,),) = query(
            database,
            "INSERT INTO test_batches(kind,country_code,region_id,target_id,scheduled_for,"
            "start_at,started_at,status) VALUES ('pulse',%s,%s,'generic_http',%s,%s,%s,"
            "'running') RETURNING batch_id",
            (COUNTRIES[b % len(COUNTRIES)], fra1, now + timedelta(seconds=b), now, now),
        )
        for i in range(networks):
            node_id, product_id = nodes[network(i)]
            query(
                database,
                "INSERT INTO batch_runs(batch_id,product_id,node_id,status,started_at) "
                "VALUES (%s,%s,%s,'running',now()) RETURNING 1",
                (batch_id, product_id, node_id),
            )
            runs.append((i, tokens[i], batch_id))
    return runs[:uploads]


def netstat() -> dict[str, int]:
    """The kernel's TcpExt ListenOverflows and ListenDrops (Linux; {} elsewhere)."""
    try:
        lines = Path("/proc/net/netstat").read_text().splitlines()
    except OSError:
        return {}
    for names, values in zip(lines[::2], lines[1::2], strict=False):
        if names.startswith("TcpExt:"):
            found = dict(zip(names.split()[1:], map(int, values.split()[1:]), strict=True))
            return {k: found.get(k, 0) for k in ("ListenOverflows", "ListenDrops")}
    return {}


class Tally:
    """What the burst saw: each answer's (status, seconds, first try)."""

    def __init__(self) -> None:
        self.answers: list[tuple[str, float, bool]] = []
        self.done_at: list[float] = []
        self.lost = 0


async def one_upload(session, url, token, body, delay, tally: Tally, began: float) -> None:
    await asyncio.sleep(delay)
    headers, deadline = {"Authorization": f"Bearer {token}"}, time.monotonic() + 1800
    for attempt in range(1000):
        sent, wait = time.monotonic(), 0.0
        try:
            async with session.post(url, data=body, headers=headers) as reply:
                await reply.read()
                status = str(reply.status)
                wait = min(float(reply.headers.get("Retry-After", 0) or 0), RETRY_AFTER_MAX)
        except (aiohttp.ClientError, TimeoutError) as exc:
            status = type(exc).__name__
        tally.answers.append((status, time.monotonic() - sent, attempt == 0))
        if status.startswith("2"):
            tally.done_at.append(time.monotonic() - began)
            return
        if status.isdigit() and status != "503":
            break
        backoff = min(BACKOFF_MAX, 2**attempt) * random.uniform(0.5, 1.0)
        if time.monotonic() + max(wait, backoff) > deadline:
            break
        await asyncio.sleep(max(wait, backoff))
    tally.lost += 1


async def sample_waiting(database, stop: asyncio.Event, found: list[int]) -> None:
    while not stop.is_set():
        found.append((await asyncio.to_thread(query, database, WAITING))[0][0])
        try:
            await asyncio.wait_for(stop.wait(), 0.5)
        except TimeoutError:
            pass


def percentile(values: list[float], share: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(share * len(ordered)))], 2)


def summary(tally: Tally, waiting: list[int], kernel: dict, took: float) -> dict:
    times = [seconds for _, seconds, _ in tally.answers]
    first = [seconds for _, seconds, is_first in tally.answers if is_first]
    statuses = Counter(status for status, _, _ in tally.answers)
    bad = sum(n for status, n in statuses.items() if not status.startswith("2"))
    return {
        "answers": len(times),
        "statuses": dict(statuses),
        "non_2xx_share": round(bad / len(times), 4) if times else None,
        "reply_p50_s": percentile(times, 0.5),
        "reply_p99_s": percentile(times, 0.99),
        "first_try_p50_s": percentile(first, 0.5),
        "first_try_p99_s": percentile(first, 0.99),
        "stored": len(tally.done_at),
        "lost": tally.lost,
        "all_stored_after_s": round(max(tally.done_at), 1) if tally.done_at else None,
        "burst_s": round(took, 1),
        "lock_waiters_max": max(waiting, default=0),
        "lock_waiters_mean": round(sum(waiting) / len(waiting), 1) if waiting else 0,
    } | kernel


async def burst(args, database, url, runs, bodies) -> dict:
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    connector = aiohttp.TCPConnector(limit=0, ssl=context, force_close=True)
    timeout = aiohttp.ClientTimeout(sock_connect=READ_TIMEOUT, sock_read=READ_TIMEOUT)
    tally, waiting, stop = Tally(), [], asyncio.Event()
    before, began = netstat(), time.monotonic()
    sampler = asyncio.create_task(sample_waiting(database, stop, waiting))
    async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
        await asyncio.gather(
            *(
                one_upload(
                    session,
                    f"{url}/v1/results?batch_id={batch_id}",
                    token,
                    body,
                    random.uniform(0, args.spread),
                    tally,
                    began,
                )
                for (_, token, batch_id), body in zip(runs, bodies, strict=True)
            )
        )
    stop.set()
    await sampler
    after = netstat()
    kernel = {k: after[k] - before.get(k, 0) for k in after}
    return summary(tally, waiting, kernel, time.monotonic() - began)


def start_server(args, work: Path, database: Path) -> tuple[subprocess.Popen, str]:
    from dbip_fakes import DE, US, tiny_mmdb
    from helpers import self_signed

    cert, key = self_signed(work, "burst")
    mmdb = work / "dbip.mmdb"
    mmdb.write_bytes(tiny_mmdb(US, DE))
    env = os.environ | {"DBIP_MMDB": str(mmdb), "ADMIN_PASSWORD": "burst"}
    env |= {"MALLOC_ARENA_MAX": "4"} | dict(item.split("=", 1) for item in args.env)
    if args.server_src:
        env["PYTHONPATH"] = str(Path(args.server_src).resolve())
    argv = [sys.executable, "-c", "from atlas.cli import main; raise SystemExit(main())"]
    argv += ["orchestrator", "--host", "127.0.0.1", "--port", str(args.port)]
    argv += ["--database-file", str(database), "--tls-cert", str(cert), "--tls-key", str(key)]
    log = (work / "orchestrator.log").open("w")
    server = subprocess.Popen(argv, env=env, stdout=log, stderr=subprocess.STDOUT, cwd=work)
    return server, f"https://127.0.0.1:{args.port}"


async def ready(url: str, server: subprocess.Popen | None) -> None:
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=context)) as session:
        for _ in range(120):
            if server is not None and server.poll() is not None:
                raise SystemExit("the orchestrator stopped at start: see orchestrator.log")
            try:
                async with session.get(f"{url}/health") as reply:
                    if reply.status == 200:
                        return
            except aiohttp.ClientError:
                pass
            await asyncio.sleep(0.5)
    raise SystemExit("the orchestrator did not answer /health in 60 s")


async def main_async(args) -> None:
    work = Path(tempfile.mkdtemp(prefix="burst-"))
    database = Path(args.database_file) if args.database_file else own_database(work)
    server, url = (None, args.url) if args.url else start_server(args, work, database)
    try:
        await ready(url, server)
        runs = plan(database, args.networks, args.uploads)
        jobs = [(i, str(work), args.requests) for i, _, _ in runs]
        with ProcessPoolExecutor(args.makers) as pool:
            bodies = list(pool.map(make_upload, jobs, chunksize=16))
        head = {n: getattr(args, n) for n in ("label", "uploads", "networks", "spread", "requests")}
        print(json.dumps(head | {"env": args.env, "server_src": args.server_src}), flush=True)
        print(json.dumps(await burst(args, database, url, runs, bodies), indent=1), flush=True)
    finally:
        if server is not None:
            server.terminate()
            server.wait(60)
            lines = (work / "orchestrator.log").read_text().splitlines()
            marks = ("listen backlog", "import threads")
            started = [line for line in lines if any(mark in line for mark in marks)]
            print("\n".join(started + lines[-5:]), file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--uploads", type=int, default=2000)
    parser.add_argument("--networks", type=int, default=17)
    parser.add_argument("--spread", type=float, default=120, help="seconds the starts spread over")
    parser.add_argument("--requests", type=int, default=50, help="requests per run (its IPs)")
    parser.add_argument("--makers", type=int, default=os.cpu_count() or 2)
    parser.add_argument("--port", type=int, default=18443)
    parser.add_argument("--label", default="after")
    parser.add_argument("--env", action="append", default=[], help="NAME=value for the server")
    parser.add_argument("--server-src", help="the src/ directory of the code to serve")
    parser.add_argument("--database-file", help="a running staging's database (with --url)")
    parser.add_argument("--url", help="a running staging orchestrator's base URL")
    args = parser.parse_args()
    if bool(args.database_file) != bool(args.url):
        parser.error("--database-file and --url go together")
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
