"""PROC-OFFLOAD-1: detect runs as a subprocess and a pulse upload's re-enrichment in a process
pool, with the same results as in the orchestrator's own process; the pool's guards (a busy pool,
a hung or dead worker, a batch that fails twice, the stop) never wedge an upload."""

import asyncio
import json
import logging
import multiprocessing
import os
import re
import resource
import sys
import time
from datetime import timedelta

import cpu_pool_cases as cases
import pytest
from aiohttp.test_utils import TestClient, TestServer
from calculated_pulse_cases import T0, pulses
from census_pulse_cases import product
from dbip_fakes import DE, US
from orchestrator_cases import planned_run, query
from test_pulse_enrich import DROPLET, mmdb_file, stored, upload_pulse
from test_storage import enrichment, measurement

from atlas.cli import main
from atlas.detect import set_watermark
from atlas.enrichment import MMDB_ENV, SharedEnricher, Unavailable
from atlas.orchestrator import cpu_pool, jobs
from atlas.orchestrator.app import build_app, use_upload_cpu_pool
from atlas.orchestrator.archive import pack
from atlas.orchestrator.cpu_pool import (
    CPU_POOL_KEY,
    CpuPool,
    PoolBusy,
    PoolFailed,
    use_cpu_pool,
)
from atlas.storage import connect, seed

pytest_plugins = ["test_storage", "orchestrator_cases"]

EVENTS = (
    "SELECT kind,batch_id,product_id,country_code,target_id,region_id,signal,severity,data "
    "FROM test_events ORDER BY batch_id,kind,country_code,data::text"
)


@pytest.fixture
async def pooled(database, db, monkeypatch):
    """Start an orchestrator whose DBIP_MMDB names the file given and whose pulse uploads
    re-enrich in a CPU pool of one worker; its client and pool."""
    clients = []

    async def start(mmdb):
        monkeypatch.setenv(MMDB_ENV, str(mmdb))
        app = build_app(database, with_scheduler=False, db=db)
        pool = use_cpu_pool(app, 1, mmdb)
        clients.append(TestClient(TestServer(app)))
        await clients[-1].start_server()
        return clients[-1], pool

    yield start
    for client in clients:
        await client.close()


@pytest.fixture
def spare():
    """A pool of one worker without a DB-IP file, stopped after the test."""
    pools = []

    def make(workers=1):
        pools.append(CpuPool(workers, None))
        return pools[-1]

    yield make
    for made in pools:
        made.close()


async def test_an_upload_through_the_pool_stores_what_the_thread_stored(
    database, db, pooled, tmp_path
):
    """test_pulse_enrich's first case, with the re-enrichment in the worker process."""
    path, release = mmdb_file(tmp_path / "manager.mmdb", low=DE, high=US)
    client, _ = await pooled(path)
    await upload_pulse(database, db, client, tmp_path)
    assert stored(database) == ([(0, [release])], [(3, 1)])
    ((counts,),) = query(database, "SELECT country_counts FROM run_enrichments")
    assert counts == {"DE": {"requests": 3, "unique_ips": 1}}  # labelled by the manager's file
    assert query(database, "SELECT count(*) FROM alerts") == [(0,)]


async def test_an_unreadable_file_in_the_worker_keeps_the_droplet_s_and_alerts(
    database, db, pooled, tmp_path
):
    client, _ = await pooled(tmp_path / "missing.mmdb")
    batch_id = await upload_pulse(database, db, client, tmp_path)
    assert stored(database) == ([(0, [DROPLET])], [(3, 1)])
    ((kind, data),) = query(database, "SELECT kind,data FROM alerts")
    assert kind == "dbip_unavailable"
    assert data == {"batch_id": batch_id, "error": "FileNotFoundError"}


