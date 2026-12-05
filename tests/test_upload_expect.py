"""UPLOAD-PEAK-3: an upload is admitted before its body, oldest batch first, with a Retry-After
from the queue.

5 Dec 2026, 19:00: 87 batches got a 503, some 15 to 19 times, and every 503 came after the whole
body was received, extracted and enriched. Now a node asks first (Expect: 100-continue): the
orchestrator answers 100 Continue once the upload holds a slot of its network, or 503 before any
body byte; a batch refused before goes ahead of newer first tries; the Retry-After is the
expected wait for a slot. A node without Expect (an older wheel) is served as before.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

import pytest
from orchestrator_cases import planned_run, set_setting
from test_storage import measurement

from atlas.orchestrator import admission, api, results_watch
from atlas.orchestrator.admission import Admission, Busy
from atlas.orchestrator.api import ADMISSION_KEY
from atlas.orchestrator.archive import pack
from atlas.orchestrator.results_watch import ResultsWatch, check

pytest_plugins = ["test_storage", "orchestrator_cases"]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def watch(monkeypatch):
    found = ResultsWatch()
    monkeypatch.setattr(results_watch, "WATCH", found)
    return found


@pytest.fixture
def received(monkeypatch):
    """The uploads whose body the orchestrator started to receive, with the network's slots
    held at that moment."""
    calls, receive = [], api._receive

    async def recorded(request, *args):
        calls.append(request.app[ADMISSION_KEY].running("fixture"))
        return await receive(request, *args)

    monkeypatch.setattr(api, "_receive", recorded)
    return calls


async def uploader(database, db, client, tmp_path):
    """The fixture node's running run; a coroutine function that uploads it, its body streamed
    from a generator that records whether the body was ever sent."""
    batch_id, headers = await planned_run(database, db, client)
    directory = await measurement(tmp_path / "run", requests=3)
    body = pack(directory, tmp_path / "run.tar.gz").read_bytes()
    sent = []

    async def chunks():
        sent.append(len(body))
        yield body

    async def send(**options):
        url = f"/v1/results?batch_id={batch_id}"
        return await client.post(url, data=chunks(), headers=headers, **options)

    return batch_id, send, sent


@contextlib.asynccontextmanager
async def full(app, network="fixture"):
    """One slot of `network` held (limit 1), after one measured hold, so the expected wait of
    the next upload is known."""
    found = app[ADMISSION_KEY]
    async with found.slot(network, 1, 1):
        await asyncio.sleep(0.01)
    async with found.slot(network, 1, 1):
        yield found


async def test_an_upload_with_expect_over_the_limit_is_503_before_any_body_byte(
    database, db, client, tmp_path, watch, received
):
    batch_id, send, sent = await uploader(database, db, client, tmp_path)
    await set_setting(db, "results.ingest_per_network", 1)
    await set_setting(db, "results.ingest_admission_seconds", 0)
    async with full(client.server.app):
        reply = await send(expect100=True)
        assert reply.status == 503, await reply.text()
        assert (await reply.json())["error"] == "ingest_busy"
        assert 10 <= int(reply.headers["Retry-After"]) <= 300
        assert reply.headers["Connection"] == "close"
    assert sent == [] and received == []  # the body was never sent nor read
    assert (watch.refused, watch.refused_bytes) == (1, 0)
    await set_setting(db, "results.ingest_admission_seconds", 20)
    reply = await send(expect100=True)  # a free slot: 100 Continue, the body, the import
    assert reply.status == 200, await reply.text()
    assert (await reply.json())["imported"]
    assert sent and received == [1]  # the slot was held while the body came in
    assert client.server.app[ADMISSION_KEY].running("fixture") == 0


async def test_an_upload_with_expect_waits_for_a_slot_when_the_queue_is_short(
    database, db, client, tmp_path, received, monkeypatch
):
    _, send, sent = await uploader(database, db, client, tmp_path)
    await set_setting(db, "results.ingest_per_network", 1)
    queued, wait = asyncio.Event(), Admission._wait

    async def waits(self, *args):
        queued.set()
        return await wait(self, *args)

    monkeypatch.setattr(Admission, "_wait", waits)
    async with full(client.server.app) as found:
        upload = asyncio.create_task(send(expect100=True))
        await asyncio.wait_for(queued.wait(), 30)
        assert found.waiting == 1 and sent == [] and received == []
    reply = await asyncio.wait_for(upload, 30)
    assert reply.status == 200, await reply.text()
    assert sent and received == [1]


async def test_an_upload_without_expect_is_received_and_waits_for_the_import_as_before(
    database, db, client, tmp_path, watch, received
):
    _, send, sent = await uploader(database, db, client, tmp_path)
    await set_setting(db, "results.ingest_per_network", 1)
    await set_setting(db, "results.ingest_admission_seconds", 0.2)
    async with full(client.server.app):
        reply = await send()
        assert reply.status == 503 and (await reply.json())["error"] == "ingest_busy"
        assert "close" not in reply.headers.get("Connection", "")
    assert sent and received == [1]  # received while the network's one slot was taken
    assert watch.refused == 0
    reply = await send()
    assert reply.status == 200, await reply.text()
    assert received == [1, 0]  # no slot held while its body came: only around the import


async def test_an_expect_other_than_100_continue_is_417(database, db, client, tmp_path):
    batch_id, headers = await planned_run(database, db, client)
    reply = await client.post(
        f"/v1/results?batch_id={batch_id}", data=b"x", headers=headers | {"Expect": "magic"}
    )
    assert reply.status == 417


async def test_an_upload_with_expect_past_the_process_s_concurrency_is_refused_unsent(
    database, db, client, tmp_path, watch
):
    _, send, sent = await uploader(database, db, client, tmp_path)
    await set_setting(db, "results.ingest_concurrency", 0)
    reply = await send(expect100=True)
    assert reply.status == 503 and reply.headers["Connection"] == "close"
    assert sent == [] and (watch.refused, watch.refused_bytes) == (1, 0)


async def test_a_stored_run_is_answered_without_its_body(database, db, client, tmp_path, watch):
    """A retry after a lost answer: the stored run's key, the body never asked for."""
    _, send, sent = await uploader(database, db, client, tmp_path)
    first = await send(expect100=True)
    assert first.status == 200, await first.text()
    sent.clear()
    reply = await send(expect100=True)
    assert reply.status == 200 and reply.headers["Connection"] == "close"
    assert (await reply.json())["run_key"] == (await first.json())["run_key"]
    assert sent == [] and watch.refused == 0


