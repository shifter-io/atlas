"""The browser mini's automatic Chrome update (`atlas browser-chrome-update`, CHROME-AUTO-UPDATE-1;
docs/browser.html, Keeping Chrome current).

A launchd agent of the node's own user runs one tick every 15 minutes
(configs/launchd/io.atlas.chrome-update.plist.example). A tick does nothing in minutes 55 to 12
of the hour, nor while the marker STATE/chrome-update/STOPPED exists, except send the reports
still waiting (which it does first in every tick). Otherwise:

- The canary ([chrome_update] canary, by default the first [[host]]) reads Google's Stable
  releases with chrome_current's majority rule (stable_release). A newer major is due at once.
  A newer version of the same major is due once Google has served it to most users for
  24 hours, and at most one such update per host per day. It installs what Google's installer
  offers of that major from that version on.
- Every other host follows the canary: the manager says which version the canary runs, and
  whether a CURRENT_CHROME run has been done on it since (GET /v1/chrome-canary). It takes
  that major from that version on (a new major, --expect-major-min) or exactly that version (a
  minor, --expect, at most once a day). A version the installer does not offer is asked for
  again after HOLD (a minor) or HOLD_MAJOR (a new major).

The update is scripts/chrome-update.sh, with its checks and its quiet moment. No swap after
minute 50 (--until, whatever the download took), and none from a tick after minute 45.
Then the launch check runs: one profile of the new Chrome through the node's own launch path
(driver.launch_chrome). It loads the local check page and its user agent must claim the new
major.
A failed check restores the previous Chrome (--restore, never held by the minutes rule: the
Chrome it replaces failed) and checks that one too. Two failed checks in a row write the
marker; once a person removes it, failed checks are counted afresh. An update that changed
nothing (the download or a signature check failed) is reported once, after DOWNLOAD_REPORT of
them in a row, and never writes the marker.

Every report goes to the manager (POST /v1/chrome-update, orchestrator/chrome_updates.py) and
waits in STATE/chrome-update/state.json until it is taken.

The job runs as a system LaunchDaemon of the node's user (CHROME-AUTO-UPDATE-2,
configs/launchd/io.atlas.chrome-update.daemon.plist.example): it needs no GUI login session, only
HOME and write access to the Chrome app; its temporary files (chrome-update.sh's download, the
launch check's profile) go to the node's STATE/tmp (spool.own_temp, which never empties it).
Every tick first writes `last_tick` to state.json; the browser node carries it in its heartbeat
(tick_report, `chrome_update_tick`), and the manager raises browser_chrome_updater_stale when it
is more than a day old (orchestrator/node_reports.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiohttp

from .. import node_beat
from ..errors import UserError
from ..node import read_token
from ..node_tls import client_tls
from . import chrome, chrome_current, spool
from .driver import host_os
from .settings import BrowserSettings, load_settings

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "chrome-update.sh"
FIRST_MINUTE, LAST_MINUTE = 13, 54  # a tick outside these minutes of the hour does nothing
SWAP_BY_MINUTE = 50  # no swap after this minute (--until): the launch check ends before 55
MIN_WAIT_S = 300  # a tick with less time before it downloads nothing
WAIT_S = 1800
DAY = timedelta(hours=24)
HOLD = timedelta(hours=6)  # a minor the installer does not offer is asked for again after this
HOLD_MAJOR = timedelta(hours=1)  # and a new major (its download is not repeated every tick)
STOP_AFTER = 2  # failed launch checks in a row
DOWNLOAD_REPORT = 3  # failed updates that changed nothing, in a row
CHECK_TIMEOUT_S = 180
NEVER = datetime.min.replace(tzinfo=UTC)
MANAGER_ERRORS = (aiohttp.ClientError, TimeoutError, ValueError)


@dataclass(frozen=True, slots=True)
class Offer:
    """A version this host may take: since when it counts for the 24 hours of a minor, and
    chrome-update.sh's argument naming what it may install."""

    version: str
    since: datetime
    flag: tuple[str, str]


def major(version: str) -> int:
    return chrome_current.version_key(version)[0]


def in_window(now: datetime) -> bool:
    """Whether a tick may change Chrome now: never in minutes 55 to 12 of the hour."""
    return FIRST_MINUTE <= now.minute <= LAST_MINUTE


