"""NODE-HEARTBEAT-1: a node's heartbeat never hangs on a connection that died (node_beat).

A stand-in orchestrator on 127.0.0.1 can hold a reply forever, as a connection that died with a
server reset does: the heartbeat then ends after its own time limit and the next one goes out
on a new connection, within the limit plus one interval."""

from __future__ import annotations

import asyncio
import socket
import time
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from atlas import node_beat, node_upload
from atlas.node import NodeAgent, NodeSettings, Rejected


class Manager:
    """/v1/register, /v1/work and /v1/heartbeat; a call whose number is in `hang` (per path,
    from 1) is held until the test ends. Each heartbeat records its time and client port."""

    def __init__(self, hang: dict[str, set[int]] | None = None) -> None:
        self.hang = hang or {}
        self.count: dict[str, int] = {}
        self.beats: list[tuple[float, int, dict]] = []
        self.release = asyncio.Event()
        self.app = web.Application()
        self.app.router.add_post("/v1/register", self.answer)
        self.app.router.add_get("/v1/work", self.answer)
        self.app.router.add_post("/v1/heartbeat", self.answer)

    async def answer(self, request: web.Request) -> web.Response:
        number = self.count[request.path] = self.count.get(request.path, 0) + 1
        if request.path == "/v1/heartbeat":
            port = request.transport.get_extra_info("peername")[1]
            self.beats.append((time.monotonic(), port, await request.json()))
        if number in self.hang.get(request.path, set()):
            await self.release.wait()
        if request.path == "/v1/register":
            return web.json_response({"node_id": 1, "region": "fra1"})
        return web.json_response({"assignments": [], "kill": []})


async def started(manager: Manager) -> TestServer:
    server = TestServer(manager.app)
    await server.start_server()
    return server


async def stopped(manager: Manager, server: TestServer) -> None:
    manager.release.set()
    await server.close()


def agent_for(url: str, tmp_path: Path, **options) -> NodeAgent:
    return NodeAgent(
        NodeSettings(
            url,
            "token-for-tests-only",
            provider="shifter",
            product="residential",
            region="fra1",
            proxy_factory=lambda country: None,
            work_dir=tmp_path / "runs",
            **options,
        )
    )


async def test_a_hung_heartbeat_ends_and_the_next_one_goes_on_a_new_connection(tmp_path):
    manager = Manager({"/v1/heartbeat": {2}})
    server = await started(manager)
    agent = agent_for(
        str(server.make_url("")),
        tmp_path,
        poll_interval=0.05,
        heartbeat_interval=0.1,
        heartbeat_timeout=0.3,
    )
    stop = asyncio.Event()
    run = asyncio.create_task(agent.run(stop))
    try:
        for _ in range(100):
            if len(manager.beats) >= 4:
                break
            await asyncio.sleep(0.05)
    finally:
        stop.set()
        await asyncio.wait_for(run, 10)
        await stopped(manager, server)
    (first, port1, _), (hung, port2, _), (after, port3, _) = manager.beats[:3]
    assert port1 == port2  # the second beat reused the first one's connection, which then hung
    assert port3 != port2  # the beat after it went on a new connection
    # Acceptance: the next beat within the limit plus one interval (plus scheduling slack).
    assert 0.3 <= after - hung < 0.3 + 0.1 + 1.0
    assert manager.count["/v1/work"] >= 2  # the work poll never waited on the heartbeat
    assert agent.beat.session is None  # closed with the node


async def test_a_normal_heartbeat_keeps_its_connection_and_its_body(tmp_path, monkeypatch):
    manager = Manager()
    server = await started(manager)
    agent = agent_for(str(server.make_url("")), tmp_path)
    renewed = []

    async def renew():
        renewed.append(True)

    monkeypatch.setattr(agent.beat, "renew", renew)
    try:
        async with aiohttp.ClientSession() as agent.session:
            agent.beat.open(True)
            await agent.heartbeat()
            await agent.heartbeat()
            await agent.beat.close()
    finally:
        await stopped(manager, server)
    (_, port1, body), (_, port2, _) = manager.beats
    assert port1 == port2 and renewed == []
    assert {"open_conns", "req_per_s", "rss_mb", "version"} <= body.keys()


async def test_a_hung_work_poll_ends_after_the_call_limit(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(node_beat, "CALL_SECONDS", 0.2)
    manager = Manager({"/v1/work": {1}})
    server = await started(manager)
    agent = agent_for(str(server.make_url("")), tmp_path)
    try:
        async with aiohttp.ClientSession() as agent.session:
            began = time.monotonic()
            await agent.poll()
            took = time.monotonic() - began
            await agent.poll()  # the next poll goes through
    finally:
        await stopped(manager, server)
    assert 0.2 <= took < 2
    assert "work poll failed (TimeoutError)" in caplog.text
    assert manager.count["/v1/work"] == 2


async def test_an_upload_keeps_its_own_timeouts(tmp_path, monkeypatch):
    monkeypatch.setattr(node_upload, "spread_delay", lambda now: 0.0)
    calls = []

    async def call(method, path, **options):
        calls.append((path, options))
        return {"status": "accepted"}

    agent = agent_for("https://manager.invalid", tmp_path)
    agent._call = call
    directory = tmp_path / "run"
    directory.mkdir()
    (directory / "summary.json").write_text("{}")
    await agent.upload(7, directory)
    [(path, options)] = calls
    assert path == "/v1/results" and options["seconds"] is None


def test_every_node_socket_has_tcp_keepalive():
    info = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 0))
    with node_beat.keepalive_socket(info) as sock:
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
        if hasattr(socket, "TCP_KEEPINTVL"):
            interval = sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL)
            assert interval == node_beat.KEEP_INTERVAL


async def test_renewing_a_beat_that_never_opened_does_nothing():
    beat = node_beat.Beat()
    await beat.renew()
    await beat.close()
    assert beat.session is None


async def test_a_refused_node_opens_no_heartbeat_session(tmp_path):
    async def refused(request: web.Request) -> web.Response:
        return web.json_response({"error": "unknown token"}, status=401)

    app = web.Application()
    app.router.add_post("/v1/register", refused)
    server = TestServer(app)
    await server.start_server()
    agent = agent_for(str(server.make_url("")), tmp_path)
    try:
        with pytest.raises(Rejected):
            await asyncio.wait_for(agent.run(asyncio.Event()), 10)
    finally:
        await server.close()
    assert agent.beat.session is None
