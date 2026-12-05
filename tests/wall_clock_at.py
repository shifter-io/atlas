"""Opt-in `--wall-clock-at=boundary`: every test starts 0.1 s before a full hour of the wall
clock (docs/testing-time.md, rule 5).

That is the last 0.1 s of a 5-minute bucket and of a slot, inside the 2 minutes before a slot
ends in which a browser run starts no try. A test that only passes away from those moments, and
runs for 0.1 s or more when it is about a boundary, fails here at once instead of a few times a
day in CI. Without the option nothing changes.

The shift moves `time.time()`, `time.time_ns()` and the `datetime.now()` / `datetime.today()`
of the atlas and test modules already imported that import `datetime` by name; values made
from a shifted `datetime` are plain datetimes. It does not move the monotonic clocks (elapsed
times, asyncio's loop), clocks a module bound at import (`clock = time.time`), file times or a
database's now(). conftest.py imports the option and the fixture.
"""

from __future__ import annotations

import datetime as dt
import sys
import time
from pathlib import Path

import pytest

LEAD_S = 0.1  # how long before the full hour each test starts
HOUR_S = 3600
TESTS = Path(__file__).resolve().parent


def pytest_addoption(parser):
    parser.addoption(
        "--wall-clock-at",
        choices=("boundary",),
        default=None,
        help="start every test 0.1 s before a full hour of the wall clock (tests/wall_clock_at.py)",
    )


def boundary_offset(now: float) -> float:
    """What to add to `now` so it reads LEAD_S before the next full hour."""
    return (now // HOUR_S + 1) * HOUR_S - LEAD_S - now


class _AnyDatetime(type):
    """isinstance(value, datetime) stays true for every real datetime in a shifted module."""

    def __instancecheck__(cls, value) -> bool:
        return isinstance(value, dt.datetime)


def _shifted_datetime(clock):
    class Shifted(dt.datetime, metaclass=_AnyDatetime):
        def __new__(cls, *args, **kwargs):  # fromisoformat, strptime, ...: a plain datetime
            return dt.datetime(*args, **kwargs)

        @classmethod
        def now(cls, tz=None):
            return dt.datetime.fromtimestamp(clock(), tz)

        @classmethod
        def today(cls):
            return dt.datetime.fromtimestamp(clock())

    return Shifted


def _imports_datetime(module) -> bool:
    try:
        found = getattr(module, "datetime", None)
        # A Shifted one too: a test shifting again under the option moves it to its own clock.
        if found is not dt.datetime and not isinstance(found, _AnyDatetime):
            return False
        name, path = module.__name__, getattr(module, "__file__", None)
    except Exception:  # an odd module in sys.modules: not one to shift
        return False
    ours = name == "atlas" or name.startswith("atlas.")
    return ours or (path is not None and Path(path).resolve().parent == TESTS)


@pytest.fixture(autouse=True)
def wall_clock_at(request, monkeypatch):
    if request.config.getoption("wall_clock_at") is not None:
        shift_to_boundary(monkeypatch)


def shift_to_boundary(monkeypatch) -> None:
    """The wall clock LEAD_S before the next full hour, until `monkeypatch` undoes it."""
    real, real_ns = time.time, time.time_ns
    offset = boundary_offset(real())

    def clock() -> float:
        return real() + offset

    monkeypatch.setattr(time, "time", clock)
    monkeypatch.setattr(time, "time_ns", lambda: real_ns() + int(offset * 1e9))
    shifted = _shifted_datetime(clock)
    for module in [m for m in list(sys.modules.values()) if _imports_datetime(m)]:
        monkeypatch.setattr(module, "datetime", shifted)
