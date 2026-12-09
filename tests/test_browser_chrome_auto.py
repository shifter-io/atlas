"""The browser mini's automatic Chrome update (browser/chrome_auto.py, CHROME-AUTO-UPDATE-1):
the decision, the canary gate, the update and its launch check, the restore, the marker and the
reports. Fakes only: chrome-update.sh, Chrome's --version, the launch check, Google's answer and
the manager are stand-ins; no test touches a real Chrome or a mini."""

from __future__ import annotations

import json
import os
import plistlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from browser_queue_cases import queue_document
from test_browser_settings import write

from atlas.browser import chrome, chrome_auto, spool
from atlas.browser.chrome_auto import NEVER, Job, Offer, due, follower_offer, in_window
from atlas.browser.settings import load_settings
from atlas.errors import UserError

OLD, MINOR, MAJOR, MAJOR2 = "158.0.8127.37", "158.0.8127.40", "159.0.8154.13", "159.0.8154.20"
T = datetime(2026, 12, 9, 10, 20, tzinfo=UTC)  # minute 20: a tick may change Chrome
HOUR = timedelta(hours=1)
UNTIL = str(int(T.replace(minute=50).timestamp()))  # no swap after minute 50 of T's hour


@pytest.mark.parametrize(
    ("minute", "open_"),
    [(12, False), (13, True), (30, True), (54, True), (55, False), (59, False), (0, False)],
)
def test_minutes_55_to_12_are_skipped(minute, open_):
    assert in_window(T.replace(minute=minute)) is open_


@pytest.mark.parametrize(
    ("minute", "second", "wait"), [(13, 0, 1800), (30, 0, 1200), (49, 30, 30), (54, 0, 0)]
)
def test_the_wait_ends_before_minute_50(minute, second, wait):
    assert chrome_auto.wait_seconds(T.replace(minute=minute, second=second)) == wait


def offer(version, age=48 * HOUR):
    return Offer(version, T - age, ("--expect-major-min", version))


@pytest.mark.parametrize(
    ("host", "offered", "last", "is_due"),
    [
        (OLD, offer(MAJOR, age=timedelta(0)), T, True),  # a newer major: at once
        (OLD, offer(MINOR), T - 25 * HOUR, True),  # a minor Stable for 48 h, a day after the last
        (OLD, offer(MINOR, age=23 * HOUR), NEVER, False),  # Stable for less than 24 h
        (OLD, offer(MINOR), T - 23 * HOUR, False),  # a minor already updated today
        (OLD, offer(OLD), NEVER, False),  # current
        (MINOR, offer(OLD), NEVER, False),  # newer than Stable
        (None, offer(MAJOR), NEVER, False),  # the host's Chrome unknown
        (OLD, None, NEVER, False),  # Stable unknown
    ],
)
def test_the_decision(host, offered, last, is_due):
    assert due(host, offered, last, T) is is_due


def test_a_follower_takes_the_canarys_version_only_once_counted():
    canary = {"version": MAJOR, "since": T.isoformat(), "counted": True}
    assert follower_offer(OLD, canary) == Offer(MAJOR, NEVER, ("--expect-major-min", MAJOR))
    assert follower_offer(MAJOR, canary | {"version": MAJOR2}) == Offer(
        MAJOR2, NEVER, ("--expect", MAJOR2)
    )
    for state in (canary | {"counted": False}, canary | {"version": None}, None, {}):
        assert follower_offer(OLD, state) is None
    assert follower_offer(OLD, canary | {"version": "159"}) is None


def releases(version, start):
    entry = {"version": version, "fraction": 1, "serving": {"startTime": start.isoformat()}}
    return {"releases": [entry]}


class Manager:
    """The orchestrator's two routes: reports kept, the canary's state given."""

    def __init__(self):
        self.reports, self.canary_state, self.down = [], None, False
        self.asked: list[str] = []

    async def report(self, report):
        if self.down:
            raise TimeoutError
        self.reports.append(report)

    async def canary(self, host):
        self.asked.append(host)
        if self.down:
            raise TimeoutError
        return self.canary_state


