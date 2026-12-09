"""LOOP-IO-1: with the upload CPU pool and ATLAS_UPLOAD_PREP_POOL=1, a small census or pulse
upload is received in memory and prepared (written, hashed, extracted, checked, re-enriched) by one
pool task; a larger one is streamed to disk as before and prepared by one pool task. With the
switch at 0 (the default) the pool only re-enriches, as before, and without the pool the thread
path is unchanged. Every path makes and removes its temporary folder off the event loop."""

import asyncio
import logging
import shutil
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer
from dbip_fakes import DE, US
from orchestrator_cases import planned_run, query, set_setting
from test_pulse_enrich import mmdb_file, stored, upload_pulse
from test_storage import measurement
from test_upload_expect import full

from atlas.browser.contracts import ERROR_CHECKSUM_MISMATCH, HEADER_SHA256
from atlas.enrichment import MMDB_ENV
from atlas.orchestrator import api, cpu_pool, upload_prep
from atlas.orchestrator.app import build_app, prep_pool, use_upload_cpu_pool
from atlas.orchestrator.archive import pack
from atlas.orchestrator.cpu_pool import PoolFailed, use_cpu_pool

pytest_plugins = ["test_storage", "orchestrator_cases"]
# The functions the upload path without the pool runs on threads (the folder, each chunk, the
# extraction and checks, the re-enrichment); the pool path runs none of them.
THREAD_PATH = {"mkdtemp", "open", "_write", "close", "prepare", "reenrich"}


@pytest.fixture
async def served(database, db, monkeypatch):
    """Start an orchestrator whose DBIP_MMDB names the file given, with a CPU pool of one worker
    that prepares whole uploads (pool=False: none; prepares=False: the switch at 0); its client
    and the pool calls it made (function name, args). `swaps` maps a pool function's name to the
    functions run in the worker in its place, one per call, then the real one again."""
    clients = []

    async def start(mmdb, pool=True, prepares=True, swaps=None):
        monkeypatch.setenv(MMDB_ENV, str(mmdb))
        app = build_app(database, with_scheduler=False, db=db)
        calls = []
        if pool:
            workers = use_cpu_pool(app, 1, mmdb, prepares)
            real = workers.call

            async def counted(key, function, *args):
                calls.append((function.__name__, args))
                instead = (swaps or {}).get(function.__name__)
                return await real(key, instead.pop(0) if instead else function, *args)

            workers.call = counted
        clients.append(TestClient(TestServer(app)))
        await clients[-1].start_server()
        return clients[-1], calls

    yield start
    for client in clients:
        await client.close()


@pytest.fixture
def receives(monkeypatch):
    """The bodies streamed to disk (api._receive) and read in memory (api._read)."""
    seen = {"streamed": 0, "read": 0}
    receive, read = api._receive, api._read

    async def streamed(*args):
        seen["streamed"] += 1
        return await receive(*args)

    async def in_memory(*args):
        seen["read"] += 1
        return await read(*args)

    monkeypatch.setattr(api, "_receive", streamed)
    monkeypatch.setattr(api, "_read", in_memory)
    return seen


