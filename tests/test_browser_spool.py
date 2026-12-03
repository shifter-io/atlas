"""The browser host's disk budget (browser/spool.py, MINI-DISK-1): the outbox as a bounded spool
that drops the oldest first and reports it, the start guard, the temporary folders and the
launchd logs. The host's own wiring (a refused run, the heartbeat report) is at the end."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from datetime import timedelta
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from browser_node_cases import (
    SHIFTER,
    TOKENS,
    Fleet,
    Orchestrator,
    browser_work,
    host_view,
    log_lines,
    make_state,
    serve_until,
)
from browser_rawfiles_cases import SLOT, make_run, seal_dir

from atlas.browser import rawfiles, spool
from atlas.browser.node import BrowserHost
from atlas.node import NodeAgent, NodeSettings

HOUR = 3600


def run_id(i: int) -> str:
    return f"00000000-0000-4000-8000-{i:012d}"


class Disk:
    """A disk of `size` bytes holding `other` bytes besides the outbox's files."""

    def __init__(self, outbox: Path, other: int = 0, size: int = 10**9) -> None:
        self.outbox, self.other, self.size = outbox, other, size

    def __call__(self, path: Path) -> tuple[int, int]:
        files = self.outbox.glob("*") if self.outbox.is_dir() else ()
        return self.other + sum(f.stat().st_size for f in files), self.size


class Spooled:
    """An outbox of `count` bundles sealed one hour apart (bundle 0 the oldest, at its slot) and
    its Spool, whose clock is `hours` after the oldest seal."""

    def __init__(self, tmp: Path, count: int, hours: float = 0, **budget) -> None:
        self.state, self.lines = tmp / "state", []
        self.root = self.state / "outbox"
        self.outbox = rawfiles.Outbox(self.root)
        self.bundles = [
            seal_dir(make_run(tmp, run_id(i), SLOT + timedelta(hours=i)), self.root)
            for i in range(count)
        ]
        for i, bundle in enumerate(self.bundles):
            sealed = SLOT.timestamp() + i * HOUR
            os.utime(bundle.archive, (sealed, sealed))
        self.busy: set[str] = set()
        defaults = {"max_bytes": 10**9, "max_age_s": 1000 * HOUR}
        self.spool = spool.Spool(
            self.outbox,
            self.state,
            spool.Budget(**(defaults | budget)),
            self.lines.append,
            lambda: self.busy,
        )
        self.disk = self.spool.usage = Disk(self.root)
        self.spool.clock = lambda: SLOT.timestamp() + hours * HOUR

    def left(self) -> list[int]:
        return [int(bundle.run_id[-12:]) for bundle in self.outbox.bundles()]

    def mark(self, i: int, name: str) -> None:
        sidecar = self.bundles[i].sidecar
        sidecar.with_suffix(rawfiles.MARKERS[name]).write_text("{}")


def test_bundles_past_the_age_limit_go_and_the_newest_stay(tmp_path, caplog):
    spooled = Spooled(tmp_path, 4, hours=10, max_age_s=8 * HOUR)
    with caplog.at_level(logging.WARNING, "atlas.browser.spool"):
        freed = spooled.spool.clean()
    assert spooled.left() == [2, 3]  # slots 10 and 9 hours old went; 8 and 7 stay
    assert freed == sum(b.bytes for b in spooled.bundles[:2])
    assert [line["run_id"] for line in spooled.lines] == [run_id(0), run_id(1)]
    first = spooled.lines[0]
    assert first["kind"] == "browser_outbox_dropped" and first["reason"] == "age"
    assert first["marked"] is False and first["network"] == SHIFTER
    assert first["slot"] == spooled.bundles[0].slot and first["batch"] == 41
    assert f"undelivered bundle {run_id(0)}" in caplog.text
    assert "sealed more than [outbox] max_age_hours ago" in caplog.text


