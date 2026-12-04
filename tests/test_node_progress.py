"""UPLOAD-PEAK-1: a run's first progress post is retried, and an hour's uploads are spread.

4 Dec 2026: at the start of an hour the orchestrator's listen queue was full for a moment; the
first progress post of 80 pulse runs got no connection within 10 s and each run failed as
`node error (ConnectionTimeoutError)`. Now that post is retried while it fails transiently, and a
run finished near an hour boundary waits a random moment before its first upload try.

The clocks are scaled down: the 120 s retry limit is a fraction of a second here.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime

import aiohttp
import pytest
from aiohttp import web
from test_node import assignment, stub_orchestrator

from atlas import node_upload
from atlas.node import Active, NodeAgent, NodeSettings, Rejected


def node(base="http://orchestrator.invalid", tmp_path=None):
    return NodeAgent(
        NodeSettings(
            base,
            "tok",
            provider="p",
            product="q",
            region="fra1",
            proxy_factory=lambda country: None,
            work_dir=tmp_path or "unused",
            upload_backoff=0.001,
        )
    )


def scripted(agent, answers):
    """agent._call answering each /v1/progress post with the next of `answers` (an exception is
    raised); the posts are counted in the returned list."""
    posts = []

    async def call(method, path, **options):
        assert path == "/v1/progress"
        posts.append(options["json"])
        answer = answers[min(len(posts), len(answers)) - 1]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    agent._call = call
    return posts


async def run_through(agent, monkeypatch):
    """execute() of one pulse run whose measurement only records that it started (it ends as
    killed, so nothing is uploaded); the runs started and the failures reported."""
    started, failed = [], []

    async def attempt(active, config, extra):
        started.append(active.assignment["batch_id"])
        active.killed = True
        return None, None

    async def fail(batch_id, error):
        failed.append((batch_id, error))

    monkeypatch.setattr(agent, "config", lambda work: None)
    agent._attempt, agent._fail = attempt, fail
    active = agent.active[7] = Active(assignment())
    await agent.execute(active)
    return active, started, failed


async def test_a_first_progress_post_that_times_out_twice_lets_the_run_go_on(monkeypatch):
    agent = node()
    timeout = aiohttp.ConnectionTimeoutError("connect timeout")
    posts = scripted(agent, [timeout, timeout, {}])
    active, started, failed = await run_through(agent, monkeypatch)
    assert len(posts) == 3 and started == [7] and failed == []
    assert active.progress_until is None  # the run's later posts are not retried


async def test_a_first_progress_post_failing_past_its_limit_fails_the_run_as_before(monkeypatch):
    """Failing for longer than PROGRESS_SECONDS (121 s of 120, scaled): today's message."""
    monkeypatch.setattr(node_upload, "PROGRESS_SECONDS", 0.2)
    agent = node()
    posts = scripted(agent, [aiohttp.ConnectionTimeoutError("connect timeout")])
    began = time.monotonic()
    _, started, failed = await run_through(agent, monkeypatch)
    assert time.monotonic() - began >= 0.2
    assert len(posts) > 2 and started == []
    assert failed == [(7, "node error (ConnectionTimeoutError)")]


async def test_a_rejected_first_progress_post_stops_the_run_as_before(monkeypatch):
    agent = node()
    posts = scripted(agent, [Rejected("POST /v1/progress answered 404: gone")])
    active, started, failed = await run_through(agent, monkeypatch)
    assert len(posts) == 1 and failed == []
    assert active.killed and active.stop.is_set() and started == [7]


async def test_a_first_progress_post_that_fails_for_good_is_not_retried(monkeypatch):
    """Only no connection or a 500, 502, 503 or 504 is retried; a 429 fails the run at once."""
    agent = node()
    busy = aiohttp.ClientResponseError(None, (), status=429)
    posts = scripted(agent, [busy, {}])
    _, started, failed = await run_through(agent, monkeypatch)
    assert len(posts) == 1 and started == []
    assert failed == [(7, "node error (ClientResponseError)")]