async def test_a_busy_or_failed_pool_answers_retry_and_a_second_failure_refuses(
    database, db, pooled, tmp_path, caplog
):
    path, _ = mmdb_file(tmp_path / "manager.mmdb")
    client, pool = await pooled(path)
    batch_id, headers = await planned_run(database, db, client)
    query(database, "UPDATE test_batches SET kind='pulse' RETURNING batch_id")
    directory = await measurement(tmp_path / "pulse", requests=3)
    enrichment(directory, release=DROPLET)
    upload = pack(directory, tmp_path / "run.tar.gz").read_bytes()
    failures = [
        PoolBusy("refused after 20 s, 7 waiting"),
        PoolFailed("it died"),
        PoolFailed("it died", True),
    ]

    async def failing(directory, key=None):
        assert key == batch_id
        raise failures.pop(0)

    pool.reenrich = failing
    url = f"/v1/results?batch_id={batch_id}"
    for _ in range(2):  # busy, then the first failure: the node retries
        with caplog.at_level(logging.INFO, logger="atlas.orchestrator.api"):
            reply = await client.post(url, data=upload, headers=headers)
        assert reply.status == 503 and int(reply.headers["Retry-After"]) > 0
        assert (await reply.json()) == {"error": "ingest_busy"}
    busy = [r.getMessage() for r in caplog.records if "pool busy" in r.getMessage()]
    assert busy == [
        f"upload CPU pool busy: batch {batch_id} (fixture) refused after 20 s, 7 waiting"
    ]
    assert query(database, "SELECT status FROM batch_runs") == [("uploading",)]
    reply = await client.post(url, data=upload, headers=headers)
    assert reply.status == 422
    assert await reply.json() == {"error": "ingest_rejected", "reason": "enrichment_failed"}
    ((status, error),) = query(database, "SELECT status,error FROM batch_runs")
    assert (status, error) == ("failed", "enrichment failed twice: it died")
    assert query(database, "SELECT kind FROM alerts") == [("ingest_failed",)]
    assert query(database, "SELECT count(*) FROM test_runs") == [(0,)]


async def test_a_worker_opens_its_file_once_and_reenriches_with_it(monkeypatch, tmp_path, caplog):
    """The worker's side, run here: its memory cap, its reader, the run it re-enriches and its
    start line, a respawn's past the pool's size."""
    caplog.set_level(logging.INFO, logger="atlas.orchestrator.cpu_pool")
    limits = []
    monkeypatch.setattr(resource, "setrlimit", lambda kind, value: limits.append((kind, value)))
    monkeypatch.setattr(cpu_pool, "_enricher", None)
    path, release = mmdb_file(tmp_path / "manager.mmdb")
    directory = await measurement(tmp_path / "run", requests=3)
    enrichment(directory, release=DROPLET)
    started = multiprocessing.get_context("spawn").Value("i", 0)
    cpu_pool._start_worker(str(path), 1, started)
    ((kind, (soft, hard)),) = limits
    assert kind == resource.RLIMIT_DATA and soft <= cpu_pool.DATA_MAX
    assert cpu_pool._reenrich(str(directory))["release"]["sha256"] == release
    cpu_pool._start_worker(str(tmp_path / "missing.mmdb"), 1, started)  # no error at the start
    with pytest.raises(Unavailable):  # ... but at each run, as before
        cpu_pool._reenrich(str(directory))
    cpu_pool._start_worker(None)
    with pytest.raises(Unavailable):
        cpu_pool._reenrich(str(directory))
    cpu_pool._ready()
    pid = os.getpid()
    assert [r.getMessage() for r in caplog.records] == [
        f"upload CPU worker start: pid {pid} of 1 workers, DB-IP opened",
        f"upload CPU worker respawn: pid {pid} of 1 workers, DB-IP not opened",
        f"upload CPU worker start: pid {pid} of 0 workers, DB-IP not opened",
    ]


async def test_serve_starts_the_pool_with_a_db_ip_file_only(database, db, monkeypatch, tmp_path):
    monkeypatch.setattr(cpu_pool, "memory_max", lambda: (1 << 40, "test"))  # rule: its own test
    monkeypatch.delenv(MMDB_ENV, raising=False)
    monkeypatch.delenv(cpu_pool.WORKERS_ENV, raising=False)
    app = build_app(database, with_scheduler=False, db=db)
    use_upload_cpu_pool(app)
    assert CPU_POOL_KEY not in app
    monkeypatch.setenv(MMDB_ENV, str(tmp_path / "manager.mmdb"))
    for value, workers in (("3", 3), (None, cpu_pool.default_workers())):
        if value is not None:
            monkeypatch.setenv(cpu_pool.WORKERS_ENV, value)
        else:
            monkeypatch.delenv(cpu_pool.WORKERS_ENV)
        app = build_app(database, with_scheduler=False, db=db)
        use_upload_cpu_pool(app)
        assert app[CPU_POOL_KEY].workers == workers
        assert app[CPU_POOL_KEY].mmdb == str(tmp_path / "manager.mmdb")
        app[CPU_POOL_KEY].close()
    assert cpu_pool.default_workers() >= 2


