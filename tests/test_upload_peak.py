"""UPLOAD-PEAK-2: hour-start uploads never let a few networks' queues block every import.

4 Dec 2026, 00:05: hundreds of one network's runs uploaded within minutes, each waiting on an
import thread for its network's lock; a few busy networks took every thread, everything else
waited past the nodes' 60-s read timeout, and the listen queue (backlog 128) overflowed 2,972
times. Now at most `results.ingest_per_network` imports of a network are on the import threads
at once, the others waiting in the event loop; the imports have threads of their own; every
503 ingest_busy carries a jittered Retry-After; the ports listen with a bigger backlog. Only
the jitter is on by default: the rest keeps the behaviour before until its setting is set
(staging first, then production through drop-ins), so a deploy of main changes nothing else.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from datetime import UTC, datetime

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from orchestrator_cases import bearer, prepare, query, set_setting
from test_storage import measurement

from atlas import storage
from atlas.orchestrator import admission, batches
from atlas.orchestrator import app as app_module
from atlas.orchestrator.admission import Admission, Busy
from atlas.orchestrator.api import ADMISSION_KEY, INGEST_EXECUTOR_KEY
from atlas.orchestrator.app import (
    build_app,
    capped_ingest_threads,
    env_number,
    ingest_threads,
    serve,
    start_sites,
    use_ingest_threads,
)
from atlas.orchestrator.archive import pack
from atlas.orchestrator.nodes import issue_token

pytest_plugins = ["test_storage", "orchestrator_cases"]

NETWORKS = ("fixture", "other")


async def two_networks(database, db, client, tmp_path):
    """A census batch for DE with a running run of each network's node; per network, a coroutine
    function that uploads its run."""
    now = datetime.now(UTC)
    prepare(database, ("DE",), DE=now.time())
    tokens = {
        network: issue_token(database, provider=network, product="residential", region="fra1")
        for network in NETWORKS
    }
    await batches.census_plan(db, now)
    batch_id = query(database, "SELECT batch_id FROM test_batches")[0][0]
    sends = {}
    for network, node in tokens.items():
        headers = bearer(node["token"])
        await client.get("/v1/work", headers=headers)
        directory = await measurement(tmp_path / network, requests=3, provider=network)
        body = pack(directory, tmp_path / f"{network}.tar.gz").read_bytes()
        sends[network] = _sender(client, batch_id, body, headers)
    return sends


def _sender(client, batch_id, body, headers):
    async def send():
        return await client.post(f"/v1/results?batch_id={batch_id}", data=body, headers=headers)

    return send


@pytest.fixture
async def dedicated(database, db):
    """The test client's app, with the imports on 4 threads of their own."""
    app = build_app(database, with_scheduler=False, db=db)
    use_ingest_threads(app, 4)
    test_client = TestClient(TestServer(app))
    await test_client.start_server()
    yield test_client
    await test_client.close()


def threads_of(monkeypatch):
    """The names of the threads storage.ingest runs on from now on."""
    names, ingest = [], storage.ingest

    def recorded(*args, **kwargs):
        names.append(threading.current_thread().name)
        return ingest(*args, **kwargs)

    monkeypatch.setattr(storage, "ingest", recorded)
    return names


@contextlib.asynccontextmanager
async def running(app, network, count):
    """`count` imports of `network` running, as far as the admission knows."""
    async with contextlib.AsyncExitStack() as stack:
        for _ in range(count):
            await stack.enter_async_context(app[ADMISSION_KEY].slot(network, count, 1))
        yield


async def test_a_third_upload_of_one_network_waits_while_another_network_s_goes_through(
    database, db, client, tmp_path
):
    sends = await two_networks(database, db, client, tmp_path)
    await set_setting(db, "results.ingest_per_network", 2)
    app = client.server.app
    async with running(app, "fixture", 2):
        third = asyncio.create_task(sends["fixture"]())
        other = await asyncio.wait_for(sends["other"](), 30)
        assert other.status == 200, await other.text()
        assert not third.done() and app[ADMISSION_KEY].waiting == 1
    reply = await asyncio.wait_for(third, 30)
    assert reply.status == 200, await reply.text()
    assert (await reply.json())["imported"]
    assert app[ADMISSION_KEY].waiting == 0 and app[ADMISSION_KEY].running("fixture") == 0


