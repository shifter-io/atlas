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

IMPORT-LOCK-SCOPE-1: --shared-ips N draws every run's exits from one pool of N addresses that
every network shares, so imports of different networks add the same IPs at once; the line then
also gives the sessions waiting on another transaction's rows (Lock/transactionid, most and mean)
and the orchestrator's slow-import lines (storage_locks): how many, and their longest network
lock hold and shared step. --stages serves through tests/burst_stages_server.py, which logs every
import's timing; the line then gives each timing's p50, p99 and mean over the burst's imports.

IMPORT-LOCK-SCOPE-2: every run reports the same release, so shared IPs are shared (IP, release)
pairs too; the sampler also counts the sessions waiting on another transaction's rows in INSERT
INTO ip_enrichment while holding a network's lock (the wait the change removes) and those waiting
on rows without one (inside the shared step), and the line gives the box's CPU busy share over
the burst (Linux), to tell a cost from queueing on a saturated box.

Run it on a disposable server, never on a workstation: tests/upload_burst.sh makes a throwaway
PostgreSQL; this script then makes a scratch database and starts `atlas orchestrator` over
HTTPS on loopback, as production runs it, with --env for its environment, --per-network for
results.ingest_per_network and --server-src for another tree's code (the code before the change,
for the "before" numbers). Everything it adds lives in that scratch database.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import math
import os
import random
import re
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

from atlas.models import Outcome  # noqa: E402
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
ROW_WAITS = (
    "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
    "AND wait_event_type='Lock' AND wait_event='transactionid'"
)
# The sessions holding a network's lock and the oldest one's transaction age: the hold, in any
# version of the import (its transaction begins just before it takes the lock).
HOLDS = (
    "SELECT count(*),coalesce(max(extract(epoch FROM clock_timestamp()-a.xact_start)),0) "
    "FROM pg_locks l JOIN pg_stat_activity a USING(pid) WHERE l.locktype='advisory' "
    f"AND l.granted AND l.classid={NETWORK_LOCK}::oid AND l.objsubid=2"
)
# Per sample: the sessions waiting on another transaction's rows in INSERT INTO ip_enrichment
# while holding a network's lock, and those waiting on rows without holding one (the shared step).
SPLIT_WAITS = (
    "SELECT count(*) FILTER (WHERE starts_with(a.query,'INSERT INTO ip_enrichment') AND "
    "h.pid IS NOT NULL),count(*) FILTER (WHERE h.pid IS NULL) FROM pg_stat_activity a "
    "LEFT JOIN (SELECT DISTINCT pid FROM pg_locks WHERE locktype='advisory' AND granted "
    f"AND classid={NETWORK_LOCK}::oid AND objsubid=2) h USING(pid) WHERE "
    "a.datname=current_database() AND a.wait_event_type='Lock' AND a.wait_event='transactionid'"
)
HELD, SHARED = re.compile(r"network lock held ([\d.]+)s;"), re.compile(r" shared=([\d.]+)s ")
FIRST_SHARED = 11 << 24 | 1  # public, as RandomIPs' exits


class SharedIPs(RandomIPs):
    """RandomIPs drawing each exit from one pool of `size` addresses every network shares."""

    def __init__(self, config, size):
        super().__init__(config)
        self.size = size

    async def execute(self, target, *, context=None):
        ip = str(ipaddress.ip_address(FIRST_SHARED + self.rng.randrange(self.size)))
        return Outcome(20 + self.rng.random() * 400, ip=ip, status=200, response_body_bytes=8)


def network(index: int) -> str:
    return f"burst-{index:02d}"


def query(database, statement, params=None):
    with connect(database) as conn:
        return conn.execute(statement, params).fetchall()