async def test_zero_workers_turns_the_pool_off_and_reenriches_on_a_thread(
    database, db, monkeypatch, tmp_path, caplog
):
    """CPU-POOL-OFF-1: ATLAS_UPLOAD_CPU_WORKERS=0 starts no pool; the upload re-enriches in
    this process (asyncio.to_thread), as without a pool, and the start says the pool is off."""
    path, release = mmdb_file(tmp_path / "manager.mmdb", low=DE, high=US)
    monkeypatch.setenv(MMDB_ENV, str(path))
    monkeypatch.setenv(cpu_pool.WORKERS_ENV, "0")
    calls = []
    reenrich = SharedEnricher.reenrich
    monkeypatch.setattr(
        SharedEnricher, "reenrich", lambda self, d: calls.append(d) or reenrich(self, d)
    )
    app = build_app(database, with_scheduler=False, db=db)
    with caplog.at_level(logging.INFO, logger="atlas.orchestrator.app"):
        use_upload_cpu_pool(app)
    assert CPU_POOL_KEY not in app
    assert "upload CPU pool off (ATLAS_UPLOAD_CPU_WORKERS=0)" in caplog.text
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        await upload_pulse(database, db, client, tmp_path)
    finally:
        await client.close()
    assert len(calls) == 1  # in this process: a pool would run it in its worker
    assert stored(database) == ([(0, [release])], [(3, 1)])
    for bad in ("-1", "two"):
        monkeypatch.setenv(cpu_pool.WORKERS_ENV, bad)
        with pytest.raises(ValueError, match="ATLAS_UPLOAD_CPU_WORKERS"):
            use_upload_cpu_pool(build_app(database, with_scheduler=False, db=db))


async def test_a_run_s_own_errors_come_back_as_they_are(spare):
    workers = spare()
    with pytest.raises(ValueError, match="refused by the run"):
        await workers.call(1, cases.refuse)
    with pytest.raises(TimeoutError, match="the run's own"):
        await workers.call(1, cases.own_timeout)
    assert workers._failed == {}  # neither is the pool's failure
    assert await workers.call(1, cases.sleep, 0) == 0


async def test_a_hung_run_is_killed_and_its_batch_refused_the_second_time(spare, monkeypatch):
    workers = spare()
    first = await workers.call(None, cases.pid)  # spawned outside the short limit
    monkeypatch.setattr(cpu_pool, "RUN_TIMEOUT_S", 2.0)
    with pytest.raises(PoolFailed) as hung:
        await workers.call(7, cases.sleep, 60)
    assert not hung.value.repeated
    monkeypatch.setattr(cpu_pool, "RUN_TIMEOUT_S", 600.0)
    assert await workers.call(None, cases.pid) != first  # a new worker
    monkeypatch.setattr(cpu_pool, "RUN_TIMEOUT_S", 2.0)
    with pytest.raises(PoolFailed) as again:
        await workers.call(7, cases.sleep, 60)
    assert again.value.repeated
    monkeypatch.setattr(cpu_pool, "FORGET_S", 0.0)  # two hours later it is forgotten
    with pytest.raises(PoolFailed) as later:
        await workers.call(7, cases.sleep, 60)
    assert not later.value.repeated


async def test_a_dead_worker_is_replaced_and_its_batch_refused_the_second_time(spare):
    workers = spare()
    with pytest.raises(PoolFailed) as died:
        await workers.call(8, cases.die)
    assert not died.value.repeated
    assert await workers.call(9, cases.sleep, 0) == 0  # new workers serve the next upload
    with pytest.raises(PoolFailed) as again:
        await workers.call(8, cases.die)
    assert again.value.repeated


async def test_a_run_stopped_for_another_run_s_timeout_is_not_its_failure(spare, monkeypatch):
    workers = spare(2)
    await asyncio.gather(*(workers.call(None, cases.sleep, 0.5) for _ in range(2)))  # 2 spawned
    monkeypatch.setattr(cpu_pool, "RUN_TIMEOUT_S", 3.0)
    hung = asyncio.ensure_future(workers.call(1, cases.sleep, 60))
    await asyncio.sleep(1.5)
    with pytest.raises(PoolFailed, match="stopped for another run") as bystander:
        await workers.call(2, cases.sleep, 10)  # killed with the hung run's workers
    assert not bystander.value.repeated
    with pytest.raises(PoolFailed, match="ran over"):
        await hung
    assert set(workers._failed) == {1}


