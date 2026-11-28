"""ORCH-MEM-3's soak of the orchestrator's malloc: hourly upload bursts over TLS.

tests/malloc_soak_server.py serves the real app over HTTPS with production's 32 default-executor
threads. Each simulated hour this driver opens a running pulse batch per country with a run for
each of its nodes, measures the runs beforehand (100 requests at random exit IPs, enriched with
the droplet's release), sends every upload at once (a TLS connection each, 503s retried), runs
the job `memory` --trims times (as every 5 minutes between bursts) and reads the server's malloc:
mallinfo2, malloc_info per arena and the resident part of each heap. One JSON line per hour.
--rich gives the DB-IP file records as big as the real file's; --env sets the server's
environment (MALLOC_ARENA_MAX=4). On a disposable server (it makes its own PostgreSQL):
    sh tests/malloc_soak.sh --hours 72 --rich [--env MALLOC_ARENA_MAX=4]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import ssl
import struct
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

import dbip_fakes  # noqa: E402
from dbip_fakes import DE, US, tiny_mmdb  # noqa: E402
from helpers import scratch_database, self_signed  # noqa: E402
from orchestrator_cases import prepare, query  # noqa: E402
from storage_cases import credentials_file, enrichment, measurement  # noqa: E402

from atlas.enrichment import MMDB_ENV  # noqa: E402
from atlas.models import Outcome  # noqa: E402
from atlas.orchestrator.archive import pack  # noqa: E402
from atlas.orchestrator.nodes import issue_token  # noqa: E402
from atlas.providers.credentials import read_credentials  # noqa: E402
from atlas.regions import region_id  # noqa: E402
from atlas.storage import initialize  # noqa: E402

COUNTRIES = ("DE", "FR", "GB", "US", "NL", "ES", "IT", "PL")
DROPLET = "b" * 64
START = datetime(2026, 12, 1, tzinfo=UTC)


LANGS = ("de", "en", "es", "fa", "fr", "ja", "ko", "pt-BR", "ru", "zh-CN")


def names(word: str) -> dict:
    return {lang: f"{word} ({lang})" for lang in LANGS}


def rich(country: str, n: int) -> dict:
    """A DB-IP Location+ISP record as big as the real file's: names in 10 languages."""
    return {
        "city": {"geoname_id": 5368361 + n, "names": names(f"Los Angeles {n}")},
        "continent": {"code": "NA", "geoname_id": 6255149, "names": names("North America")},
        "country": {
            "geoname_id": 6252001 + n,
            "is_in_european_union": False,
            "iso_code": country,
            "names": names(f"Country {country}"),
        },
        "location": {"latitude": 34.0522, "longitude": -118.2437, "time_zone": "America/LA"},
        "postal": {"code": "90001"},
        "subdivisions": [
            {"iso_code": "CA", "names": names("California")},
            {"iso_code": "LA", "names": names("Los Angeles County")},
        ],
        "traits": {
            "autonomous_system_number": 7922 + n,
            "autonomous_system_organization": "Comcast Cable Communications, LLC",
            "connection_type": "Cable/DSL",
            "isp": "Comcast Cable Communications",
            "organization": "Comcast Cable Communications, LLC",
            "user_type": "residential",
        },
    }


def encode(value):
    """dbip_fakes.encode with doubles and booleans, as the real file has."""
    if isinstance(value, bool):
        return bytes([int(value), 14 - 7])
    if isinstance(value, float):
        return bytes([3 << 5 | 8]) + struct.pack(">d", value)
    return _encode(value)


_encode, dbip_fakes.encode = dbip_fakes.encode, encode


class RandomIPs:
    """A transport whose requests exit at random public IPv4 addresses."""

    def __init__(self, config):
        self.rng = random.Random()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def execute(self, target, *, context=None):
        r = self.rng
        ip = f"{r.randint(11, 99)}.{r.randint(0, 255)}.{r.randint(0, 255)}.{r.randint(1, 254)}"
        return Outcome(20 + r.random() * 400, ip=ip, status=200, response_body_bytes=8)


def make_upload(job: tuple[int, str, int]) -> bytes:
    """One node's pulse run archive (provider p<i>), as the node uploads it."""
    index, base, requests = job
    with tempfile.TemporaryDirectory(dir=base) as temporary:
        directory = Path(temporary)
        run = asyncio.run(
            measurement(
                directory, requests=requests, provider=f"p{index}", transport_factory=RandomIPs
            )
        )
        enrichment(run, release=DROPLET)
        return pack(run, directory / "run.tar.gz").read_bytes()


def setup(work: Path, uploads: int) -> tuple[Path, list[dict]]:
    admin = read_credentials(os.environ["PG_TEST_ADMIN_FILE"], "postgres")
    name = scratch_database(admin)
    database = credentials_file(admin, name, work)
    initialize(database)
    prepare(database, COUNTRIES)
    nodes = []
    for i in range(uploads):
        node = issue_token(database, provider=f"p{i}", product="residential", region="fra1")
        nodes.append(node | {"index": i, "country": COUNTRIES[i % len(COUNTRIES)]})
    return database, nodes