class Mini:
    """One host: its installed Chrome, chrome-update.sh and the launch check, faked."""

    def __init__(self, tmp_path, monkeypatch, host="browser-1", canary=None):
        doc = queue_document()
        if canary:
            doc["chrome_update"] = {"canary": canary}
        self.path = write(tmp_path, doc)
        self.settings = load_settings(self.path).host(host)
        self.state = tmp_path / "state"
        self.installed, self.previous, self.offered = OLD, None, MAJOR
        self.codes: list[int] = []
        self.run_swaps_on_error = False  # exit 1 after the swap (a version read that differs)
        self.calls: list[list[str]] = []
        self.checks: list[str] = []
        self.problems: dict[str, str] = {}
        self.manager = Manager()
        self.answer = releases(MAJOR, T - HOUR)
        monkeypatch.setattr(chrome, "detect", self.detect)

    def detect(self, executable):
        if self.installed is None:
            raise chrome.ChromeRefused("Chrome --version failed")
        return self.installed

    def run(self, argv):
        """chrome-update.sh: the next queued exit code, else a swap (or a restore)."""
        self.calls.append(argv[3:])
        code = self.codes.pop(0) if self.codes else 0
        swaps = code == 0 or (code == 1 and self.run_swaps_on_error)
        if swaps and "--restore" in argv:
            self.installed, self.previous = self.previous, self.installed
        elif swaps:
            self.previous, self.installed = self.installed, self.offered
        return code, f"exit {code}"

    async def check(self, settings, version):
        self.checks.append(version)
        return self.problems.get(version)

    def job(self):
        seams = {"run": self.run, "check": self.check, "fetch": lambda os_name: self.answer}
        return Job(self.settings, self.state, self.manager, **seams)

    async def tick(self, now=T):
        return await self.job().tick(now)

    def saved(self):
        return json.loads((self.state / "chrome-update" / "state.json").read_text())


@pytest.fixture
def mini(tmp_path, monkeypatch):
    return Mini(tmp_path, monkeypatch)


async def test_the_canary_takes_a_new_major_at_once_and_reports_it(mini):
    assert (await mini.tick()).startswith(f"updated Chrome {OLD} to {MAJOR}")
    assert mini.calls == [["--wait", "1800", "--until", UNTIL, "--expect-major-min", MAJOR]]
    assert mini.checks == [MAJOR] and mini.installed == MAJOR
    assert mini.manager.reports == [{"event": "updated", "from": OLD, "to": MAJOR}]
    assert mini.manager.asked == []  # the canary asks Google, not the manager
    saved = mini.saved()
    assert saved["last_update_at"] == T.isoformat() and saved["pending"] == []
    assert (await mini.tick(T + HOUR)).startswith("nothing due")  # current now


async def test_a_minor_waits_24_hours_and_then_once_a_day(mini):
    mini.offered = MINOR
    mini.answer = releases(MINOR, T - 23 * HOUR)
    assert (await mini.tick()).startswith("nothing due") and mini.calls == []
    assert (await mini.tick(T + 2 * HOUR)).startswith(f"updated Chrome {OLD} to {MINOR}")
    mini.offered = "158.0.8127.51"
    mini.answer = releases(mini.offered, T - 48 * HOUR)
    assert (await mini.tick(T + 3 * HOUR)).startswith("nothing due")  # one minor a day
    assert (await mini.tick(T + 27 * HOUR)).startswith(f"updated Chrome {MINOR} to 158.0.8127.51")


async def test_a_tick_after_minute_45_downloads_nothing(mini):
    """The swap must come by minute 50 (--until) and the download takes minutes: a tick with
    less than MIN_WAIT_S before it tries at the next one."""
    assert "too close to minute 50" in await mini.tick(T.replace(minute=46))
    assert mini.calls == []
    assert (await mini.tick(T.replace(minute=45))).startswith("updated")
    until = str(int(T.replace(minute=50).timestamp()))
    assert mini.calls == [["--wait", "300", "--until", until, "--expect-major-min", MAJOR]]


async def test_nothing_runs_in_minutes_55_to_12_or_while_stopped(mini):
    assert (await mini.tick(T.replace(minute=58))).startswith("minutes 55 to 12")
    # the tick made STATE/chrome-update: it writes its time first (CHROME-AUTO-UPDATE-2)
    (mini.state / "chrome-update" / "STOPPED").write_text("x")
    assert "remove" in await mini.tick()
    assert mini.calls == [] and mini.manager.reports == []


