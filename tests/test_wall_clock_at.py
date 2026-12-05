"""The opt-in `--wall-clock-at=boundary` shift (tests/wall_clock_at.py)."""

import pickle
import time
from datetime import UTC, datetime

import pytest
import wall_clock_at
from wall_clock_at import boundary_offset, shift_to_boundary

REAL = wall_clock_at.dt.datetime
NOW = 1_800_001_234.5  # 20:34.5 into an hour


def test_the_offset_lands_just_before_the_next_full_hour():
    assert boundary_offset(7200.0) == pytest.approx(3600 - 0.1)
    assert boundary_offset(NOW) == pytest.approx(1_800_003_600 - 0.1 - NOW)


def test_the_shift_moves_time_and_datetime_now_but_not_the_monotonic_clock(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)
    monkeypatch.setattr(time, "time_ns", lambda: int(NOW * 1e9))
    mono = time.monotonic
    shift_to_boundary(monkeypatch)
    expected = 1_800_003_600 - wall_clock_at.LEAD_S
    assert time.time() == pytest.approx(expected)
    assert time.time_ns() / 1e9 == pytest.approx(expected)
    # This module imports datetime by name, so its datetime.now() reads the shifted clock.
    assert datetime.now(UTC).timestamp() == pytest.approx(expected)
    assert datetime.today().timestamp() == pytest.approx(expected)
    assert time.monotonic is mono
    # Real datetimes still match the module's datetime; values it makes are plain ones.
    assert isinstance(REAL.fromtimestamp(0, UTC), datetime)
    parsed = datetime.fromisoformat("2027-01-15T08:00:00+00:00")
    assert type(parsed) is REAL and pickle.loads(pickle.dumps(parsed)) == parsed
