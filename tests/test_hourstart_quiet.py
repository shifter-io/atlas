"""HOURSTART-QUIET-1: a client's hang-up is one log line with no traceback
(orchestrator/hangups.py), counted once a minute, and the thread pools carry OS names
(orchestrator/threadnames.py)."""

import asyncio
import logging
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from aiohttp import ClientConnectionResetError, web

from atlas.orchestrator import hangups, threadnames
from atlas.orchestrator.app import start_sites

linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="prctl is Linux only")


async def wait_for(condition):
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never held")


async def test_a_reset_while_reading_the_body_logs_one_line_and_no_traceback(caplog):
    app, read = web.Application(), asyncio.Event()

    async def upload(request):
        try:
            await request.read()
        finally:
            read.set()
        return web.Response()

    app.router.add_post("/upload", upload)
    hung = hangups.setup(app)
    # Served as `serve` does (aiohttp's TestServer cancels the handler on a hang-up instead).
    runner = await start_sites(app, [("127.0.0.1", 0, None)])
    try:
        with caplog.at_level(logging.INFO):
            _, writer = await asyncio.open_connection(*runner.addresses[0][:2])
            writer.write(b"POST /upload HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n\r\npart")
            await writer.drain()
            writer.close()
            await asyncio.wait_for(read.wait(), 5)
            await wait_for(lambda: hung.count)
    finally:
        await runner.cleanup()
    records = [r for r in caplog.records if r.name.startswith("aiohttp")]
    (line,) = [r for r in records if "client hung up" in r.getMessage()]
    assert (line.levelno, line.exc_info, line.exc_text) == (logging.INFO, None, None)
    assert "ConnectionResetError" in line.getMessage()
    assert "Error handling request from" in line.getMessage()
    assert not any(r.exc_info for r in records) and "Traceback" not in caplog.text
    assert hung.take() == 1 and hung.count == 0


def raised_handling_a_reset(outer):
    """`outer` as raised in an except block for a reset: chained by context, as aiohttp does."""
    try:
        try:
            raise ConnectionResetError("Connection lost")
        except ConnectionResetError:
            raise outer  # noqa: B904
    except Exception as exc:
        return exc


def test_other_errors_keep_their_traceback_and_only_connection_errors_count():
    hung = hangups.install()
    try:
        raise ValueError("boom")
    except ValueError:
        other = logging.LogRecord("aiohttp.server", logging.ERROR, "", 0, "x", None, sys.exc_info())
    assert hung.filter(other) and other.levelno == logging.ERROR and other.exc_info
    assert hangups.hung_up(ClientConnectionResetError("Cannot write to closing transport"))
    assert not hangups.hung_up(None)
    # Another error raised from a reset is a handler's own: it keeps its traceback.
    wrapped = RuntimeError("upload failed")
    wrapped.__cause__ = ConnectionResetError("Connection lost")
    assert not hangups.hung_up(wrapped)
    # aiohttp's own error after a reset mid-answer counts; a bug while handling one does not.
    assert hangups.hung_up(raised_handling_a_reset(ConnectionError("Response is sent already")))
    assert not hangups.hung_up(raised_handling_a_reset(KeyError("bug")))
    # A second app replaces the filter rather than stacking another.
    again = hangups.install()
    for name in hangups.LOGGERS:
        filters = [f for f in logging.getLogger(name).filters if isinstance(f, hangups.HangUps)]
        assert filters == [again]


async def test_the_summary_counts_the_hang_ups_once_a_minute(caplog):
    hung = hangups.HangUps()
    hung.count = 214
    with caplog.at_level(logging.INFO, logger="atlas.orchestrator.hangups"):
        task = asyncio.create_task(hangups.summarize(hung, every_s=0))
        await wait_for(lambda: "214 clients" in caplog.text)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert "214 clients hung up in the last minute" in caplog.text and hung.count == 0
    # A quiet minute logs nothing.
    assert caplog.text.count("clients hung up") == 1


def comm():
    return Path(f"/proc/self/task/{threading.get_native_id()}/comm").read_text().strip()


@linux
def test_the_thread_initializer_sets_the_os_name():
    with ThreadPoolExecutor(2, initializer=threadnames.namer("ingest")) as pool:
        names = {pool.submit(comm).result() for _ in range(20)}
    assert names <= {"ingest-1", "ingest-2"} and names
    with ThreadPoolExecutor(1, initializer=threadnames.namer("x" * 20)) as pool:
        assert pool.submit(comm).result() == "x" * 15  # the kernel's 15 bytes


@linux
async def test_the_default_and_import_executors_are_named():
    threadnames.name_default_executor()
    loop = asyncio.get_running_loop()
    assert (await loop.run_in_executor(None, comm)).startswith("aio-")
    with threadnames.ingest_executor(1) as pool:
        assert pool.submit(comm).result() == "ingest-1"


def test_off_linux_naming_is_a_no_op(monkeypatch):
    monkeypatch.setattr(threadnames.sys, "platform", "darwin")
    assert threadnames.set_os_name("aio-1") is False
    executor = threadnames.default_executor()
    assert executor._max_workers == min(32, (threadnames.os.cpu_count() or 1) + 4)
    executor.shutdown()


def test_a_libc_without_prctl_leaves_the_name(monkeypatch):
    monkeypatch.setattr(threadnames.sys, "platform", "linux")

    def no_libc(*args, **kwargs):
        raise OSError("no libc")

    monkeypatch.setattr(threadnames.ctypes, "CDLL", no_libc)
    assert threadnames.set_os_name("aio-1") is False