async def test_no_quiet_moment_or_another_offer_changes_nothing_and_is_not_reported(mini):
    mini.codes = [3, 4]
    assert "no quiet moment" in await mini.tick()
    assert "does not offer" in await mini.tick()
    assert mini.installed == OLD and mini.manager.reports == [] and mini.checks == []
    assert mini.saved()["hold"] == {"version": MAJOR, "until": (T + HOUR).isoformat()}
    assert (await mini.tick(T + HOUR / 2)).startswith("nothing due")  # a major: held an hour
    assert (await mini.tick(T + HOUR)).startswith("updated")


async def test_a_minor_the_installer_does_not_offer_is_held_for_6_hours(mini):
    mini.offered = MINOR
    mini.answer = releases(MINOR, T - 48 * HOUR)
    mini.codes = [4]
    assert "does not offer" in await mini.tick()
    assert (await mini.tick(T + 5 * HOUR)).startswith("nothing due")
    assert (await mini.tick(T + 7 * HOUR)).startswith("updated")
    assert len(mini.calls) == 2


async def test_an_update_that_changed_nothing_reports_after_3_in_a_row_and_never_stops(mini):
    mini.codes = [1, 1, 1, 1]
    for _ in range(4):
        assert "nothing changed" in await mini.tick()
    [report] = mini.manager.reports
    assert report["event"] == "failed" and report["step"] == "update"
    assert report["failures"] == 3 and report["stopped"] is False
    assert report["restore"] == "not needed"
    assert not (mini.state / "chrome-update" / "STOPPED").exists()
    assert (await mini.tick()).startswith("updated")
    assert mini.saved()["update_failures"] == 0


async def test_a_failed_launch_check_restores_and_pages_and_two_in_a_row_stop(mini):
    mini.problems[MAJOR] = "launch failed (UserAgentRefused: no)"
    assert f"restore restored {OLD}; check passed" in await mini.tick()
    assert mini.calls[1] == ["--restore", "--wait", "1800"]
    assert mini.installed == OLD and mini.checks == [MAJOR, OLD]
    restored, failed = mini.manager.reports
    check = f"restored {OLD}; check passed"
    assert restored == {"event": "restored", "from": MAJOR, "to": OLD, "check": check}
    assert failed["event"] == "failed" and failed["step"] == "check"
    assert failed["failures"] == 1 and failed["stopped"] is False
    assert failed["restore"] == check
    marker = mini.state / "chrome-update" / "STOPPED"
    assert not marker.exists()
    await mini.tick(T + HOUR)
    second = mini.manager.reports[-1]
    assert second["failures"] == 2 and second["stopped"] is True
    assert second["marker"] == str(marker) and marker.exists()
    assert "remove" in await mini.tick(T + 2 * HOUR)
    assert len(mini.calls) == 4  # nothing more after the marker


async def test_a_script_error_after_the_swap_still_runs_the_check(mini):
    """chrome-update.sh exits 1 after the swap ("installed Chrome reads ..."): the new Chrome is
    in place, so it is checked (and restored when it fails), never counted as nothing changed."""
    mini.codes = [1]
    mini.run_swaps_on_error = True
    assert (await mini.tick()).startswith(f"updated Chrome {OLD} to {MAJOR}")
    assert mini.checks == [MAJOR] and mini.saved()["update_failures"] == 0
    mini.codes, mini.problems[MAJOR2] = [1], "launch failed"
    mini.offered = mini.answer["releases"][0]["version"] = MAJOR2
    assert "restore restored" in await mini.tick(T + 25 * HOUR)  # and a failing one is restored


async def test_a_stopped_mini_still_sends_the_reports_that_say_so(mini):
    """The manager is down at the second failed check: its reports wait, and the next tick
    sends them although the marker is there (and in minutes 55 to 12)."""
    mini.problems[MAJOR] = "launch failed"
    await mini.tick()
    mini.manager.down = True
    await mini.tick(T + HOUR)
    assert (mini.state / "chrome-update" / "STOPPED").exists()
    assert [r["event"] for r in mini.manager.reports] == ["restored", "failed"]
    mini.manager.down = False
    assert "remove" in await mini.tick(T + 2 * HOUR)
    assert [r["event"] for r in mini.manager.reports[2:]] == ["restored", "failed"]
    assert mini.manager.reports[-1]["stopped"] is True and mini.saved()["pending"] == []
    mini.job().report("updated", **{"from": OLD, "to": MAJOR})  # one left waiting
    assert (await mini.tick(T.replace(minute=58))).startswith("minutes 55 to 12")
    assert mini.manager.reports[-1]["event"] == "updated"