async def test_an_admission_wait_at_or_over_55_seconds_is_refused_and_logged_once(db, caplog):
    api._refused_wait.cache_clear()
    await set_setting(db, "results.ingest_admission_seconds", 60)
    with caplog.at_level(logging.ERROR):
        for _ in range(2):
            *_, admit = await api._upload_settings(db)
            assert admit == (None, 20.0)
    assert caplog.text.count("results.ingest_admission_seconds 60.0s refused") == 1
    await set_setting(db, "results.ingest_admission_seconds", 54)
    *_, admit = await api._upload_settings(db)
    assert admit == (None, 54.0)


async def _admitted_order(found, network, entries):
    """Start one waiter per (batch, name) in order; the names in the order they got a slot."""
    order = []

    async def enter(batch_id, name):
        async with found.slot(network, 1, 5, batch_id):
            order.append(name)

    tasks = []
    for batch_id, name in entries:
        tasks.append(asyncio.create_task(enter(batch_id, name)))
        await asyncio.sleep(0)
    return order, tasks


async def test_a_retried_batch_is_admitted_before_a_newer_first_try_of_its_network():
    found = Admission()
    async with found.slot("a", 1, 1):
        for batch_id in (7, 9):  # refused once each, 7 first
            with pytest.raises(Busy):
                async with found.slot("a", 1, 0.01, batch_id):
                    pass
        order, tasks = await _admitted_order(found, "a", [(8, "new"), (9, "9"), (7, "7")])
        assert found.waiting == 3 and order == []
    await asyncio.wait_for(asyncio.gather(*tasks), 5)
    assert order == ["7", "9", "new"]
    assert found.running("a") == 0 and found.waiting == 0


async def test_a_first_refusal_is_forgotten_two_hours_after_its_batch_is_stored():
    clock = Clock()
    found = Admission(clock)
    async with found.slot("a", 1, 1):
        with pytest.raises(Busy):
            async with found.slot("a", 1, 0.01, 7):
                pass
    found.stored(7)
    found.stored(99)  # never refused: nothing to forget
    clock.now += admission.FORGET + 1
    async with found.slot("a", 1, 1):
        order, tasks = await _admitted_order(found, "a", [(8, "8"), (7, "7")])
    await asyncio.wait_for(asyncio.gather(*tasks), 5)
    assert order == ["8", "7"]  # 7 is a first try again, before any refusal prunes it
    async with found.slot("a", 1, 1):
        with pytest.raises(Busy):  # a refusal prunes what was forgotten
            async with found.slot("a", 1, 0.01, 5):
                pass
    assert set(found._refused) == {5}


async def _measured(found, clock, network, seconds):
    async with found.slot(network, 1, 1):
        clock.now += seconds


async def _retry_after(hold, queued):
    """Busy.retry_after of an upload with Expect behind `queued` waiters (limit 1, one slot
    held), the network's mean hold time `hold` seconds."""
    clock = Clock()
    found = Admission(clock)
    await _measured(found, clock, "a", hold)
    async with found.slot("a", 1, 1):
        tasks = [asyncio.create_task(_hold(found, "a")) for _ in range(queued)]
        await asyncio.sleep(0)
        assert found.waiting == queued
        with pytest.raises(Busy) as refused:
            async with found.slot("a", 1, 1, bound=0):
                pass
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return refused.value.retry_after