def test_above_the_size_budget_marked_bundles_go_first_then_the_oldest(tmp_path):
    spooled = Spooled(tmp_path, 5)
    sizes = [bundle.bytes for bundle in spooled.bundles]
    spooled.mark(3, "conflict")
    spooled.spool.budget = spool.Budget(sum(sizes) - sizes[3] - sizes[0], 1000 * HOUR)
    spooled.spool.clean()
    assert spooled.left() == [1, 2, 4]  # the refused one, then the oldest pending one
    assert [line["marked"] for line in spooled.lines] == [True, False]
    assert {line["reason"] for line in spooled.lines} == {"size"}
    assert not spooled.bundles[3].sidecar.with_suffix(".conflict").exists()


def test_a_full_disk_drops_the_oldest_until_it_is_below_the_start_level(tmp_path):
    spooled = Spooled(tmp_path, 4)
    total = spooled.disk(spooled.root)[0]
    one = max(bundle.bytes for bundle in spooled.bundles) + 2000  # a bundle and its sidecar
    # 81% full: the 1% above the start level is less than one bundle.
    spooled.disk.size = 100 * total // 81
    assert spooled.disk.size // 100 < one  # dropping one bundle is enough
    spooled.spool.clean()
    assert spooled.left() == [1, 2, 3]
    assert [line["reason"] for line in spooled.lines] == ["disk"]


def test_a_full_disk_that_dropping_cannot_help_drops_nothing(tmp_path):
    """The disk is full of something else: deleting measurements would not bring it below the
    start level, so they stay and the guard refuses runs instead."""
    spooled = Spooled(tmp_path, 3)
    spooled.disk.other, spooled.disk.size = 90 * 10**6, 100 * 10**6
    spooled.spool.clean()
    assert spooled.left() == [0, 1, 2] and spooled.lines == []


def test_disk_drops_that_free_no_space_stop_until_the_disk_is_below(tmp_path, caplog):
    """Deleting frees nothing (a local snapshot keeps the blocks): one pass drops for the disk
    level, sees the disk unchanged and drops no more, so the outbox is not emptied for nothing."""
    spooled = Spooled(tmp_path, 4)
    reading = [81, 100]  # bytes: need 1, less than any bundle
    spooled.spool.usage = lambda path: tuple(reading)
    with caplog.at_level(logging.WARNING, "atlas.browser.spool"):
        spooled.spool.clean()
        spooled.spool.clean()
    assert spooled.left() == [1, 2, 3] and "browser_outbox_disk_stuck" in caplog.text
    reading[0] = 70  # below the level: drops for it allowed again
    spooled.spool.clean()
    reading[0] = 81
    spooled.spool.clean()
    assert spooled.left() == [2, 3]
    spooled.spool.clean()  # paused again by the drop that freed nothing
    assert spooled.left() == [2, 3]
    later = spooled.spool.clock() + spool.STUCK_S  # a run writing meanwhile can mislead it
    spooled.spool.clock = lambda: later
    spooled.spool.clean()
    assert spooled.left() == [3]


def test_a_bundle_being_sealed_or_sent_is_never_dropped(tmp_path):
    spooled = Spooled(tmp_path, 3, hours=100, max_age_s=HOUR)
    spooled.busy = {run_id(0)}
    spooled.outbox.sending.add(run_id(1))  # the host's busy() includes it (BrowserHost)
    spooled.busy |= spooled.outbox.sending
    spooled.spool.clean()
    assert spooled.left() == [0, 1]


