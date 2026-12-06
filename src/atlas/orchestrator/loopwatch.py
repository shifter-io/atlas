"""LOOP-WATCH-1: a watchdog thread that names what the event loop was doing when it stalled.

At hour starts the loop stopped for 30-60 s (6 Dec 00:04:28-00:05:25) with no disk wait and a
quiet log, and outside tools cannot see Python stacks. So the orchestrator watches itself: the
loop stamps a heartbeat every TICK_S (a `call_later` chain that only stores `time.monotonic()`),
and a thread of its own (`loopwatch`, not an asyncio task, which could not run while the loop is
blocked) checks it every TICK_S. When the heartbeat is more than STALL_S old it logs one WARNING
for that stall: its wall-clock start (UTC), the loop thread's full Python stack, the top frames
of the other threads, the scheduler jobs running then and the uploads in flight. When the
heartbeat moves again, one INFO line gives the stall's start and whole duration.

The WARNING also says how late the watchdog itself woke. Late by about the stall too: a C call
held the GIL and no Python thread could run. On time while the loop stalled: the loop thread was
busy or blocked in the code its stack shows. When the watchdog wakes that late but the loop has
already beaten again (it won the GIL first), the same WARNING is logged, marked "loop running
again", and no INFO follows.

Bounded: at most one stack per stall and PER_HOUR per hour window (from the window's first
stall); beyond that the INFO line only counts the stalls. Nothing is shared with the loop but
the heartbeat attribute it writes (no lock), and every check is guarded so a fault is logged,
never raised.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
import traceback
from collections.abc import Callable, Collection
from datetime import UTC, datetime
from types import FrameType

from .threadnames import set_os_name

log = logging.getLogger(__name__)

STALL_S = 2.0  # a heartbeat older than this is a stall
TICK_S = 0.1  # the heartbeat's and the check's period
PER_HOUR = 20  # stacks logged per hour window; then a count only
HOUR_S = 3600.0
OTHER_FRAMES = 3  # frames shown per other thread
GIL_HINT_S = STALL_S / 2  # the watchdog this late: a C call held the GIL
IDLE_FILE = os.path.join("concurrent", "futures", "thread.py")  # its `_worker`: an idle pool thread


class LoopWatch:
    """The heartbeat (loop side) and its watchdog thread. start() and stop() run in the loop."""

    def __init__(
        self,
        running: Collection[str] = (),
        in_flight: Callable[[], int] = lambda: 0,
        *,
        stall_s: float = STALL_S,
        tick_s: float = TICK_S,
        per_hour: int = PER_HOUR,
    ) -> None:
        self.running, self.in_flight = running, in_flight
        self.stall_s, self.tick_s, self.per_hour = stall_s, tick_s, per_hour
        self.beat = time.monotonic()  # written by the loop only
        self.loop_thread = 0
        self.stall_beat: float | None = None  # the last beat before the stall now going on
        self.stall_at = ""  # that beat's wall-clock time, UTC
        self.window_at, self.stalls = float("-inf"), 0  # this hour window's start and stalls
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._handle: asyncio.TimerHandle | None = None
        self._failed = False

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.loop_thread = threading.get_ident()
        self.beat = time.monotonic()
        self._handle = self._loop.call_later(self.tick_s, self._beat)
        self._thread = threading.Thread(target=self._run, name="loopwatch", daemon=True)
        self._thread.start()
        log.info("loop watch on: a stall over %.1f s logs the loop thread's stack", self.stall_s)

    def _beat(self) -> None:
        self.beat = time.monotonic()
        if self._loop is not None and not self._stop.is_set():
            self._handle = self._loop.call_later(self.tick_s, self._beat)

    def stop(self) -> None:
        self._stop.set()
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        if self._thread is not None:
            self._thread.join(timeout=10 * self.tick_s)
            self._thread = None

    def _run(self) -> None:
        set_os_name("loopwatch")
        before = time.monotonic()
        while not self._stop.wait(self.tick_s):
            now = time.monotonic()
            try:
                self.check(now, late=now - before - self.tick_s)
            except Exception:  # boundary: the watchdog must never die or disturb the loop
                if not self._failed:
                    self._failed = True
                    log.exception("loop watch check failed (logged once)")
            before = time.monotonic()

    def check(self, now: float, late: float) -> None:
        """One look at the heartbeat at `now`, the watchdog having woken `late` seconds late."""
        beat = self.beat
        if self.stall_beat is not None:
            if beat != self.stall_beat:
                self._ended(beat)
            return
        age = now - beat
        if age > self.stall_s:
            self.stall_beat, self.stall_at = beat, _wall(now, beat)
            self._warn(now, age, late, running_again=False)
        elif late > self.stall_s:
            self.stall_at = _wall(now, now - late)
            self._warn(now, late, late, running_again=True)

    def _warn(self, now: float, stalled: float, late: float, *, running_again: bool) -> None:
        if now - self.window_at >= HOUR_S:
            self.window_at, self.stalls = now, 0
        self.stalls += 1
        if self.stalls > self.per_hour:
            if running_again:
                log.info(
                    "loop watch woke %.1f s late from %s (%s)", late, self.stall_at, self._over()
                )
            return
        log.warning("%s", self._report(stalled, late, running_again))

    def _ended(self, beat: float) -> None:
        stalled = beat - (self.stall_beat or beat)
        self.stall_beat = None
        # Past the hour's limit this stall's WARNING was skipped: this line counts it.
        over = f"; stack not logged ({self._over()})" if self.stalls > self.per_hour else ""
        log.info("loop stall from %s over after %.1f s%s", self.stall_at, stalled, over)

    def _over(self) -> str:
        return f"{self.stalls} stalls this hour, limit {self.per_hour} stacks"

    def _report(self, stalled: float, late: float, running_again: bool) -> str:
        why = "a C call held the GIL"
        if late < GIL_HINT_S:
            why = "the loop thread was busy or blocked where its stack shows"
        state = "loop running again" if running_again else f"stalled {stalled:.1f} s so far"
        jobs = ", ".join(sorted(tuple(self.running))) or "none"
        frames = sys._current_frames()
        loop_frame = frames.pop(self.loop_thread, None)
        stack = "".join(traceback.format_stack(loop_frame)) if loop_frame else "  (none)\n"
        head = (
            f"loop stall from {self.stall_at}: {state} (watchdog woke {late:.1f} s late: {why});"
            f" jobs running: {jobs}; uploads in flight: {self.in_flight()};"
            f" stack {self.stalls} of {self.per_hour} this hour\nloop thread stack:\n"
        )
        return head + stack + _others(frames)


def _others(frames: dict[int, FrameType]) -> str:
    """The other threads' top frames, innermost first; idle executor workers only counted."""
    names = {thread.ident: thread.name for thread in threading.enumerate()}
    lines, idle = [], 0
    for ident, frame in frames.items():
        if ident == threading.get_ident():
            continue
        if frame.f_code.co_name == "_worker" and frame.f_code.co_filename.endswith(IDLE_FILE):
            idle += 1
            continue
        top = traceback.extract_stack(frame, limit=OTHER_FRAMES)
        where = " <- ".join(f"{f.name} {f.filename}:{f.lineno}" for f in reversed(top))
        lines.append(f"  {names.get(ident, ident)}: {where}\n")
    return "other threads:\n" + "".join(lines) + f"  ({idle} idle executor threads)\n"


def _wall(now: float, then: float) -> str:
    """The monotonic time `then` (`now` being now) as a UTC wall-clock time to the second."""
    stamp = datetime.fromtimestamp(time.time() - (now - then), UTC)
    return stamp.strftime("%Y-%m-%d %H:%M:%S UTC")