async def test_an_upload_past_its_admission_wait_is_503_with_a_jittered_retry_after(
    database, db, client, tmp_path
):
    sends = await two_networks(database, db, client, tmp_path)
    await set_setting(db, "results.ingest_per_network", 2)
    await set_setting(db, "results.ingest_admission_seconds", 0.2)
    async with running(client.server.app, "fixture", 2):
        reply = await asyncio.wait_for(sends["fixture"](), 30)
    assert reply.status == 503 and (await reply.json())["error"] == "ingest_busy"
    assert 22 <= int(reply.headers["Retry-After"]) <= 53
    assert query(database, "SELECT count(*) FROM test_runs") == [(0,)]
    assert ("uploading", None) in query(database, "SELECT status,error FROM batch_runs")
    reply = await sends["fixture"]()  # its retry, with a slot free, is imported
    assert reply.status == 200, await reply.text()


async def test_the_import_runs_on_the_dedicated_threads_when_set(
    database, db, dedicated, tmp_path, monkeypatch
):
    sends = await two_networks(database, db, dedicated, tmp_path)
    threads = threads_of(monkeypatch)
    reply = await sends["other"]()
    assert reply.status == 200, await reply.text()
    assert len(threads) == 1 and threads[0].startswith("atlas-ingest")


async def test_by_default_uploads_import_as_before(database, db, client, tmp_path, monkeypatch):
    """No per-network limit (an upload of a network with imports running goes straight in, the
    admission untouched) and the import on asyncio's default executor."""
    sends = await two_networks(database, db, client, tmp_path)
    app, threads = client.server.app, threads_of(monkeypatch)
    assert INGEST_EXECUTOR_KEY not in app
    async with running(app, "fixture", 2):
        reply = await asyncio.wait_for(sends["fixture"](), 30)
        assert reply.status == 200, await reply.text()
        assert app[ADMISSION_KEY].running("fixture") == 2 and app[ADMISSION_KEY].waiting == 0
    assert len(threads) == 1 and threads[0].startswith("asyncio")


async def test_networks_never_wait_for_each_other_and_a_freed_slot_goes_to_a_waiter():
    found = Admission()
    async with found.slot("a", 1, 1):
        async with found.slot("b", 1, 0.01):  # another network: admitted at once
            assert found.running("b") == 1
        waiter = asyncio.create_task(_enter(found, "a", 5))
        await asyncio.sleep(0.05)
        assert not waiter.done() and found.waiting == 1
    assert await asyncio.wait_for(waiter, 5) == 1
    with pytest.raises(Busy):
        async with found.slot("a", 0, 0.01):
            pass
    assert found.waiting == 0 and found.running("a") == 0


async def _enter(found, network, wait):
    async with found.slot(network, 1, wait):
        return found.running(network)


async def test_a_cancelled_waiter_or_import_keeps_no_slot():
    found = Admission()
    async with found.slot("a", 1, 1):
        waiter = asyncio.create_task(_enter(found, "a", 5))
        await asyncio.sleep(0.01)
        waiter.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiter
    holder = asyncio.create_task(_enter(found, "a", 5))
    assert await holder == 1
    assert found.running("a") == 0 and found.waiting == 0


@pytest.mark.parametrize(("factor", "seconds"), [(0.75, 22), (1.0, 30), (1.75, 52)])
def test_retry_after_is_30_seconds_times_a_factor_from_0_75_to_1_75(monkeypatch, factor, seconds):
    monkeypatch.setattr(admission.random, "uniform", lambda low, high: factor)
    assert admission.retry_after() == seconds
    monkeypatch.undo()
    assert {22 <= admission.retry_after() <= 53 for _ in range(200)} == {True}


def test_the_app_imports_on_an_executor_of_its_own_only_when_set(database):
    app = build_app(database, with_scheduler=False)
    assert INGEST_EXECUTOR_KEY not in app
    use_ingest_threads(app, 48)
    executor = app[INGEST_EXECUTOR_KEY]
    use_ingest_threads(app, 12)
    assert app[INGEST_EXECUTOR_KEY] is not executor and app[INGEST_EXECUTOR_KEY]._max_workers == 12
    app[INGEST_EXECUTOR_KEY].shutdown()