@pytest.fixture
def hops(monkeypatch):
    """The names of the functions the upload ran with asyncio.to_thread."""
    names, to_thread = [], asyncio.to_thread

    def recorded(function, *args, **kwargs):
        names.append(getattr(function, "__name__", repr(function)))
        return to_thread(function, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", recorded)
    return names


async def census_upload(database, db, client, tmp_path):
    """The fixture node's running census run; its url, headers and archive."""
    batch_id, headers = await planned_run(database, db, client)
    directory = await measurement(tmp_path / "run", requests=3)
    body = pack(directory, tmp_path / "run.tar.gz").read_bytes()
    return f"/v1/results?batch_id={batch_id}", headers, body


async def test_a_small_pulse_upload_is_one_pool_task_and_stores_what_the_thread_stored(
    database, db, served, tmp_path, receives, hops
):
    path, release = mmdb_file(tmp_path / "manager.mmdb", low=DE, high=US)
    client, calls = await served(path)
    await upload_pulse(database, db, client, tmp_path)
    assert stored(database) == ([(0, [release])], [(3, 1)])  # test_pulse_enrich's thread case
    ((counts,),) = query(database, "SELECT country_counts FROM run_enrichments")
    assert counts == {"DE": {"requests": 3, "unique_ips": 1}}
    ((name, (job,)),) = calls  # one task: the retry is acknowledged before any work
    assert name == "_prepare" and job.body is not None and job.enrich
    assert receives == {"streamed": 0, "read": 1}
    assert "rmtree" in hops and not set(hops) & THREAD_PATH  # (the run built here: "finish")
    assert query(database, "SELECT count(*) FROM alerts") == [(0,)]


async def test_a_large_upload_is_streamed_then_prepared_in_one_pool_task(
    database, db, served, tmp_path, receives, monkeypatch
):
    monkeypatch.setattr(upload_prep, "SMALL_UPLOAD", 64)
    path, release = mmdb_file(tmp_path / "manager.mmdb", low=DE, high=US)
    client, calls = await served(path)
    await upload_pulse(database, db, client, tmp_path)
    assert stored(database) == ([(0, [release])], [(3, 1)])
    ((name, (job,)),) = calls
    assert name == "_prepare" and job.body is None and job.enrich
    assert receives == {"streamed": 1, "read": 0}


async def test_without_the_pool_the_thread_path_is_unchanged(
    database, db, served, tmp_path, receives, hops
):
    path, release = mmdb_file(tmp_path / "manager.mmdb", low=DE, high=US)
    client, calls = await served(path, pool=False)
    await upload_pulse(database, db, client, tmp_path)
    assert stored(database) == ([(0, [release])], [(3, 1)])
    assert calls == [] and receives == {"streamed": 1, "read": 0}
    assert THREAD_PATH | {"rmtree"} <= set(hops)  # extraction, then enrichment, on threads


async def test_with_the_switch_at_0_the_pool_only_reenriches_as_before(
    database, db, served, tmp_path, receives, hops
):
    path, release = mmdb_file(tmp_path / "manager.mmdb", low=DE, high=US)
    client, calls = await served(path, prepares=False)
    await upload_pulse(database, db, client, tmp_path)
    assert stored(database) == ([(0, [release])], [(3, 1)])
    ((name, _),) = calls  # the re-enrichment alone, in the worker
    assert name == "_reenrich" and receives == {"streamed": 1, "read": 0}
    assert THREAD_PATH - {"reenrich"} | {"rmtree"} <= set(hops) and "reenrich" not in hops


async def test_the_switch_is_read_at_start_and_named_in_the_log(
    database, db, monkeypatch, tmp_path, caplog
):
    monkeypatch.delenv(cpu_pool.PREP_ENV, raising=False)
    assert prep_pool() is False
    for value, wanted in (("0", False), ("1", True), (" 1 ", True)):
        monkeypatch.setenv(cpu_pool.PREP_ENV, value)
        assert prep_pool() is wanted
    for bad in ("2", "on", "-1"):
        monkeypatch.setenv(cpu_pool.PREP_ENV, bad)
        with pytest.raises(ValueError, match="ATLAS_UPLOAD_PREP_POOL must be 0 or 1"):
            prep_pool()
    monkeypatch.setenv(MMDB_ENV, str(tmp_path / "manager.mmdb"))
    monkeypatch.setenv(cpu_pool.WORKERS_ENV, "1")
    monkeypatch.setenv(cpu_pool.PREP_ENV, "1")
    monkeypatch.setattr(cpu_pool, "memory_max", lambda: (1 << 40, "test"))  # rule: its own test
    app = build_app(database, with_scheduler=False, db=db)
    with caplog.at_level(logging.INFO, logger="atlas.orchestrator.cpu_pool"):
        use_upload_cpu_pool(app)
    try:
        assert cpu_pool.preparing(app) is app[cpu_pool.CPU_POOL_KEY]
        assert "whole uploads prepared there: on (ATLAS_UPLOAD_PREP_POOL)" in caplog.text
    finally:
        app[cpu_pool.CPU_POOL_KEY].close()


async def test_a_small_census_upload_goes_through_the_pool_and_is_imported(
    database, db, served, tmp_path, receives
):
    path, _ = mmdb_file(tmp_path / "manager.mmdb")
    client, calls = await served(path)
    url, headers, body = await census_upload(database, db, client, tmp_path)
    reply = await client.post(url, data=body, headers=headers)
    assert reply.status == 200, await reply.text()
    assert (await reply.json())["imported"]
    ((name, (job,)),) = calls
    assert name == "_prepare" and job.body == body and not job.enrich
    assert query(database, "SELECT status FROM batch_runs") == [("done",)]


async def test_a_census_upload_whose_preparation_fails_twice_is_refused_by_its_name(
    database, db, served, tmp_path
):
    """The node's answers are a pulse upload's (Question A); only the run's error differs."""
    path, _ = mmdb_file(tmp_path / "manager.mmdb")
    client, _ = await served(path)
    url, headers, body = await census_upload(database, db, client, tmp_path)
    failures = [PoolFailed("it died"), PoolFailed("it died", True)]

    async def failing(job, key=None):
        raise failures.pop(0)

    client.server.app[api.cpu_pool.CPU_POOL_KEY].prepare = failing
    reply = await client.post(url, data=body, headers=headers)
    assert reply.status == 503 and (await reply.json()) == {"error": "ingest_busy"}
    reply = await client.post(url, data=body, headers=headers)
    assert reply.status == 422
    assert await reply.json() == {"error": "ingest_rejected", "reason": "enrichment_failed"}
    ((status, error),) = query(database, "SELECT status,error FROM batch_runs")
    assert (status, error) == ("failed", "upload preparation failed twice: it died")


async def test_a_small_body_that_is_not_the_sent_sha256_is_400_before_any_extraction(
    database, db, served, tmp_path
):
    path, _ = mmdb_file(tmp_path / "manager.mmdb")
    client, calls = await served(path)
    url, headers, body = await census_upload(database, db, client, tmp_path)
    reply = await client.post(url, data=body, headers=headers | {HEADER_SHA256: "0" * 64})
    assert reply.status == 400
    assert (await reply.json()) == {"error": ERROR_CHECKSUM_MISMATCH}
    assert len(calls) == 1
    assert query(database, "SELECT status FROM batch_runs") == [("uploading",)]  # not failed
    assert query(database, "SELECT count(*) FROM alerts") == [(0,)]
    reply = await client.post(url, data=body, headers=headers)  # the node's next try
    assert reply.status == 200, await reply.text()


async def test_a_small_upload_refused_past_the_admission_wait_is_never_read(
    database, db, served, tmp_path, receives
):
    """Condition 1: the small path keeps the admission order, the body read after 100 Continue."""
    path, _ = mmdb_file(tmp_path / "manager.mmdb")
    client, calls = await served(path)
    url, headers, body = await census_upload(database, db, client, tmp_path)
    await set_setting(db, "results.ingest_per_network", 1)
    await set_setting(db, "results.ingest_admission_seconds", 0)
    async with full(client.server.app):
        reply = await client.post(url, data=body, headers=headers, expect100=True)
        assert reply.status == 503 and (await reply.json())["error"] == "ingest_busy"
    assert receives == {"streamed": 0, "read": 0} and calls == []
    await set_setting(db, "results.ingest_admission_seconds", 20)
    reply = await client.post(url, data=body, headers=headers, expect100=True)
    assert reply.status == 200, await reply.text()
    assert receives == {"streamed": 0, "read": 1}


async def probe(stop: asyncio.Event, gaps: list[float]) -> None:
    while not stop.is_set():
        began = time.perf_counter()
        await asyncio.sleep(0.01)
        gaps.append(time.perf_counter() - began - 0.01)


@pytest.mark.serial  # measures time
async def test_a_slow_folder_removal_never_pauses_the_loop(
    database, db, served, tmp_path, monkeypatch
):
    path, _ = mmdb_file(tmp_path / "manager.mmdb")
    client, _ = await served(path)
    url, headers, body = await census_upload(database, db, client, tmp_path)
    removed, rmtree = [], shutil.rmtree

    def slow(folder, **options):
        time.sleep(2)
        removed.append(folder)
        rmtree(folder, **options)

    monkeypatch.setattr(shutil, "rmtree", slow)
    stop, gaps = asyncio.Event(), []
    watcher = asyncio.ensure_future(probe(stop, gaps))
    began = time.monotonic()
    reply = await client.post(url, data=body, headers=headers)
    took = time.monotonic() - began
    stop.set()
    await watcher
    assert reply.status == 200, await reply.text()
    assert len(removed) == 1 and not removed[0].exists() and took >= 2
    assert max(gaps) < 0.1, max(gaps)


async def test_a_failed_removal_logs_one_warning_and_changes_no_answer(
    database, db, served, tmp_path, monkeypatch, caplog
):
    path, _ = mmdb_file(tmp_path / "manager.mmdb")
    client, _ = await served(path)
    url, headers, body = await census_upload(database, db, client, tmp_path)
    rmtree = shutil.rmtree

    def refused(folder, onexc):
        for name in ("run", "run.tar.gz"):
            onexc(None, str(folder / name), PermissionError(13, "denied"))
        rmtree(folder)

    monkeypatch.setattr(shutil, "rmtree", refused)
    with caplog.at_level(logging.WARNING, logger="atlas.orchestrator.upload_prep"):
        reply = await client.post(url, data=body, headers=headers)
    assert reply.status == 200, await reply.text()
    (line,) = [r.getMessage() for r in caplog.records if "not removed" in r.getMessage()]
    assert "2 failures, the first" in line and line.endswith("[Errno 13] denied")


async def test_a_folder_its_pool_task_never_made_is_no_warning(caplog, tmp_path, monkeypatch):
    monkeypatch.setattr(upload_prep.tempfile, "tempdir", str(tmp_path))
    with caplog.at_level(logging.WARNING, logger="atlas.orchestrator.upload_prep"):
        async with upload_prep.temporary_folder("atlas-upload-", make=False) as folder:
            assert folder.parent == tmp_path and not folder.exists()
        async with upload_prep.temporary_folder("atlas-upload-") as made:
            (made / "file").write_text("x")
    assert not made.exists() and caplog.records == []


def test_prepare_refuses_what_the_upload_refused_before(tmp_path):
    """The worker's side, run here: a body that is no archive raises the archive's error (400
    and a failed run in the upload), and a pulse run without a DB-IP file comes back as the
    outcome pulse_enrich.report alerts."""
    node, run = {"provider": "fixture", "product": "residential"}, {"target_id": "x"}
    job = upload_prep.Job(str(tmp_path / "a"), b"not gzip", None, (1 << 20, 10), node, run, True)
    with pytest.raises(upload_prep.ArchiveError):
        upload_prep.prepare(job)
    assert upload_prep.reenrich(None, tmp_path) == ("unavailable", "no DB-IP file")
    digests = upload_prep.digests(b"abc")
    assert digests["bytes"] == 3 and digests["sha256"].startswith("ba7816bf")


async def test_report_logs_and_alerts_as_enrich_did(database, db, caplog):
    with caplog.at_level(logging.WARNING, logger="atlas.orchestrator.pulse_enrich"):
        await api.pulse_enrich.report(db, 5, None)
        await api.pulse_enrich.report(db, 5, ("failed", "KeyError"))
        await api.pulse_enrich.report(db, 6, ("unavailable", "FileNotFoundError"))
    assert [r.getMessage() for r in caplog.records] == [
        "batch 5 not enriched here (KeyError)",
        "DB-IP file unavailable (FileNotFoundError): batch 6 keeps its node's",
    ]
    ((kind, data),) = query(database, "SELECT kind,data FROM alerts")
    assert (kind, data) == ("dbip_unavailable", {"batch_id": 6, "error": "FileNotFoundError"})
