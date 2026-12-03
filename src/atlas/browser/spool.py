"""The browser host's disk budget (MINI-DISK-1; docs/browser.html, Disk budget).

docs/browser.html maps what a host keeps on its disk and when each kind goes. This module
bounds the kinds that could grow without end:

- The outbox is a bounded spool. Its bundles exist nowhere else yet: the manager archives a
  bundle (Spaces) before it confirms it, and only that confirmation deletes one
  (rawfiles.Outbox). trim drops bundles only to stay within the budget, always the oldest
  first: marked ones (.conflict, .rejected: refused by the manager, never sent again) before
  pending ones, each oldest slot first, so the newest measurements are the last to go. A bundle
  goes when it was sealed more than `[outbox] max_age_hours` ago, while the outbox holds more than
  `max_pending_gb`, and while the disk is above START_PERCENT when dropping can bring it below.
  Each drop is a warning and a `browser_outbox_dropped` JSON line, counted in the hour line
  and reported to the manager with its network's next heartbeat (report()). Drops for the disk
  level that free no disk space (local snapshots, purgeable space) pause for an hour or until
  the disk is below START_PERCENT again, so the outbox is never emptied for nothing.
- The launchd log files (`logs/*.log`, standard output and error) are capped at LOG_CAP bytes:
  the last LOG_KEEP bytes move to `<name>.1` and the file is emptied.
- The browsers' temporary files: own_temp() points the process's temporary folder (TMPDIR,
  inherited by Playwright and the browsers) at `<state>/tmp`, which sweep() empties at host
  start, before any browser launched; it also removes what an older version left in the
  system's temporary folder under the names this code and Playwright use, older than STALE_S.
- guard(), before a run starts: above START_PERCENT, a cleanup pass (clean()); still above,
  the run is refused (DiskFull) and reported failed with the reason.
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..node import RunRefused
from . import rawfiles
from .rawfiles_seal import _write

log = logging.getLogger(__name__)

# A run starts at or below it; the mini's watchdog pages above 85% and clears at 80% again.
START_PERCENT = 80
LOG_CAP, LOG_KEEP = 64 << 20, 8 << 20
STALE_S = 3600.0
STUCK_S = 3600.0  # how long drops for the disk level pause after freeing nothing
TEMP_DIR = "tmp"
# Chrome's sockets live in the temporary folder and must fit 104 bytes on macOS.
TEMP_MAX_CHARS = 60
SYSTEM_TEMP_ENV = "ATLAS_SYSTEM_TMPDIR"
# The temporary folders this code (driver.PROFILE_PREFIX) and Playwright make per browser.
TEMP_PREFIXES = (
    "atlas-chrome-",
    "playwright_firefoxdev_profile-",
    "playwright_chromiumdev_profile-",
    "playwright-artifacts-",
)
REASONS = {
    "age": "sealed more than [outbox] max_age_hours ago",
    "size": "the outbox is above [outbox] max_pending_gb",
    "disk": f"the disk is above {START_PERCENT}%",
}

Usage = Callable[[Path], tuple[int, int]]
Report = tuple[dict[str, Any], Callable[[], None]]


class DiskFull(RunRefused):
    """The disk stayed above START_PERCENT after a cleanup pass: the run does not start."""


@dataclass(frozen=True, slots=True)
class Budget:
    max_bytes: int
    max_age_s: float
    percent: int = START_PERCENT

    @classmethod
    def of(cls, outbox: Any) -> Budget:
        """The settings' [outbox] budget."""
        return cls(int(outbox.max_pending_gb * rawfiles.GB), outbox.max_age_hours * 3600)


def disk_usage(path: Path) -> tuple[int, int]:
    """(used, used + available) bytes of the file system of `path`, as df counts its percent."""
    _, used, free = shutil.disk_usage(path)
    return used, used + free


def own_temp(state: Path) -> None:
    """Point this process's temporary folder, and so its browsers', at `<state>/tmp`; kept as
    it is when that path is too long for the browsers' sockets."""
    folder = Path(state).resolve() / TEMP_DIR
    if len(str(folder)) > TEMP_MAX_CHARS:
        log.warning("temporary folder not moved: its path is over %d characters", TEMP_MAX_CHARS)
        return
    folder.mkdir(mode=0o700, exist_ok=True)
    os.environ[SYSTEM_TEMP_ENV] = tempfile.gettempdir()
    os.environ["TMPDIR"] = str(folder)
    tempfile.tempdir = None