@pytest.mark.parametrize(
    ("role_limit", "threads"), [(None, 48), (-1, 48), (100, 48), (40, 32), (5, 1)]
)
def test_import_threads_and_the_pool_stay_within_the_role_s_connection_limit(role_limit, threads):
    assert ingest_threads(48, role_limit, 8) == threads


def test_the_cap_reads_the_import_login_s_role(database, monkeypatch, caplog):
    app = build_app(database, with_scheduler=False)
    ((role_limit,),) = query(database, app_module.ROLE_LIMIT)
    assert capped_ingest_threads(app, 48) == ingest_threads(48, role_limit, 8)
    monkeypatch.setattr(app_module, "ROLE_LIMIT", "SELECT 20")
    with caplog.at_level(logging.WARNING):
        assert capped_ingest_threads(app, 48) == 12
    assert "the role's connection limit is 20, the pool's 8" in caplog.text


def test_the_cap_keeps_the_wanted_threads_when_the_database_cannot_be_reached(tmp_path):
    app = build_app(unreachable(tmp_path), with_scheduler=False)
    assert capped_ingest_threads(app, 48) == 48


async def test_the_sites_listen_with_the_configured_backlog(monkeypatch, tmp_path, caplog):
    made, site = [], web.TCPSite

    def recorded(*args, **kwargs):
        made.append(kwargs["backlog"])
        return site(*args, **kwargs)

    monkeypatch.setattr(web, "TCPSite", recorded)
    monkeypatch.setattr(app_module, "SOMAXCONN", tmp_path / "somaxconn")
    (tmp_path / "somaxconn").write_text("512\n")
    with caplog.at_level(logging.INFO):
        runner = await start_sites(web.Application(), [("127.0.0.1", 0, None)], 2048)
    await runner.cleanup()
    assert made == [2048]
    assert "listen backlog 2048 (net.core.somaxconn 512): 512" in caplog.text
    (tmp_path / "somaxconn").unlink()
    runner = await start_sites(web.Application(), [("127.0.0.1", 0, None)])
    await runner.cleanup()
    assert made == [2048, app_module.LISTEN_BACKLOG] and app_module.LISTEN_BACKLOG == 128


def unreachable(tmp_path):
    """A database file that is read, never reached."""
    path = tmp_path / "database.toml"
    path.write_text('[postgres]\nhost = "127.0.0.1"\nport = "1"\ndbname = "d"\nuser = "u"\n')
    path.chmod(0o600)
    return str(path)


def test_serve_takes_the_backlog_and_threads_from_the_environment(monkeypatch, tmp_path):
    apps, backlogs = [], []

    async def served(app, sites, backlog=None):
        apps.append(app)
        backlogs.append(backlog)

    monkeypatch.setattr(app_module, "until_signal", served)
    monkeypatch.setattr(app_module, "capped_ingest_threads", lambda app, wanted: wanted)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("ATLAS_LISTEN_BACKLOG", "4096")
    monkeypatch.setenv("ATLAS_INGEST_THREADS", "12")
    serve(unreachable(tmp_path))
    assert backlogs == [4096] and apps[0][INGEST_EXECUTOR_KEY]._max_workers == 12
    monkeypatch.delenv("ATLAS_LISTEN_BACKLOG")
    monkeypatch.delenv("ATLAS_INGEST_THREADS")
    serve(unreachable(tmp_path))  # unset: as before, aiohttp's backlog and the default pool
    assert backlogs == [4096, 128] and INGEST_EXECUTOR_KEY not in apps[1]


@pytest.mark.parametrize("value", ["0", "-5", "many", "1.5"])
def test_a_bad_number_in_the_environment_stops_the_start(monkeypatch, value):
    monkeypatch.setenv("ATLAS_LISTEN_BACKLOG", value)
    with pytest.raises(ValueError, match="ATLAS_LISTEN_BACKLOG must be a whole number"):
        env_number("ATLAS_LISTEN_BACKLOG", 1024)
    monkeypatch.setenv("ATLAS_LISTEN_BACKLOG", " ")
    assert env_number("ATLAS_LISTEN_BACKLOG", 1024) == 1024