async def test_removing_the_marker_counts_failed_checks_afresh(mini):
    mini.problems[MAJOR] = "launch failed"
    await mini.tick()
    await mini.tick(T + HOUR)
    marker = mini.state / "chrome-update" / "STOPPED"
    assert marker.exists()
    marker.unlink()  # a person resumes the mini
    await mini.tick(T + 2 * HOUR)
    third = mini.manager.reports[-1]
    assert third["failures"] == 1 and third["stopped"] is False and not marker.exists()


async def test_a_new_chrome_whose_version_cannot_be_read_counts_as_a_failed_check(mini):
    mini.offered = None  # the swap leaves a Chrome whose --version fails
    await mini.tick()
    failed = mini.manager.reports[-1]
    assert failed["reason"] == "its --version failed" and failed["to"] == MAJOR


async def test_a_busy_restore_is_tried_first_at_the_next_tick_even_in_minutes_55_to_12(mini):
    mini.problems[MAJOR] = "launch failed"
    mini.codes = [0, 3]
    assert "restore waits" in await mini.tick()
    assert mini.manager.reports == [] and mini.installed == MAJOR
    assert "restore restored" in await mini.tick(T.replace(minute=58))
    assert [r["event"] for r in mini.manager.reports] == ["restored", "failed"]
    assert "restore_pending" not in mini.saved()


async def test_a_failed_restore_is_reported(mini):
    mini.problems[MAJOR] = "launch failed"
    mini.codes = [0, 1]
    assert "restore failed: exit 1" in await mini.tick()
    [failed] = mini.manager.reports
    assert failed["restore"] == "failed: exit 1" and mini.installed == MAJOR


async def test_reports_the_manager_does_not_take_wait_for_the_next_tick(mini):
    mini.manager.down = True
    assert (await mini.tick()).startswith("updated")
    assert mini.manager.reports == [] and len(mini.saved()["pending"]) == 1
    mini.manager.down = False
    await mini.tick(T + HOUR)
    assert mini.manager.reports == [{"event": "updated", "from": OLD, "to": MAJOR}]
    assert mini.saved()["pending"] == []


async def test_a_follower_waits_for_the_canarys_counted_run(tmp_path, monkeypatch):
    follower = Mini(tmp_path, monkeypatch, host="browser-2")
    assert follower.settings.chrome_update.canary == "browser-1"  # the first host by default
    follower.manager.canary_state = {"version": MAJOR, "since": T.isoformat(), "counted": False}
    assert (await follower.tick()).startswith("nothing due") and follower.calls == []
    assert follower.manager.asked == ["browser-1"]
    follower.manager.canary_state["counted"] = True
    follower.offered = MAJOR2  # the installer moved on within the major: still taken
    assert (await follower.tick()).startswith(f"updated Chrome {OLD} to {MAJOR2}")
    assert follower.calls == [["--wait", "1800", "--until", UNTIL, "--expect-major-min", MAJOR]]


async def test_a_follower_takes_a_minor_exactly_and_waits_when_the_canary_is_unread(
    tmp_path, monkeypatch
):
    follower = Mini(tmp_path, monkeypatch, host="browser-3", canary="browser-2")
    follower.offered = MINOR
    follower.manager.canary_state = {"version": MINOR, "since": T.isoformat(), "counted": True}
    follower.manager.down = True
    assert (await follower.tick()).startswith("nothing due") and follower.calls == []
    follower.manager.down = False
    assert (await follower.tick()).startswith("updated")
    assert follower.calls == [["--wait", "1800", "--until", UNTIL, "--expect", MINOR]]
    assert follower.manager.asked == ["browser-2", "browser-2"]


def test_the_canary_must_name_a_host(tmp_path):
    doc = queue_document()
    doc["chrome_update"] = {"canary": "browser-9"}
    with pytest.raises(UserError, match="chrome_update.canary: must name a"):
        load_settings(write(tmp_path, doc))


class Handle:
    def __init__(self, identity):
        self.identity, self.closed = identity, False

    async def close(self):
        self.closed = True


def agent(major):
    return f"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/{major}.0.0.0 Safari/537.36"