def wait_seconds(now: datetime) -> int:
    """The update's wait for a quiet moment: WAIT_S at most, ending before SWAP_BY_MINUTE."""
    return max(0, min(WAIT_S, int((swap_by(now) - now).total_seconds())))


def swap_by(now: datetime) -> datetime:
    """The update's --until: no swap after SWAP_BY_MINUTE of this hour, whatever the download
    and the checks before the wait took."""
    return now.replace(minute=SWAP_BY_MINUTE, second=0, microsecond=0)


def due(host: str | None, offer: Offer | None, last_update: datetime, now: datetime) -> bool:
    """Whether the host's Chrome `host` takes `offer` now: a newer major at once; a newer
    version of the same major once it counted for 24 hours, and a day after the last update."""
    if host is None or offer is None:
        return False
    if chrome_current.version_key(offer.version) <= chrome_current.version_key(host):
        return False
    if major(offer.version) > major(host):
        return True
    return now - offer.since >= DAY and now - last_update >= DAY


def canary_offer(answer: Any) -> Offer | None:
    """The canary's offer: Google's Stable (stable_release), that major from that version on."""
    found = chrome_current.stable_release(answer)
    if found is None:
        return None
    version, since = found
    return Offer(version, since, ("--expect-major-min", version))


def follower_offer(host: str | None, canary: Any) -> Offer | None:
    """Another host's offer: the canary's version once a CURRENT_CHROME run was done on it; a
    new major from that version on, a minor exactly."""
    if not isinstance(canary, dict) or canary.get("counted") is not True:
        return None
    version = canary.get("version")
    if not isinstance(version, str) or not chrome_current.FULL_VERSION.fullmatch(version):
        return None
    new_major = host is not None and major(version) > major(host)
    return Offer(version, NEVER, ("--expect-major-min" if new_major else "--expect", version))


async def launch_check(settings: BrowserSettings, version: str) -> str | None:
    """None when Chrome `version` passes the launch check, else why it does not: one profile
    through the node's own launch path, the local check page, the user agent's major."""
    from . import driver

    try:
        async with asyncio.timeout(CHECK_TIMEOUT_S):
            handle = await driver.launch_chrome(
                settings.chrome.executable,
                country=settings.schedule.countries[0],
                headless=settings.browser.headless,
            )
    except Exception as exc:  # boundary: any launch failure is the check's answer
        return f"launch failed ({type(exc).__name__}: {str(exc)[:200]})"
    identity = handle.identity
    with contextlib.suppress(Exception):  # boundary: a failed close leaves the answer as it is
        await handle.close()
    if identity.get("version") != version:
        return f"launched Chrome {identity.get('version')}, not {version}"
    claimed = chrome.user_agent_major(identity.get("user_agent"))
    if claimed != major(version):
        return f"the user agent claims Chrome {claimed}, not {major(version)}"
    return None


class Manager:
    """The orchestrator's two Chrome update routes, with one network's node token."""

    def __init__(self, base: str, token: str, tls: Any) -> None:
        self.base, self.tls = base.rstrip("/"), tls
        self.headers = {"Authorization": f"Bearer {token}"}

    async def call(self, method: str, path: str, **options: Any) -> Any:
        timeout = aiohttp.ClientTimeout(total=30)
        connector = node_beat.connector(self.tls, limit=1)
        async with (
            aiohttp.ClientSession(timeout=timeout, connector=connector) as session,
            session.request(method, self.base + path, headers=self.headers, **options) as answer,
        ):
            answer.raise_for_status()
            return await answer.json()

    async def canary(self, host: str) -> Any:
        return await self.call("GET", "/v1/chrome-canary", params={"host": host})

    async def report(self, report: dict[str, Any]) -> None:
        await self.call("POST", "/v1/chrome-update", json=report)


def run_script(argv: list[str]) -> tuple[int, str]:
    """chrome-update.sh's exit status and its last line (its output goes to the job's log)."""
    done = subprocess.run(argv, capture_output=True, text=True, check=False)
    output = done.stdout + done.stderr
    print(output, end="")
    lines = output.strip().splitlines()
    return done.returncode, lines[-1] if lines else ""