def _age_s(bundle: rawfiles.Bundle, now: float) -> float:
    """How long ago the bundle was sealed (its tar.gz written); 0 when unreadable."""
    try:
        return now - bundle.archive.stat().st_mtime
    except OSError:
        return 0.0


def _remove(paths: Iterable[Path]) -> int:
    removed = 0
    for path in paths:
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
            removed += 1
        except OSError as exc:
            log.warning("temporary %s not removed (%s)", path.name, type(exc).__name__)
    return removed


def _stale(root: Path, cutoff: float) -> list[Path]:
    """Entries of `root` named like TEMP_PREFIXES and last changed before `cutoff`."""
    found = []
    for path in root.iterdir():
        try:
            if path.name.startswith(TEMP_PREFIXES) and path.lstat().st_mtime < cutoff:
                found.append(path)
        except OSError:
            continue
    return found


def _cap(path: Path, size: int) -> None:
    with path.open("rb") as stream:
        stream.seek(size - LOG_KEEP)
        tail = stream.read(LOG_KEEP)
    _write(path.with_name(path.name + ".1"), tail)
    os.truncate(path, 0)
    log.warning("log %s held %d bytes: its last %d are in its .1", path.name, size, LOG_KEEP)


def _nothing() -> None:
    return None


class Spool:
    """The outbox as a bounded spool and the host's cleanup pass (module docstring). `busy`
    gives the run ids being sealed or sent, which no trim touches; `write` the host log's."""

    def __init__(
        self,
        outbox: rawfiles.Outbox,
        state: Path,
        budget: Budget,
        write: Callable[[dict[str, Any]], None],
        busy: Callable[[], set[str]] = set,
    ) -> None:
        self.outbox, self.state, self.budget = outbox, Path(state), budget
        self.write, self.busy = write, busy
        self.temp = self.state / TEMP_DIR
        system = os.environ.get(SYSTEM_TEMP_ENV)
        self.system_temp = Path(system) if system else None  # only after own_temp()
        self.usage: Usage = disk_usage
        self.clock = time.time
        self.hour = {"dropped": 0, "dropped_bytes": 0}
        self._unreported: dict[str, list[rawfiles.Bundle]] = {}
        self._lock = threading.Lock()
        # Drops for the disk level that freed no disk space (local snapshots, purgeable space,
        # or a run writing meanwhile) pause them for STUCK_S, or until the disk is below.
        self._disk_stuck = -float("inf")  # clock() until which they pause
        self._size_freed = 0

    def percent(self) -> float:
        used, size = self.usage(self.state)
        return 100 * used / size if size else 0.0

    def clean(self) -> int:
        """Every outbox pass's and guard()'s cleanup: logs capped, the outbox trimmed; the
        bytes of the bundles dropped."""
        self.cap_logs()
        with self._lock:
            return self._trim()

    def guard(self) -> None:
        """Before a run starts: above the start level, a cleanup pass; still above, DiskFull."""
        if self.percent() <= self.budget.percent:
            return
        freed = self.clean()
        percent = self.percent()
        if percent > self.budget.percent:
            self.write({"kind": "browser_disk_full", "at": _now(), "percent": round(percent, 1)})
            raise DiskFull(
                f"disk_full: the disk is {percent:.0f}% full, above the {self.budget.percent}% "
                f"a run starts at, after a cleanup pass that freed {freed} bytes"
            )

    def sweep(self) -> None:
        """At host start, before any browser: `<state>/tmp` emptied, an older version's
        browser folders in the system's temporary folder removed, then clean()."""
        removed = _remove(list(self.temp.iterdir())) if self.temp.is_dir() else 0
        if self.system_temp is not None and self.system_temp.is_dir():
            removed += _remove(_stale(self.system_temp, self.clock() - STALE_S))
        if removed:
            log.warning("browser_temp_swept: %d leftover temporary folders removed", removed)
        self.clean()

    def cap_logs(self) -> None:
        for path in sorted((self.state / "logs").glob("*.log")):
            try:
                size = path.stat().st_size
                if size > LOG_CAP:
                    _cap(path, size)
            except OSError as exc:
                log.warning("log %s not capped (%s)", path.name, type(exc).__name__)

    def hour_stats(self) -> dict[str, int]:
        """The hour line's drops since the last one; resets them."""
        with self._lock:
            stats, self.hour = self.hour, {"dropped": 0, "dropped_bytes": 0}
        return stats

    def report(self, network: str) -> Report:
        """The heartbeat field of `network`'s drops not reported yet, and what to call once the
        manager took it ({} when there are none)."""
        with self._lock:
            dropped = list(self._unreported.get(network, ()))
        if not dropped:
            return {}, _nothing
        slots = sorted(bundle.slot for bundle in dropped)
        total = sum(bundle.bytes for bundle in dropped)
        field = {"bundles": len(dropped), "bytes": total}
        field |= {"oldest_slot": slots[0], "newest_slot": slots[-1]}

        def sent() -> None:
            with self._lock:
                del self._unreported[network][: len(dropped)]

        return {"outbox_dropped": field}, sent

    def _queue(self) -> list[tuple[rawfiles.Bundle, bool]]:
        """Every bundle not busy with whether it is marked: marked ones first, each oldest
        first."""
        busy = self.busy()
        found = [
            (bundle, self.outbox.marker(bundle) is not None)
            for bundle in self.outbox.bundles()
            if bundle.run_id not in busy
        ]
        return [entry for entry in found if entry[1]] + [entry for entry in found if not entry[1]]

    def _trim(self) -> int:
        now, freed, young = self.clock(), 0, []
        for bundle, marked in self._queue():
            if _age_s(bundle, now) > self.budget.max_age_s:
                freed += self._drop(bundle, marked, "age")
            else:
                young.append((bundle, marked))
        used, size = self.usage(self.state)
        need = max(0, used - size * self.budget.percent // 100)
        if need <= 0:
            self._disk_stuck = -float("inf")
        held = sum(bundle.bytes for bundle, _ in young)
        if need > held or self.clock() < self._disk_stuck:
            need = 0  # dropping cannot bring the disk below: guard() refuses runs instead
        disk = self._trim_young(young, held, need)
        if disk:
            self._check_freed(used, disk)
        return freed + disk + self._size_freed

    def _trim_young(self, young: list[tuple[rawfiles.Bundle, bool]], held: int, need: int) -> int:
        """Oldest first, while above the size budget or `need` bytes; the bytes dropped for
        the disk level (those for the size budget in _size_freed)."""
        disk = self._size_freed = 0
        for bundle, marked in young:
            if held <= self.budget.max_bytes and need <= 0:
                break
            reason = "size" if held > self.budget.max_bytes else "disk"
            gone = self._drop(bundle, marked, reason)
            held, need = held - bundle.bytes, need - gone
            if reason == "disk":
                disk += gone
            else:
                self._size_freed += gone
        return disk

    def _check_freed(self, used: int, dropped: int) -> None:
        """Drops for the disk level must free disk space; when the disk's use fell by less than
        half of them, no more such drops for STUCK_S or until it is below the level again."""
        after = self.usage(self.state)[0]
        if used - self._size_freed - after < dropped // 2:
            self._disk_stuck = self.clock() + STUCK_S
            log.warning(
                "browser_outbox_disk_stuck: %d bytes dropped for the disk level freed %d; no "
                "more drops for it for %.0f s or until the disk is below %d%%",
                dropped,
                max(0, used - self._size_freed - after),
                STUCK_S,
                self.budget.percent,
            )

    def _drop(self, bundle: rawfiles.Bundle, marked: bool, reason: str) -> int:
        try:
            self.outbox.delete(bundle)
        except OSError as exc:
            log.warning("bundle %s not dropped (%s)", bundle.run_id, type(exc).__name__)
            return 0
        self.hour["dropped"] += 1
        self.hour["dropped_bytes"] += bundle.bytes
        self._unreported.setdefault(bundle.network, []).append(bundle)
        state = "marked" if marked else "undelivered"
        log.warning(
            "browser_outbox_dropped: %s bundle %s of batch %s (slot %s, %d bytes): %s",
            state,
            bundle.run_id,
            bundle.batch_id,
            bundle.slot,
            bundle.bytes,
            REASONS[reason],
        )
        facts = {"run_id": bundle.run_id, "batch": bundle.batch_id, "network": bundle.network}
        facts |= {"target": bundle.target, "country": bundle.country, "slot": bundle.slot}
        facts |= {"bytes": bundle.bytes, "marked": marked, "reason": reason}
        self.write({"kind": "browser_outbox_dropped", "at": _now(), **facts})
        return bundle.bytes


def _now() -> str:
    return datetime.now(UTC).isoformat()