@pytest.mark.parametrize(
    ("identity", "problem"),
    [
        ({"version": MAJOR, "user_agent": agent(159)}, None),
        ({"version": OLD, "user_agent": agent(158)}, f"launched Chrome {OLD}, not {MAJOR}"),
        ({"version": MAJOR, "user_agent": agent(158)}, "the user agent claims Chrome 158, not 159"),
    ],
)
async def test_the_launch_check_uses_the_nodes_launch_path(mini, monkeypatch, identity, problem):
    from atlas.browser import driver

    handle, seen = Handle(identity), []

    async def launch(executable, *, country, headless):
        seen.append((executable, country, headless))
        return handle

    monkeypatch.setattr(driver, "launch_chrome", launch)
    assert await chrome_auto.launch_check(mini.settings, MAJOR) == problem
    settings = mini.settings
    country, headless = settings.schedule.countries[0], settings.browser.headless
    expected = (settings.chrome.executable, country, headless)
    assert seen == [expected] and handle.closed


async def test_a_launch_that_fails_is_the_checks_answer(mini, monkeypatch):
    from atlas.browser import driver

    async def refused(executable, *, country, headless):
        raise driver.UserAgentRefused("the user agent cannot claim Chrome 159")

    monkeypatch.setattr(driver, "launch_chrome", refused)
    problem = await chrome_auto.launch_check(mini.settings, MAJOR)
    assert problem == "launch failed (UserAgentRefused: the user agent cannot claim Chrome 159)"


async def test_the_manager_client_calls_both_routes_with_the_nodes_token():
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    seen = []

    async def report(request):
        seen.append((request.headers["Authorization"], await request.json()))
        return web.json_response({"ok": True})

    async def canary(request):
        seen.append((request.headers["Authorization"], request.query["host"]))
        return web.json_response({"version": None})

    app = web.Application()
    app.router.add_post("/v1/chrome-update", report)
    app.router.add_get("/v1/chrome-canary", canary)
    async with TestServer(app) as server:
        manager = chrome_auto.Manager(str(server.make_url("/")), "token", True)
        await manager.report({"event": "updated"})
        assert await manager.canary("browser-1") == {"version": None}
    assert seen == [("Bearer token", {"event": "updated"}), ("Bearer token", "browser-1")]


def test_run_script_gives_the_exit_status_and_the_last_line(capsys):
    code, last = chrome_auto.run_script(["/bin/sh", "-c", "echo first; echo last >&2; exit 3"])
    assert (code, last) == (3, "last")
    assert "first" in capsys.readouterr().out


def test_the_command_reads_the_first_networks_token_and_ticks_once(mini, monkeypatch, capsys):
    import argparse

    token = mini.state / "networks" / "example-10.residential" / "node.token"
    token.parent.mkdir(parents=True)
    token.write_text("secret-token\n")
    token.chmod(0o600)
    ticks = []

    async def tick(self, now):
        ticks.append((self.host, self.manager.headers, self.manager.base))
        return "nothing due"

    monkeypatch.setattr(Job, "tick", tick)
    monkeypatch.setattr(spool, "TEMP_MAX_CHARS", 4096)  # pytest's own folders are long
    kept = mini.state / "tmp" / "a-running-profile"
    kept.mkdir(parents=True)
    args = argparse.Namespace(
        settings=mini.path,
        state=mini.state,
        host="browser-1",
        orchestrator="http://127.0.0.1:9/",
        ca_file=None,
        client_cert=None,
        client_key=None,
    )
    assert chrome_auto.dispatch(args) == 0
    assert ticks == [("browser-1", {"Authorization": "Bearer secret-token"}, "http://127.0.0.1:9")]
    assert capsys.readouterr().out == "chrome-auto: nothing due\n"
    # CHROME-AUTO-UPDATE-2: as a daemon, its temporary files go to the node's STATE/tmp, which
    # it never empties (the node's own browsers use it).
    assert os.environ["TMPDIR"] == str(mini.state.resolve() / "tmp") and kept.is_dir()
    with pytest.raises(UserError, match="go together"):
        chrome_auto.dispatch(argparse.Namespace(**vars(args) | {"client_cert": "c"}))
    token.unlink()
    with pytest.raises(UserError, match="node token not read"):
        chrome_auto.dispatch(args)


# --- CHROME-AUTO-UPDATE-2: the system LaunchDaemon and the updater's own heartbeat --------------

LAUNCHD = Path(__file__).resolve().parents[1] / "configs" / "launchd"


def plist(name):
    return plistlib.loads((LAUNCHD / name).read_bytes())