class Job:
    """One tick of one host, its state in STATE/chrome-update/."""

    def __init__(self, settings: BrowserSettings, state: Path, manager: Any, **seams: Any):
        self.settings, self.state, self.manager = settings, state, manager
        self.host = settings.hosts[0].name
        self.dir = state / "chrome-update"
        self.marker = self.dir / "STOPPED"
        self.run = seams.get("run", run_script)
        self.check = seams.get("check", launch_check)
        self.fetch = seams.get("fetch", chrome_current.fetch_answer)
        self.saved = self._load()

    def _load(self) -> dict[str, Any]:
        try:
            saved = json.loads((self.dir / "state.json").read_text())
        except (OSError, ValueError):
            return {}
        return saved if isinstance(saved, dict) else {}

    def save(self) -> None:
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = self.dir / "state.json.tmp"
        temporary.write_text(json.dumps(self.saved, sort_keys=True))
        os.replace(temporary, self.dir / "state.json")

    def installed(self) -> str | None:
        try:
            return chrome.detect(self.settings.chrome.executable)
        except chrome.ChromeRefused:
            return None

    def script(self, *args: str) -> tuple[int, str]:
        return self.run([str(SCRIPT), "--state", str(self.state), *args])

    def report(self, event: str, **fields: Any) -> None:
        self.saved.setdefault("pending", []).append({"event": event, **fields})
        self.save()

    async def flush(self) -> None:
        """Send the waiting reports in order; one the manager does not take waits."""
        pending = self.saved.get("pending", [])
        while pending:
            try:
                await self.manager.report(pending[0])
            except MANAGER_ERRORS as exc:
                print(f"report not sent ({type(exc).__name__}); kept for the next tick")
                return
            pending.pop(0)
            self.save()

    async def tick(self, now: datetime) -> str:
        """One tick (see the module doc); what it did, as one line."""
        self.saved["last_tick"] = now.isoformat()  # first: a stopped or idle job still ticks
        self.save()
        if self.saved.get("restore_pending"):
            return await self.restore(self.saved.pop("restore_pending"))
        await self.flush()  # first: a stopped mini still sends the reports that say so
        if not in_window(now):
            return "minutes 55 to 12: nothing changes now"
        if self.marker.exists():
            return f"stopped after failed launch checks: remove {self.marker} to resume"
        if self.saved.get("failures", 0) >= STOP_AFTER:
            self.saved["failures"] = 0  # a person removed the marker: counted afresh
        host = self.installed()
        offer = await self.offer(host)
        last = datetime.fromisoformat(self.saved.get("last_update_at", NEVER.isoformat()))
        if not due(host, offer, last, now) or self.held(offer, now):
            return f"nothing due (Chrome {host}, offer {offer.version if offer else None})"
        return await self.update(host, offer, now)

    async def offer(self, host: str | None) -> Offer | None:
        canary = self.settings.chrome_update.canary
        if canary == self.host:
            return canary_offer(await asyncio.to_thread(self.fetch, host_os()))
        try:
            return follower_offer(host, await self.manager.canary(canary))
        except MANAGER_ERRORS as exc:
            print(f"canary {canary} not read ({type(exc).__name__})")
            return None

    def held(self, offer: Offer, now: datetime) -> bool:
        hold = self.saved.get("hold") or {}
        until = hold.get("until") if hold.get("version") == offer.version else None
        return until is not None and now < datetime.fromisoformat(until)

    async def update(self, host: str, offer: Offer, now: datetime) -> str:
        if wait_seconds(now) < MIN_WAIT_S:
            return f"too close to minute {SWAP_BY_MINUTE}; tried again at the next tick"
        until = str(int(swap_by(now).timestamp()))
        args = ("--wait", str(wait_seconds(now)), "--until", until, *offer.flag)
        code, out = await asyncio.to_thread(self.script, *args)
        if code == 3:
            return "no quiet moment; tried again at the next tick"
        if code == 4:
            hold = HOLD if major(offer.version) == major(host) else HOLD_MAJOR
            self.saved["hold"] = {"version": offer.version, "until": (now + hold).isoformat()}
            self.save()
            return f"the installer does not offer {offer.version} now: {out}"
        new = self.installed()
        if code != 0 and new == host:
            return self.update_failed(host, offer.version, out)
        if new == host:
            return f"nothing installed: {out}"
        problem = "its --version failed" if new is None else await self.check(self.settings, new)
        if problem is not None:
            return await self.check_failed(host, new or offer.version, problem, now)
        self.saved.update(last_update_at=now.isoformat(), failures=0, update_failures=0)
        self.report("updated", **{"from": host, "to": new})
        await self.flush()
        return f"updated Chrome {host} to {new}; launch check passed"

    def update_failed(self, host: str, version: str, out: str) -> str:
        """An update that changed nothing: reported once, after DOWNLOAD_REPORT in a row."""
        count = self.saved.get("update_failures", 0) + 1
        self.saved["update_failures"] = count
        self.save()
        if count == DOWNLOAD_REPORT:  # once: the open alert stands until a person reads it
            fields = {"from": host, "to": version, "step": "update", "reason": out[-300:]}
            self.report("failed", **fields, restore="not needed", failures=count, stopped=False)
        return f"update failed ({count} in a row), nothing changed: {out}"

    async def check_failed(self, host: str, new: str, problem: str, now: datetime) -> str:
        """A failed launch check: counted, the marker at STOP_AFTER, then the restore."""
        failures = self.saved.get("failures", 0) + 1
        self.saved["failures"] = failures
        stopped = failures >= STOP_AFTER
        if stopped:
            self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.marker.write_text(f"{now.isoformat()} Chrome {new}: {problem}\n")
        failed = {"from": host, "to": new, "step": "check", "reason": problem}
        failed |= {"failures": failures, "stopped": stopped, "marker": str(self.marker)}
        return await self.restore(failed)

    async def restore(self, failed: dict[str, Any]) -> str:
        """--restore after a failed check, then the same check on the restored Chrome. With no
        quiet moment the restore waits for the next tick, which tries it first."""
        code, out = await asyncio.to_thread(self.script, "--restore", "--wait", str(WAIT_S))
        if code == 3:
            self.saved["restore_pending"] = failed
            self.save()
            return "the restore waits for a quiet moment; tried again at the next tick"
        result = f"failed: {out[-300:]}"
        restored = self.installed() if code == 0 else None
        if restored is not None:
            problem = await self.check(self.settings, restored)
            result = f"restored {restored}; check " + (problem or "passed")
            self.report("restored", **{"from": failed["to"], "to": restored, "check": result})
        self.report("failed", **failed, restore=result)
        await self.flush()
        return f"launch check of {failed['to']} failed ({failed['reason']}); restore {result}"