async def test_a_busy_orchestrator_s_retry_after_is_honoured(tmp_path):
    """503 with Retry-After: the post waits that long, then goes through and stops nothing."""

    async def progress(request, attempt):
        if attempt == 1:
            return web.json_response({"error": "busy"}, status=503, headers={"Retry-After": "0.3"})
        return web.json_response({"ok": True})

    server, calls = await stub_orchestrator({"/v1/progress": progress})
    agent = node(str(server.make_url("")), tmp_path)
    active = Active(assignment(), progress_until=time.time() + 5)
    began = time.monotonic()
    try:
        async with aiohttp.ClientSession() as agent.session:
            await agent._progress(active, {"requests": 0})
    finally:
        await server.close()
    assert len(calls) == 2 and time.monotonic() - began >= 0.3
    assert active.progress_until is None and not active.stop.is_set()


async def test_a_later_progress_post_that_fails_transiently_is_skipped(caplog):
    caplog.set_level(logging.WARNING)
    agent = node()
    posts = scripted(agent, [aiohttp.ServerDisconnectedError()])
    active = Active(assignment())
    await agent._progress(active, {"requests": 40})
    assert len(posts) == 1 and active.requests == 40 and not active.stop.is_set()
    assert "batch 7: progress post skipped (ServerDisconnectedError)" in caplog.text
    # Another failure goes to the runner, which logs it and goes on, as before.
    scripted(agent, [aiohttp.ClientPayloadError("broken")])
    with pytest.raises(aiohttp.ClientPayloadError):
        await agent._progress(active, {"requests": 50})


async def test_the_node_s_stop_ends_the_retries():
    stop = asyncio.Event()
    tries = []

    async def post():
        tries.append(1)
        stop.set()
        raise ConnectionRefusedError

    with pytest.raises(ConnectionRefusedError):
        await node_upload.retried(post, time.time() + 60, stop, 0.001)
    assert tries == [1]


def test_the_retries_end_at_120_s_or_the_run_s_deadline():
    now = time.time()
    assert now + 119 < node_upload.progress_until(None) <= time.time() + 120
    assert node_upload.progress_until(now + 30) == now + 30
    assert node_upload.progress_until(now + 600) <= time.time() + 120


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (aiohttp.ConnectionTimeoutError(), True),
        (ConnectionResetError(), True),
        (ConnectionRefusedError(), True),
        (aiohttp.ServerDisconnectedError(), True),
        *((aiohttp.ClientResponseError(None, (), status=s), True) for s in (500, 502, 503, 504)),
        *((aiohttp.ClientResponseError(None, (), status=s), False) for s in (408, 429, 501)),
        (aiohttp.ClientPayloadError("broken"), False),
    ],
)
def test_which_failures_are_transient(error, expected):
    assert node_upload.transient(error) is expected


def test_the_upload_spread_applies_only_near_an_hour_boundary(monkeypatch):
    monkeypatch.setattr(node_upload, "SPREAD_SECONDS", 20.0)

    def at(hour, minute, second=0):
        return datetime(2026, 12, 4, hour, minute, second, tzinfo=UTC)

    for moment in (at(6, 57), at(6, 59, 59), at(7, 0), at(7, 2, 30), at(7, 3)):
        delays = [node_upload.spread_delay(moment) for _ in range(200)]
        assert all(0 <= delay <= 20 for delay in delays) and max(delays) > 1
    for moment in (at(6, 56, 59), at(7, 3, 1), at(7, 30)):
        assert node_upload.spread_delay(moment) == 0


async def test_an_upload_near_the_hour_waits_its_spread_first(tmp_path, monkeypatch):
    """The spread comes before the first try; the node's stop ends it at once."""
    monkeypatch.setattr(node_upload, "spread_delay", lambda now: 0.3)
    agent = node(tmp_path=tmp_path)
    tried = []

    async def call(method, path, **options):
        tried.append(time.monotonic())
        return {"status": "done"}

    agent._call = call
    agent.active[7] = active = Active(assignment())
    directory = tmp_path / "run"
    directory.mkdir()
    (directory / "summary.json").write_text("{}")
    began = time.monotonic()
    assert (await agent.upload(7, directory))["status"] == "done"
    assert len(tried) == 1 and tried[0] - began >= 0.3
    monkeypatch.setattr(node_upload, "spread_delay", lambda now: 30.0)
    window = node_upload.Window.of(active, 0.001)
    end = window.end
    active.stop.set()
    began = time.monotonic()
    await window.spread()
    assert time.monotonic() - began < 5 and window.end == end