def make_upload(job: tuple[int, str, int, int]) -> bytes:
    """One pulse run archive of network `index`, as its node uploads it; its exits from the
    pool of `shared` addresses every network shares, if any."""
    from storage_cases import enrichment, measurement

    index, base, requests, shared = job
    exits = (lambda config: SharedIPs(config, shared)) if shared else RandomIPs
    with tempfile.TemporaryDirectory(dir=base) as temporary:
        directory = Path(temporary)
        run = asyncio.run(
            measurement(
                directory, requests=requests, provider=network(index), transport_factory=exits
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


def cpu_times() -> tuple[int, int]:
    """The box's (busy, total) CPU jiffies since boot (Linux; (0, 0) elsewhere)."""
    try:
        fields = [int(n) for n in Path("/proc/stat").read_text().split("\n", 1)[0].split()[1:]]
    except (OSError, ValueError):
        return 0, 0
    idle = sum(fields[3:5])  # idle, iowait
    return sum(fields) - idle, sum(fields)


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


async def sample_waiting(database, stop: asyncio.Event, found: list, rows: list) -> None:
    """Every 0.5 s: the network lock's waiters (found), and (rows) the sessions waiting on
    another transaction's rows with the holders of a network's lock and the oldest's age."""
    while not stop.is_set():
        found.append((await asyncio.to_thread(query, database, WAITING))[0][0])
        waits = (await asyncio.to_thread(query, database, ROW_WAITS))[0][0]
        split = (await asyncio.to_thread(query, database, SPLIT_WAITS))[0]
        rows.append((waits, *(await asyncio.to_thread(query, database, HOLDS))[0], *split))
        try:
            await asyncio.wait_for(stop.wait(), 0.5)
        except TimeoutError:
            pass


def percentile(values: list[float], share: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(share * len(ordered)))], 2)


def slow_imports(lines: list[str]) -> dict:
    """The orchestrator's slow-import lines: how many, their longest hold and shared step (none
    before IMPORT-LOCK-SCOPE-1)."""
    slow = [line for line in lines if "slow import of batch" in line]
    held = [float(m.group(1)) for m in map(HELD.search, slow) if m]
    shared = [float(m.group(1)) for m in map(SHARED.search, slow) if m]
    return {
        "slow_imports": len(slow),
        "slow_held_max_s": max(held, default=None),
        "slow_shared_max_s": max(shared, default=None),
    }


def stages(lines: list[str]) -> dict:
    """Each timing of burst_stages_server's STAGES lines: (p50, p99) in ms, and the count."""
    found = [json.loads(line.split("STAGES ", 1)[1]) for line in lines if "STAGES {" in line]
    names = sorted({name for line in found for name in line})
    timed = {name: [line[name] * 1000 for line in found if name in line] for name in names}
    return {"imports": len(found)} | {
        name: (
            percentile(values, 0.5),
            percentile(values, 0.99),
            round(sum(values) / len(values), 2),
        )
        for name, values in timed.items()
    }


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
    tally, waiting, rows, stop = Tally(), [], [], asyncio.Event()
    before, began, cpu = netstat(), time.monotonic(), cpu_times()
    sampler = asyncio.create_task(sample_waiting(database, stop, waiting, rows))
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
    found = summary(tally, waiting, kernel, time.monotonic() - began)
    busy, total = (b - a for a, b in zip(cpu, cpu_times(), strict=True))
    found["cpu_busy_share"] = round(busy / total, 3) if total else None
    return found | held(rows)


def held(rows: list) -> dict:
    """The row waiters (most, mean), the network lock's holders (mean) and the oldest hold; the
    waiters in INSERT INTO ip_enrichment holding a network's lock and those holding none (most,
    and the samples with any)."""
    n = max(len(rows), 1)
    return {
        "row_waiters_max": max((r[0] for r in rows), default=0),
        "row_waiters_mean": round(sum(r[0] for r in rows) / n, 1),
        "holders_mean": round(sum(r[1] for r in rows) / n, 1),
        "hold_max_s": round(float(max((r[2] for r in rows), default=0)), 1),
        "hold_mean_s": round(float(sum(r[2] for r in rows)) / n, 2),
        "enrichment_waiters_held_max": max((r[3] for r in rows), default=0),
        "enrichment_waiters_held_samples": sum(1 for r in rows if r[3]),
        "shared_waiters_max": max((r[4] for r in rows), default=0),
        "shared_waiters_samples": sum(1 for r in rows if r[4]),
    }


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
    if args.probe:  # LOOP-IO-1: the loop's pauses, thread hops and pool tasks
        argv = [sys.executable, str(ROOT / "tests" / "loop_probe_server.py")]
    if args.stages:  # IMPORT-LOCK-SCOPE-1: every import's timing
        argv = [sys.executable, str(ROOT / "tests" / "burst_stages_server.py")]
    argv += ["orchestrator", "--host", "127.0.0.1", "--port", str(args.port)]
    argv += ["--database-file", str(database), "--tls-cert", str(cert), "--tls-key", str(key)]
    log = (work / "orchestrator.log").open("w")
    server = subprocess.Popen(argv, env=env, stdout=log, stderr=subprocess.STDOUT, cwd=work)
    return server, f"https://127.0.0.1:{args.port}"