def test_drops_are_counted_and_reported_once_the_manager_took_them(tmp_path):
    spooled = Spooled(tmp_path, 3, hours=10, max_age_s=8.5 * HOUR)
    assert spooled.spool.report(SHIFTER)[0] == {}
    spooled.spool.clean()
    stats = spooled.spool.hour_stats()
    assert stats == {"dropped": 2, "dropped_bytes": sum(b.bytes for b in spooled.bundles[:2])}
    assert spooled.spool.hour_stats() == {"dropped": 0, "dropped_bytes": 0}
    assert spooled.spool.report("other/network")[0] == {}
    field, sent = spooled.spool.report(SHIFTER)
    assert field == {
        "outbox_dropped": {
            "bundles": 2,
            "bytes": stats["dropped_bytes"],
            "oldest_slot": spooled.bundles[0].slot,
            "newest_slot": spooled.bundles[1].slot,
        }
    }
    assert spooled.spool.report(SHIFTER)[0] == field  # not taken yet: sent again
    sent()
    assert spooled.spool.report(SHIFTER)[0] == {}



def test_the_heartbeat_carries_what_the_mini_watchdog_held_back_today(tmp_path):
    """MINI-ALERT-1: the watchdog's day count reaches the manager while it holds back events."""
    spooled = Spooled(tmp_path, 0)
    today = SLOT.date().isoformat()
    watch = spooled.state / spool.WATCH_FILE
    watch.parent.mkdir(parents=True, exist_ok=True)
    assert spooled.spool.report(SHIFTER)[0] == {}  # no file yet
    for body in ("{not json", '["a list"]', json.dumps({"day": today, "posts": 2, "held": 0})):
        watch.write_text(body)
        assert spooled.spool.report(SHIFTER)[0] == {}
    seen = {"day": today, "posts": 4, "held": 7, "last_held": "disk: the disk is 86% full"}
    watch.write_text(json.dumps(seen | {"other": 1}))
    assert spooled.spool.report(SHIFTER)[0] == {"mini_watch": seen}
    watch.write_text(json.dumps(seen | {"day": "2000-01-01"}))  # an older day: nothing
    assert spooled.spool.report(SHIFTER)[0] == {}


def test_the_guard_cleans_then_refuses_a_run_on_a_critically_full_disk(tmp_path):
    spooled = Spooled(tmp_path, 2, hours=10, max_age_s=9.5 * HOUR)
    gb = 10**9  # far more than the bundles: dropping them could not help the disk
    spooled.spool.usage = lambda path: (79 * gb, 100 * gb)
    spooled.spool.guard()  # below the start level: nothing cleaned
    assert spooled.left() == [0, 1]
    spooled.spool.usage = lambda path: (93 * gb, 100 * gb)
    with pytest.raises(
        spool.DiskFull, match=r"^disk_full: the disk is 93% full, above the critical 92%, after"
    ):
        spooled.spool.guard()
    assert spooled.left() == [1]  # the cleanup pass ran first: only the too old one went
    assert spooled.lines[-1]["kind"] == "browser_disk_full"
    assert spooled.lines[-1]["percent"] == 93.0
    assert spooled.lines[-1]["own_bytes"] == spooled.spool.own_bytes() > 0
    readings = [(85 * gb, 100 * gb)]
    spooled.spool.usage = lambda path: readings.pop() if readings else (70 * gb, 100 * gb)
    spooled.spool.guard()  # the cleanup brought it below: the run starts


# The survey of a new mini (MINI-DISK-2): its data volume 86% full (142.4 GB used, 23 GB free),
# 27 GB of swap besides, and the node's own data about 4.6 GB in all, its outbox empty.
SURVEY_USED, SURVEY_SIZE = 142_400_000_000, 165_400_000_000
SURVEY_NODE = 4_600_000_000