def tick_report(state: Path) -> dict[str, Any]:
    """The browser node's heartbeat field: the job's last tick as {"chrome_update_tick": <UTC
    ISO time>}; {} when the job never ticked on this host (or its state is unreadable)."""
    try:
        saved = json.loads((state / "chrome-update" / "state.json").read_text())
    except (OSError, ValueError):
        return {}
    tick = saved.get("last_tick") if isinstance(saved, dict) else None
    return {"chrome_update_tick": tick} if isinstance(tick, str) else {}


def register(commands) -> None:
    parser = commands.add_parser(
        "browser-chrome-update", help="One tick of the browser mini's automatic Chrome update"
    )
    parser.add_argument("--settings", type=Path, required=True, help="Settings file (schema 2)")
    parser.add_argument("--state", type=Path, required=True, help="Host state directory")
    parser.add_argument("--host", required=True, help="Logical host name (browser-<n>)")
    parser.add_argument("--orchestrator", required=True, help="Orchestrator base URL")
    parser.add_argument("--ca-file", help="PEM certificate to trust alone (the manager's)")
    parser.add_argument("--client-cert", help="Owner-only PEM client certificate (browser port)")
    parser.add_argument("--client-key", help="Owner-only PEM key of --client-cert")


def dispatch(args) -> int:
    settings = load_settings(args.settings).host(args.host)
    state = args.state.expanduser()
    spool.own_temp(state)  # the node's STATE/tmp, not a daemon's /tmp; never emptied here
    if bool(args.client_cert) != bool(args.client_key):
        raise UserError("--client-cert and --client-key go together")
    client = (args.client_cert, args.client_key) if args.client_cert else None
    provider, product = settings.hosts[0].networks[0].split("/")
    try:
        token = read_token(state / "networks" / f"{provider}.{product}" / "node.token")
    except (OSError, ValueError) as exc:
        raise UserError(f"node token not read ({type(exc).__name__})") from None
    tls = client_tls(args.orchestrator, args.ca_file, client)
    job = Job(settings, state, Manager(args.orchestrator, token, tls))
    print(f"chrome-auto: {asyncio.run(job.tick(datetime.now(UTC)))}")
    return 0