async def test_a_call_waits_for_a_worker_at_most_the_queue_wait(spare, monkeypatch, caplog):
    """... and the minute's stats line counts it (CPU-POOL-LOG-1)."""
    caplog.set_level(logging.INFO, logger="atlas.orchestrator.cpu_pool")
    workers = spare()
    monkeypatch.setattr(cpu_pool, "QUEUE_WAIT_S", 0.2)
    running = asyncio.ensure_future(workers.call(None, cases.sleep, 3))
    await asyncio.sleep(0.05)
    with pytest.raises(PoolBusy) as busy:
        await workers.call(None, cases.pid)
    assert str(busy.value) == "refused after 0.2 s, 1 waiting"  # this call too
    assert await running == 3
    assert workers._failed == {}
    with pytest.raises(PoolFailed):
        await workers.call(None, cases.die)
    caplog.clear()
    workers.report()
    workers.report()  # a minute without work logs nothing
    ((line,),) = [[r.getMessage() for r in caplog.records]]
    assert re.fullmatch(
        r"upload CPU pool, last minute: 2 runs, mean \d\.\d\d s, max [3-9]\.\d\d s, max 1 waiting, "
        r"wait max \d\.\d\d s, p95 \d\.\d\d s, 1 refused busy, [01] respawns, 1 failed "
        r"\(died, timed out or out of memory\)",
        line,
    )


async def test_close_stops_a_running_worker_after_the_grace(monkeypatch):
    monkeypatch.setattr(cpu_pool, "STOP_GRACE_S", 0.5)
    workers = CpuPool(1, None)
    await workers.call(None, cases.pid)
    running = asyncio.ensure_future(workers.call(None, cases.sleep, 60))
    await asyncio.sleep(0.3)
    began = time.monotonic()
    await asyncio.to_thread(workers.close)
    assert time.monotonic() - began < 5
    with pytest.raises(PoolFailed):
        await running
    with pytest.raises(PoolFailed, match="stopped"):  # no more calls: the uploads answer 503
        await workers.call(None, cases.pid)


def _pulses_to_judge(database):
    """Pulses of both targets in DE, healthy then failing, after the detection watermark; DE
    counts for the network (a daily test's verdict with 40 unique IPs, as the shipped
    methodology's rule wants in the subprocess too)."""
    seed(database)
    with connect(database) as conn:
        alpha = product(conn)
        for target in ("generic_http", "generic_https"):
            pulses(conn, alpha, [95] * 6 + [0, 0, 0], target=target)
        conn.execute(
            "INSERT INTO country_verdicts(product_id,country_code,decided_at,run_key,unique_ips) "
            "VALUES (%s,'DE',%s,-1,40)",
            (alpha, T0 - timedelta(hours=1)),
        )
        set_watermark(conn.cursor(), T0 - timedelta(minutes=1), T0)


@pytest.mark.country_verdicts
async def test_detect_through_the_subprocess_writes_what_the_call_wrote(
    databases, database_template, capsys
):
    child, inline = databases(template=database_template), databases(template=database_template)
    for name in (child, inline):
        _pulses_to_judge(name)
    result = await jobs.detect(child)
    capsys.readouterr()
    assert main(["detect", "--database-file", str(inline)]) == 0  # the command, in this process
    printed = json.loads(capsys.readouterr().out)
    assert printed["events"] > 0
    assert result == printed
    assert query(child, EVENTS) == query(inline, EVENTS)
    assert await jobs.detect(child) == {"events": 0}  # the watermark moved


async def test_a_failing_detect_subprocess_fails_the_job(database, monkeypatch, caplog):
    def command(code):
        monkeypatch.setattr(jobs, "atlas_command", lambda: [sys.executable, "-c", code])

    command("import sys; sys.stderr.write('first\\nboom\\n'); sys.exit(2)")
    with caplog.at_level(logging.INFO, logger="atlas.orchestrator.jobs"):
        with pytest.raises(jobs.DetectFailed, match="^exit 2: boom$"):
            await jobs.detect(database)
        command("print('no json')")
        with pytest.raises(jobs.DetectFailed, match="without the JSON"):
            await jobs.detect(database)
        command("import time; time.sleep(60)")
        began = time.monotonic()
        with pytest.raises(jobs.DetectFailed, match="timed out after 0.5 s"):
            await jobs.detect(database, 0.5)
        assert time.monotonic() - began < 10
    assert caplog.text.count("detect ran") == 3
    command(f"print({json.dumps(json.dumps({'events': 2}))})")
    assert await jobs.detect(database) == {"events": 2}