async def _hold(found, network):
    async with found.slot(network, 1, 60):
        pass


async def test_retry_after_grows_with_the_queue_and_stays_within_10_to_300_seconds(monkeypatch):
    monkeypatch.setattr(admission.random, "uniform", lambda low, high: 1.0)
    found = [await _retry_after(20, queued) for queued in (0, 1, 4, 20)]
    assert found == [20, 40, 100, 300]
    assert await _retry_after(1, 0) == 10
    for factor, seconds in ((0.75, 75), (1.25, 125)):  # the jitter: a quarter either way
        monkeypatch.setattr(admission.random, "uniform", lambda low, high, f=factor: f)
        assert await _retry_after(20, 4) == seconds


async def test_the_retry_after_divides_the_queue_by_the_network_s_limit(monkeypatch):
    monkeypatch.setattr(admission.random, "uniform", lambda low, high: 1.0)
    clock = Clock()
    found = Admission(clock)
    await _measured(found, clock, "a", 20)
    async with contextlib.AsyncExitStack() as stack:
        for _ in range(2):
            await stack.enter_async_context(found.slot("a", 2, 1))
        tasks = [asyncio.create_task(_enter_two(found)) for _ in range(3)]
        await asyncio.sleep(0)
        with pytest.raises(Busy) as refused:  # 4th in line, 2 at a time: 2 rounds of 20 s
            async with found.slot("a", 2, 1, bound=0):
                pass
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert refused.value.retry_after == 40


async def _enter_two(found):
    async with found.slot("a", 2, 60):
        pass


async def test_the_mean_hold_time_moves_by_a_fifth_toward_each_new_one_and_is_logged(
    monkeypatch, caplog
):
    monkeypatch.setattr(admission, "LOG_MINUTES", 60)  # any minute of the hour
    clock = Clock()
    found = Admission(clock)
    assert found.hold("a") == admission.HOLD_START
    with caplog.at_level(logging.INFO, logger=admission.__name__):
        await _measured(found, clock, "a", 10)
        await _measured(found, clock, "a", 20)
    assert found.hold("a") == pytest.approx(12.0)
    assert caplog.text.count("upload slot hold time per network (mean): a 10.0s") == 1


async def test_a_slot_handed_to_a_waiter_cancelled_at_that_moment_goes_to_the_next():
    found = Admission()
    holder = found.slot("a", 1, 1)
    await holder.__aenter__()
    first = asyncio.create_task(_enter(found, "a"))
    second = asyncio.create_task(_enter(found, "a"))
    await asyncio.sleep(0)
    assert found.waiting == 2
    await holder.__aexit__(None, None, None)  # the slot goes to the first waiter ...
    first.cancel()  # ... cancelled before it could run
    with contextlib.suppress(asyncio.CancelledError):
        await first
    assert await asyncio.wait_for(second, 5) == 1
    assert found.running("a") == 0 and found.waiting == 0


async def _enter(found, network):
    async with found.slot(network, 1, 5):
        return found.running(network)


async def test_a_failed_upload_is_no_measured_hold_and_the_log_waits_for_the_hour_start(
    monkeypatch, caplog
):
    monkeypatch.setattr(admission, "LOG_MINUTES", 0)  # past the first minutes of every hour
    clock = Clock()
    found = Admission(clock)
    with pytest.raises(ValueError), caplog.at_level(logging.INFO, logger=admission.__name__):
        async with found.slot("a", 1, 1):
            clock.now += 5
            raise ValueError("refused")
    assert found.hold("a") == admission.HOLD_START
    await _measured(found, clock, "a", 10)
    assert found.hold("a") == 10 and "hold time" not in caplog.text


async def test_without_a_measured_hold_time_an_upload_with_expect_waits_as_before(monkeypatch):
    monkeypatch.setattr(admission.random, "uniform", lambda low, high: 1.0)
    found = Admission()
    async with found.slot("a", 1, 1):
        waiter = asyncio.create_task(_bounded(found))
        await asyncio.sleep(0)
        assert found.waiting == 1  # queued, not refused at once, although its bound is 0
        with pytest.raises(Busy) as refused:
            await waiter
    assert refused.value.retry_after == admission.HOLD_START


async def _bounded(found):
    async with found.slot("a", 1, 0.05, bound=0):
        pass


async def test_the_watch_logs_uploads_refused_before_their_body(db, caplog):
    found = ResultsWatch()
    found.refused_early(0)
    found.refused_early(5)
    with caplog.at_level(logging.INFO, logger=results_watch.__name__):
        await check(db, found)
        await check(db, found)  # nothing new: logged once
    assert caplog.text.count("uploads refused before their body: 2, body bytes") == 1
    assert "received for them: 5" in caplog.text