async def ready(url: str, server: subprocess.Popen) -> None:
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=context)) as session:
        for _ in range(120):
            if server.poll() is not None:
                raise SystemExit("the orchestrator stopped at start: see orchestrator.log")
            try:
                async with session.get(f"{url}/health") as reply:
                    if reply.status == 200:
                        return
            except aiohttp.ClientError:
                pass
            await asyncio.sleep(0.5)
    raise SystemExit("the orchestrator did not answer /health in 60 s")


def set_per_network(database: Path, limit: int | None) -> None:
    from atlas.orchestrator.control import write_settings

    if limit is not None:
        with connect(database) as conn:
            write_settings(conn, {"results.ingest_per_network": limit})


async def main_async(args) -> None:
    work = Path(tempfile.mkdtemp(prefix="burst-"))
    database = own_database(work)
    set_per_network(database, args.per_network)
    server, url = start_server(args, work, database)
    try:
        await ready(url, server)
        runs = plan(database, args.networks, args.uploads)
        jobs = [(i, str(work), args.requests, args.shared_ips) for i, _, _ in runs]
        with ProcessPoolExecutor(args.makers) as pool:
            bodies = list(pool.map(make_upload, jobs, chunksize=16))
        names = ("label", "uploads", "networks", "spread", "requests", "per_network", "shared_ips")
        head = {n: getattr(args, n) for n in names}
        print(json.dumps(head | {"env": args.env, "server_src": args.server_src}), flush=True)
        result = await burst(args, database, url, runs, bodies)
        print(json.dumps(result, indent=1), flush=True)
    finally:
        server.terminate()
        server.wait(60)
        lines = (work / "orchestrator.log").read_text().splitlines()
        marks = ("listen backlog", "import threads", "upload CPU pool")
        started = [line for line in lines if any(mark in line for mark in marks)]
        print("\n".join(started + lines[-5:]), file=sys.stderr)
        print(json.dumps(slow_imports(lines)), flush=True)
        if args.stages:
            print("STAGES " + json.dumps(stages(lines)), flush=True)
    if args.probe:
        print(json.dumps(probed(lines, result), indent=1), flush=True)


def probed(lines: list[str], result: dict) -> dict:
    """tests/loop_probe_server.py's LOOP-PROBE line, with its counts per upload answered."""
    found = [line.split("LOOP-PROBE ", 1)[1] for line in lines if "LOOP-PROBE " in line]
    if not found:
        return {"probe": "no LOOP-PROBE line in orchestrator.log"}
    probe, answers = json.loads(found[-1]), max(result["answers"], 1)
    hops = sum(probe["executor_calls"].values()) + sum(probe["cpu_pool"]["tasks"].values())
    probe["thread_and_pool_hops_per_upload"] = round(hops / answers, 2)
    probe["loop_fs_calls_per_upload"] = round(
        sum(probe["loop_thread_fs_calls"].values()) / answers, 2
    )
    return {"probe": probe}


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
    parser.add_argument("--per-network", type=int, help="results.ingest_per_network to set")
    parser.add_argument("--probe", action="store_true", help="serve through loop_probe_server")
    parser.add_argument("--shared-ips", type=int, default=0, help="one pool of exits, this size")
    parser.add_argument("--stages", action="store_true", help="log every import's timing")
    asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    main()