def test_a_disk_filled_by_others_does_not_stop_the_runs():
    budget = spool.Budget(10**9, HOUR)
    assert round(100 * SURVEY_USED / SURVEY_SIZE) == 86
    # Even counting all of the node's data (browser, caches, releases), not only what it frees.
    assert spool.decide(SURVEY_USED, SURVEY_SIZE, SURVEY_NODE, budget) is None
    assert spool.decide(SURVEY_USED, SURVEY_SIZE, 0, budget) is None
    own = spool.decide(SURVEY_USED, SURVEY_SIZE, SURVEY_SIZE // 20, budget)
    assert own is not None and own.startswith("above the 80% a run starts at, and the node's own")
    full = SURVEY_SIZE * 93 // 100
    assert spool.decide(full, SURVEY_SIZE, 0, budget) == "above the critical 92%"
    assert spool.decide(SURVEY_SIZE * 80 // 100, SURVEY_SIZE, SURVEY_SIZE, budget) is None


def test_the_survey_mini_keeps_running_and_says_so(tmp_path, caplog):
    spooled = Spooled(tmp_path, 0)  # an empty outbox
    spooled.spool.usage = lambda path: (SURVEY_USED, SURVEY_SIZE)
    with caplog.at_level(logging.WARNING, "atlas.browser.spool"):
        spooled.spool.guard()
        spooled.spool.guard()  # the line at most once an hour
    high = {"percent": 86.1, "own_bytes": 0}
    assert [line["kind"] for line in spooled.lines] == ["browser_disk_high"]
    assert {key: spooled.lines[0][key] for key in high} == high
    assert caplog.text.count("browser_disk_high: the disk is 86.1% full") == 1
    assert spooled.spool.report(SHIFTER)[0] == {"disk_high": high}
    spooled.spool.usage = lambda path: (70, 100)
    spooled.spool.guard()
    assert spooled.spool.report(SHIFTER)[0] == {}


def test_a_node_whose_own_files_fill_the_disk_cleans_then_stops(tmp_path):
    spooled = Spooled(tmp_path, 2, hours=10, max_age_s=9.5 * HOUR)
    temp = spooled.state / spool.TEMP_DIR
    temp.mkdir()
    (temp / "left-by-a-browser").write_bytes(b"x" * 6000)
    spooled.busy = {run_id(1)}  # being sent: no drop for the disk level touches it
    spooled.spool.usage = lambda path: (86_000, 100_000)  # the node's 6% or more of it
    with pytest.raises(spool.DiskFull, match=r"^disk_full: the disk is 86% full, above the 80%"):
        spooled.spool.guard()
    assert spooled.left() == [1]  # the cleanup pass ran first
    line = spooled.lines[-1]
    assert line["kind"] == "browser_disk_full" and line["own_bytes"] >= 6000
    beat, _ = spooled.spool.report(SHIFTER)
    assert beat["disk_high"] == {"percent": 86.0, "own_bytes": line["own_bytes"]}
    assert beat["outbox_dropped"]["bundles"] == 1


def test_sweep_empties_the_own_temp_and_stale_browser_folders_only(tmp_path, monkeypatch):
    state, system = tmp_path / "state", tmp_path / "system-tmp"
    (state / spool.TEMP_DIR / "atlas-chrome-left" / "Default").mkdir(parents=True)
    (state / spool.TEMP_DIR / "socket-file").write_text("")
    system.mkdir()
    old = time.time() - 2 * spool.STALE_S
    names = ("atlas-chrome-old", "playwright_firefoxdev_profile-old", "atlas-chrome-new")
    for name in (*names, "someone-elses"):
        (system / name).mkdir()
    for name in (names[0], names[1], "someone-elses"):
        os.utime(system / name, (old, old))
    monkeypatch.setenv(spool.SYSTEM_TEMP_ENV, str(system))
    spooled = spool.Spool(rawfiles.Outbox(state / "outbox"), state, spool.Budget(1, 1), print)
    spooled.sweep()
    assert list((state / spool.TEMP_DIR).iterdir()) == []
    assert sorted(p.name for p in system.iterdir()) == ["atlas-chrome-new", "someone-elses"]


def test_launchd_logs_are_capped_keeping_their_tail(tmp_path, monkeypatch):
    monkeypatch.setattr(spool, "LOG_CAP", 100)
    monkeypatch.setattr(spool, "LOG_KEEP", 10)
    logs = tmp_path / "state" / "logs"
    logs.mkdir(parents=True)
    (logs / "browser-node.err.log").write_bytes(b"x" * 95 + b"0123456789")
    (logs / "browser-node.out.log").write_bytes(b"small")
    (logs / "browser-node.jsonl").write_bytes(b"y" * 200)  # rotated by the host itself
    outbox = rawfiles.Outbox(tmp_path / "state" / "outbox")
    spool.Spool(outbox, tmp_path / "state", spool.Budget(1, 1), print).clean()
    assert (logs / "browser-node.err.log").read_bytes() == b""
    assert (logs / "browser-node.err.log.1").read_bytes() == b"0123456789"
    assert (logs / "browser-node.out.log").read_bytes() == b"small"
    assert (logs / "browser-node.jsonl").stat().st_size == 200


def test_own_temp_moves_the_temporary_folder_into_the_state(tmp_path, monkeypatch):
    monkeypatch.setattr(spool, "TEMP_MAX_CHARS", 4096)  # pytest's own folders are long
    monkeypatch.chdir(tmp_path)
    (tmp_path / "s").mkdir()  # the host's state folder
    before = tempfile.gettempdir()
    spool.own_temp(Path("s"))
    assert os.environ["TMPDIR"] == str(tmp_path.resolve() / "s" / "tmp")
    assert tempfile.gettempdir() == os.environ["TMPDIR"]
    assert os.environ[spool.SYSTEM_TEMP_ENV] == before
    assert (tmp_path / "s" / "tmp").is_dir()


def test_own_temp_keeps_a_temporary_folder_too_long_for_sockets(tmp_path, caplog):
    deep = tmp_path / ("d" * spool.TEMP_MAX_CHARS)
    with caplog.at_level(logging.WARNING, "atlas.browser.spool"):
        spool.own_temp(deep)
    assert "TMPDIR" not in os.environ or not os.environ["TMPDIR"].startswith(str(deep))
    assert "temporary folder not moved" in caplog.text


# --- the host: a refused run and the heartbeat ---------------------------------------------


async def test_a_host_on_a_full_disk_refuses_the_run_and_reports_it_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(spool, "disk_usage", lambda path: (95, 100))
    state = make_state(tmp_path)
    fake = Orchestrator({TOKENS[SHIFTER]: [browser_work(1, "amazon_pdp")]})
    server = TestServer(fake.app)
    await server.start_server()
    fleet = Fleet()
    host = BrowserHost(
        host_view(state), state, str(server.make_url("")), launch=fleet.launch, poll_interval=0.02
    )
    try:
        await serve_until(host, fake, lambda: 1 in fake.failed)
    finally:
        await server.close()
    token, error = fake.failed[1]
    assert token == TOKENS[SHIFTER] and error.startswith("disk_full: the disk is 95% full")
    assert fake.results == {} and fleet.browsers == []  # no browser started
    assert [line["percent"] for line in log_lines(state) if line["kind"] == "browser_disk_full"]


async def test_the_heartbeat_carries_the_drops_until_the_manager_took_them(tmp_path):
    beats, answers = [], iter([503, 200, 200])

    async def heartbeat(request):
        beats.append(await request.json())
        return web.json_response({}, status=next(answers))

    app = web.Application()
    app.router.add_post("/v1/heartbeat", heartbeat)
    server = TestServer(app)
    await server.start_server()
    taken = []

    class Reporting(NodeAgent):
        def heartbeat_report(self):
            if taken:
                return {}, lambda: None
            return {"outbox_dropped": {"bundles": 1}}, lambda: taken.append(True)

    agent = Reporting(
        NodeSettings(
            str(server.make_url("")),
            "tok",
            provider="p",
            product="q",
            region="browser",
            proxy_factory=None,
            work_dir=tmp_path,
        )
    )
    async with aiohttp.ClientSession() as agent.session:
        for _ in range(3):
            await agent.heartbeat()
    await server.close()
    assert ["outbox_dropped" in beat for beat in beats] == [True, True, False]
    assert taken == [True]