def plan_hour(database: Path, nodes: list[dict], hour: int) -> dict[str, int]:
    """A running pulse batch per country for this hour and a running run per node."""
    fra1, slot, now = region_id("fra1"), START + timedelta(hours=hour), datetime.now(UTC)
    batches = {}
    for country in COUNTRIES:
        ((batch_id,),) = query(
            database,
            "INSERT INTO test_batches(kind,country_code,region_id,target_id,scheduled_for,"
            "start_at,started_at,status) VALUES ('pulse',%s,%s,'generic_http',%s,%s,%s,"
            "'running') RETURNING batch_id",
            (country, fra1, slot, now, now),
        )
        batches[country] = batch_id
    rows = query(
        database,
        "SELECT n.node_id,p.product_id,n.provider FROM nodes n JOIN products p "
        "ON p.provider=n.provider AND p.name=n.product",
    )
    product = {provider: (node_id, product_id) for node_id, product_id, provider in rows}
    for node in nodes:
        node_id, product_id = product[f"p{node['index']}"]
        query(
            database,
            "INSERT INTO batch_runs(batch_id,product_id,node_id,status,started_at) "
            "VALUES (%s,%s,%s,'running',now()) RETURNING 1",
            (batches[node["country"]], product_id, node_id),
        )
    return batches


async def upload(session, url, token, body, statuses: Counter) -> float:
    began = time.monotonic()
    for _ in range(60):
        try:
            async with session.post(
                url, data=body, headers={"Authorization": f"Bearer {token}"}
            ) as reply:
                await reply.read()
                statuses[reply.status] += 1
                if reply.status == 200:
                    return time.monotonic() - began
                if reply.status != 503:
                    return -1
        except (aiohttp.ClientError, TimeoutError) as exc:
            statuses[type(exc).__name__] += 1
        await asyncio.sleep(2)
    return -1


async def burst(base_url, nodes, batches, bodies) -> dict:
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    connector = aiohttp.TCPConnector(limit=0, ssl=context, force_close=True)
    statuses: Counter = Counter()
    timeout = aiohttp.ClientTimeout(total=600)
    began = time.monotonic()
    async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
        times = await asyncio.gather(
            *(
                upload(
                    session,
                    f"{base_url}/v1/results?batch_id={batches[node['country']]}",
                    node["token"],
                    body,
                    statuses,
                )
                for node, body in zip(nodes, bodies, strict=True)
            )
        )
    ok = sorted(t for t in times if t >= 0)
    return {
        "burst_s": round(time.monotonic() - began, 1),
        "ok": len(ok),
        "p50_s": round(ok[len(ok) // 2], 2) if ok else None,
        "statuses": {str(k): v for k, v in statuses.items()},
    }


async def control(base_url, method, path):
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=context)) as session:
        async with session.request(method, f"{base_url}{path}") as reply:
            return await reply.json()


def start_server(work, database, port, threads, extra_env, rich_records) -> subprocess.Popen:
    cert, key = self_signed(work, "soak")
    mmdb = work / "dbip.mmdb"
    mmdb.write_bytes(tiny_mmdb(rich("US", 1), rich("DE", 2)) if rich_records else tiny_mmdb(US, DE))
    import maxminddb

    with maxminddb.open_database(str(mmdb)) as reader:
        record = reader.get("8.8.8.8")
    print(json.dumps({"mmdb_record_bytes": len(json.dumps(record)), "mmdb_mode": str(reader)}))
    env = os.environ | {MMDB_ENV: str(mmdb)} | extra_env
    argv = [sys.executable, str(ROOT / "tests" / "malloc_soak_server.py")]
    argv += ["--database-file", str(database)]
    argv += ["--cert", str(cert), "--key", str(key), "--port", str(port)]
    argv += ["--threads", str(threads)]
    server = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, text=True, cwd=ROOT)
    line = server.stdout.readline()
    if "ready" not in line:
        raise SystemExit(f"server did not start: {line!r}")
    return server


async def soak(args) -> None:
    extra_env = dict(item.split("=", 1) for item in args.env)
    work = Path(tempfile.mkdtemp(prefix="soak-"))
    database, nodes = setup(work, args.uploads)
    server = start_server(work, database, args.port, args.threads, extra_env, args.rich)
    base_url = f"https://127.0.0.1:{args.port}"
    names = ("label", "threads", "uploads", "requests", "rich")
    print(json.dumps({n: getattr(args, n) for n in names} | {"env": extra_env}), flush=True)
    print(json.dumps({"hour": -1} | await control(base_url, "GET", "/soak/stats")), flush=True)
    pool = ProcessPoolExecutor(args.makers)
    try:
        for hour in range(args.hours):
            batches = plan_hour(database, nodes, hour)
            jobs = [(n["index"], str(work), args.requests) for n in nodes]
            loop = asyncio.get_running_loop()
            bodies = await loop.run_in_executor(None, list, pool.map(make_upload, jobs))
            result = await burst(base_url, nodes, batches, bodies)
            peak = await control(base_url, "GET", "/soak/stats")
            trims = []
            for _ in range(args.trims):
                await asyncio.sleep(args.gap)
                found = await control(base_url, "POST", "/soak/trim")
                trims.append(found.get("trimmed_mb"))
            after = await control(base_url, "GET", "/soak/stats")
            line = (
                {"hour": hour}
                | result
                | {
                    "peak_anon_mb": peak.get("anon_mb"),
                    "peak_used_mb": peak.get("malloc_used_mb"),
                    "trimmed": trims,
                }
                | after
            )
            print(json.dumps(line), flush=True)
    finally:
        pool.shutdown()
        server.terminate()
        server.wait(30)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--uploads", type=int, default=400)
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--threads", type=int, default=32)
    parser.add_argument("--trims", type=int, default=3)
    parser.add_argument("--gap", type=float, default=5)
    parser.add_argument("--makers", type=int, default=4)
    parser.add_argument("--port", type=int, default=18443)
    parser.add_argument("--label", default="baseline")
    parser.add_argument("--env", action="append", default=[])
    parser.add_argument("--rich", action="store_true", help="DB-IP records as big as the real")
    asyncio.run(soak(parser.parse_args()))


if __name__ == "__main__":
    main()