def test_the_daemon_template_runs_as_the_nodes_user_with_the_nodes_arguments():
    """The default (a system LaunchDaemon) parses as a plist (plistlib, as `plutil -lint`), runs
    as the node's user with its HOME, every 15 minutes, with the browser node's arguments and
    its logs under STATE/logs."""
    daemon, agent = (
        plist("io.atlas.chrome-update.daemon.plist.example"),
        plist("io.atlas.chrome-update.plist.example"),
    )
    node = plist("io.atlas.browser-node.plist.example")
    assert daemon["Label"] == agent["Label"] == "io.atlas.chrome-update"
    assert daemon["UserName"] == "__USER__"
    assert daemon["EnvironmentVariables"] == {
        "HOME": "/Users/__USER__",
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
    }
    assert (daemon["StartInterval"], daemon["RunAtLoad"]) == (900, False)
    arguments = daemon["ProgramArguments"]
    assert arguments[1] == "browser-chrome-update" and arguments == agent["ProgramArguments"]
    assert [arguments[0], *arguments[2:]] == [
        node["ProgramArguments"][0],
        *node["ProgramArguments"][2:],
    ]
    assert daemon["StandardOutPath"] == "__STATE__/logs/chrome-update.out.log"
    assert daemon["StandardErrorPath"] == "__STATE__/logs/chrome-update.err.log"
    assert "UserName" not in agent  # the GUI-session alternative runs in its user's own domain


async def test_every_tick_writes_its_time_first(mini):
    """last_tick, whatever the tick then does: minutes 55 to 12, stopped, a restore pending,
    an update."""
    assert chrome_auto.tick_report(mini.state) == {}  # never ticked: no heartbeat field
    late = T.replace(minute=58)
    assert (await mini.tick(late)).startswith("minutes 55 to 12")
    assert mini.saved()["last_tick"] == late.isoformat()
    (mini.state / "chrome-update" / "STOPPED").write_text("x")
    assert "remove" in await mini.tick(T)
    assert chrome_auto.tick_report(mini.state) == {"chrome_update_tick": T.isoformat()}
    (mini.state / "chrome-update" / "STOPPED").unlink()
    mini.codes = [0, 3]  # the update swaps; its restore finds no quiet moment
    mini.problems[MAJOR] = "launch failed"
    assert "waits for a quiet moment" in await mini.tick(T + HOUR)
    assert mini.saved()["restore_pending"]
    assert (await mini.tick(T + 2 * HOUR)).startswith(f"launch check of {MAJOR} failed")
    assert mini.saved()["last_tick"] == (T + 2 * HOUR).isoformat()


async def test_a_tick_leaves_the_nodes_temporary_files_alone(mini):
    """STATE/tmp holds the running node's browser profiles: the job only points its own
    temporary files there, it never empties it."""
    profile = mini.state / "tmp" / "playwright_chromiumdev_profile-x" / "Default"
    profile.mkdir(parents=True)
    (profile / "Preferences").write_text("{}")
    assert (await mini.tick()).startswith("updated")
    assert (profile / "Preferences").read_text() == "{}"


def test_tick_report_ignores_an_unreadable_state(tmp_path):
    folder = tmp_path / "chrome-update"
    folder.mkdir()
    for text in ("not json", "[]", '{"last_tick": 5}', "{}"):
        (folder / "state.json").write_text(text)
        assert chrome_auto.tick_report(tmp_path) == {}


def test_the_browser_nodes_heartbeat_carries_the_tick(tmp_path):
    """BrowserAgent.heartbeat_report: the spool's fields and what to call once sent, plus the
    updater's last tick."""
    from types import SimpleNamespace

    from atlas.browser.node import BrowserAgent

    folder = tmp_path / "chrome-update"
    folder.mkdir()
    (folder / "state.json").write_text(json.dumps({"last_tick": T.isoformat()}))
    sent = []

    def report(network):
        return {"disk_high": {"percent": 85.0}}, lambda: sent.append(network)

    host = SimpleNamespace(state=tmp_path, spool=SimpleNamespace(report=report))
    agent = SimpleNamespace(browser_host=host, network=SimpleNamespace(name="example-10"))
    fields, done = BrowserAgent.heartbeat_report(agent)
    assert fields == {"disk_high": {"percent": 85.0}, "chrome_update_tick": T.isoformat()}
    done()
    assert sent == ["example-10"]
