"""SWITCH-INTERVAL-1: ATLAS_SWITCH_INTERVAL sets the orchestrator's GIL switch interval at start.

6 Dec 2026, 02:08: one pool thread ran CPU-bound while the event loop waited up to the switch
interval (5 ms) for the GIL after each socket call, and the loop's ticks stopped for 52 s. The
operator can shorten the interval with a drop-in, within 0.0002 to 0.005 s; anything else is
refused in the log and the default kept; unset, nothing changes.
"""

from __future__ import annotations

import logging
import sys

import pytest

from atlas.orchestrator import app as app_module
from atlas.orchestrator.app import serve, use_switch_interval


@pytest.fixture(autouse=True)
def restored_interval():
    before = sys.getswitchinterval()
    yield before
    sys.setswitchinterval(before)


@pytest.mark.parametrize("value", ["0.001", "0.0002", " 0.005 "])
def test_a_value_in_the_range_is_applied_and_logged(monkeypatch, caplog, value):
    monkeypatch.setenv("ATLAS_SWITCH_INTERVAL", value)
    with caplog.at_level(logging.INFO, logger=app_module.__name__):
        applied = use_switch_interval()
    assert applied == pytest.approx(float(value))
    assert sys.getswitchinterval() == pytest.approx(float(value))
    assert f"GIL switch interval: {applied} s (ATLAS_SWITCH_INTERVAL)" in caplog.text


@pytest.mark.parametrize("value", ["0.0001", "0.01", "1", "-0.001", "abc", "nan", "inf"])
def test_a_value_outside_the_range_is_refused_and_the_interval_kept(
    monkeypatch, caplog, restored_interval, value
):
    monkeypatch.setenv("ATLAS_SWITCH_INTERVAL", value)
    with caplog.at_level(logging.INFO, logger=app_module.__name__):
        kept = use_switch_interval()
    assert kept == sys.getswitchinterval() == restored_interval
    refused = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(refused) == 1
    assert f"ATLAS_SWITCH_INTERVAL={value} refused: must be 0.0002 to 0.005" in refused[0].message
    assert f"GIL switch interval: {kept} s (Python's default)" in caplog.text


@pytest.mark.parametrize("value", [None, "", "  "])
def test_unset_changes_nothing(monkeypatch, caplog, restored_interval, value):
    if value is None:
        monkeypatch.delenv("ATLAS_SWITCH_INTERVAL", raising=False)
    else:
        monkeypatch.setenv("ATLAS_SWITCH_INTERVAL", value)
    called = []
    monkeypatch.setattr(app_module.sys, "setswitchinterval", called.append)
    with caplog.at_level(logging.INFO, logger=app_module.__name__):
        assert use_switch_interval() == restored_interval
    assert called == []
    assert f"GIL switch interval: {restored_interval} s (Python's default)" in caplog.text


def test_serve_applies_the_interval_before_the_app_starts(monkeypatch, tmp_path):
    seen = []

    async def served(app, sites, backlog=None):
        seen.append(sys.getswitchinterval())

    path = tmp_path / "database.toml"  # read, never reached
    path.write_text('[postgres]\nhost = "127.0.0.1"\nport = "1"\ndbname = "d"\nuser = "u"\n')
    path.chmod(0o600)
    monkeypatch.setattr(app_module, "until_signal", served)
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("ATLAS_SWITCH_INTERVAL", "0.001")
    monkeypatch.delenv("ATLAS_INGEST_THREADS", raising=False)
    serve(str(path))
    assert seen == [pytest.approx(0.001)]
