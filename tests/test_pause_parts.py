"""PAUSE-PARTS-1 (#1538): a network is never left partly paused without anyone knowing.

proxy-cheap's browser entry stayed "proxy-cheap/paused" for three weeks: its resumes put back
only its pulses and its daily formula, because the browser settings path was unset for the
command and netpause skipped the browser part in silence. Now a resume is all or nothing (exit 3,
the pause stays open, the parts named), a pause names every part it could not pause, and each
login_pause tick compares the three parts of every network and pages a mismatch."""

import json

import pytest
from orchestrator_cases import prepare, query, set_setting
from pulse_cases import products
from test_login_pause import NOW, PASSED, PAUSES, manager, paused, state
from test_proxy_login import REGIONS

from atlas import netpause
from atlas.cli import main
from atlas.orchestrator import login_pause, network_choice, pause_parts
from atlas.storage import connect

pytest_plugins = ["test_storage", "orchestrator_cases"]

MISMATCHES = (
    "SELECT dedupe_key,severity,acknowledged_at IS NOT NULL,message,occurrences,data "
    "FROM alerts WHERE kind='network_parts_mismatch' ORDER BY alert_id"
)
RESUMED = "SELECT count(*) FROM alerts WHERE kind='network_resumed'"
NO_BROWSER = "browser (browser settings file unset or missing)"
BETA = {"beta": "no browser plan for beta yet"}  # beta has no browser entry in manager()
FIX = (
    "Fix: atlas daily resume-network alpha, or pause it fully with atlas daily pause-network alpha."
)


@pytest.fixture(autouse=True)
def login(monkeypatch):
    """The login tests (the ask's and the resume command's) pass without a network."""
    monkeypatch.setattr(netpause, "login_test", lambda *args: PASSED)


def passed(*_):
    return PASSED


async def tick(db, places, exempt=BETA, path="set"):
    """One parts check at NOW with the browser on and its settings file (`path`)."""
    await set_setting(db, "browser.enabled", True)
    await set_setting(db, "browser.exempt_networks", exempt)
    if path is not None:
        await set_setting(
            db, "browser.settings_file", str(places.browser) if path == "set" else path
        )
    return await pause_parts.check(db, places.root, NOW)


def unpause_browser_by_hand(places):
    text = places.browser.read_text().replace('"alpha/paused"', '"alpha/residential"')
    places.browser.write_text(text)


async def test_a_resume_without_the_browser_path_exits_3_and_the_pause_stays_open(
    database, db, tmp_path, monkeypatch, capsys
):
    places, _, _ = await paused(database, db, tmp_path)
    blind = netpause.Places(places.root)  # the 18 Nov resume: no browser settings path
    with connect(database) as conn:
        done = login_pause.resume(conn, blind, "alpha", passed, NOW)
    assert done["resumed"] is False and done["posted"] is False
    assert done["restored"] == ["pulses", "daily"] and done["still_paused"] == [NO_BROWSER]
    assert state(places) == (True, True, False)  # the browser entry is still alpha/paused
    assert query(database, PAUSES)[0][1] is False  # the pause stays open
    assert query(database, RESUMED) == [(0,)]
    # The command: one JSON line, exit 3 while the path is missing; a retry after the fix
    # finishes the job (the moves are idempotent).
    monkeypatch.setattr(netpause, "quiet", lambda now: False)
    await set_setting(db, "browser.enabled", True)
    await set_setting(db, "browser.settings_file", str(tmp_path / "missing.toml"))
    args = ["daily", "resume-network", "alpha", "--database-file", str(database)]
    assert main([*args, "--root", str(places.root)]) == 3
    printed = json.loads(capsys.readouterr().out)
    assert (printed["resumed"], printed["still_paused"]) == (False, [NO_BROWSER])
    await set_setting(db, "browser.settings_file", str(places.browser))
    assert main([*args, "--root", str(places.root)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["resumed"] and printed["restored"] == ["pulses", "daily", "browser"]
    assert state(places) == (True, True, True)
    assert query(database, PAUSES)[0][1] is True and query(database, RESUMED) == [(1,)]


async def test_a_pause_names_the_part_it_could_not_pause(database, db, tmp_path):
    prepare(database, REGIONS)
    products(database, "alpha")
    places = manager(tmp_path)
    with connect(database) as conn:
        done = network_choice.pause_network(conn, netpause.Places(places.root), "alpha", now=NOW)
    assert done["paused"] == ["pulses", "daily"] and done["not_paused"] == [NO_BROWSER]
    ((_, _, data, message),) = query(database, PAUSES)
    assert data["not_paused"] == [NO_BROWSER]
    assert message.endswith(f"Not paused: {NO_BROWSER}.")
    # The retry with the path pauses the browser entry and refreshes the open pause's parts.
    with connect(database) as conn:
        again = network_choice.pause_network(conn, places, "alpha", now=NOW)
    assert again["paused"] == ["pulses", "daily", "browser"] and "not_paused" not in again
    ((_, _, data, _),) = query(database, PAUSES)
    assert (data["paused"], data["not_paused"]) == (again["paused"], [])
    # A network listed in browser.exempt_networks has no browser part to pause.
    exempt = netpause.Places(places.root, places.browser, frozenset({"beta"}))
    products(database, "beta")
    with connect(database) as conn:
        done = network_choice.pause_network(conn, exempt, "beta", now=NOW)
    assert done["paused"] == ["pulses", "daily"] and "not_paused" not in done


async def test_a_partly_paused_network_pages_once_and_closes_when_fixed(database, db, tmp_path):
    places = manager(tmp_path)
    netpause.pause(places, "alpha", "alpha/residential", NOW)
    netpause.resume(netpause.Places(places.root), "alpha", "alpha/residential", NOW)  # 18 Nov
    assert state(places) == (True, True, False)
    first = await tick(db, places)
    assert first == {"mismatched": ["network_parts_mismatch:alpha"], "closed": []}
    ((key, severity, acknowledged, message, occurrences, data),) = query(database, MISMATCHES)
    assert (key, severity, acknowledged, occurrences) == (first["mismatched"][0], "major", False, 1)
    assert message == (
        "alpha: browser entry paused (since 5 Oct 13:10 UTC, archive alpha-pause-20261005T131000) "
        f"while its pulses and daily tests run; no pause is open. {FIX}"
    )
    assert data["parts"] == {"pulses": "live", "daily": "live", "browser": "paused"}
    await tick(db, places)  # unchanged: the same row, untouched
    assert query(database, MISMATCHES)[0][4] == 1
    unpause_browser_by_hand(places)
    assert await tick(db, places) == {"mismatched": [], "closed": [key]}
    assert query(database, MISMATCHES)[0][2] is True


async def test_an_exempt_network_raises_nothing_and_a_missing_entry_otherwise_does(
    database, db, tmp_path
):
    places = manager(tmp_path)  # beta: in the fleet and the formulas, no browser entry
    assert await tick(db, places) == {"mismatched": [], "closed": []}
    assert query(database, MISMATCHES) == []
    found = await tick(db, places, exempt={})
    assert found["mismatched"] == ["network_parts_mismatch:beta"]
    message = query(database, MISMATCHES)[0][3]
    assert message.startswith(
        "beta: no browser entry beta/residential in the browser settings while its pulses and "
        "daily tests run; no pause is open."
    )
    assert message.endswith(
        "list the network with a reason in the setting browser.exempt_networks."
    )
    with pytest.raises(netpause.PauseError, match="no reason for beta"):
        await tick(db, places, exempt={"beta": " "})


async def test_an_open_pause_with_a_live_part_pages(database, db, tmp_path):
    places, _, _ = await paused(database, db, tmp_path)
    assert (await tick(db, places))["mismatched"] == []  # paused everywhere: the parts agree
    unpause_browser_by_hand(places)
    found = await tick(db, places)
    assert found["mismatched"] == ["network_parts_mismatch:alpha"]
    message = query(database, MISMATCHES)[0][3]
    assert message == (
        "alpha: paused since 13:10 UTC, but its browser entry still live: the pause did not "
        f"take. {FIX}"
    )
    # The resume ends the pause: the parts agree again and the alert closes.
    with connect(database) as conn:
        assert login_pause.resume(conn, places, "alpha", passed, NOW)["resumed"]
    assert (await tick(db, places))["closed"] == ["network_parts_mismatch:alpha"]


async def test_an_unset_browser_path_has_its_own_alert_and_no_browser_mismatch(
    database, db, tmp_path
):
    places = manager(tmp_path)
    netpause.pause(places, "alpha", "alpha/residential", NOW)
    netpause.resume(netpause.Places(places.root), "alpha", "alpha/residential", NOW)
    found = await tick(db, places, path=None)  # browser.settings_file never set
    assert found["mismatched"] == [pause_parts.SETTINGS]
    ((key, severity, _, message, _, _),) = query(database, MISMATCHES)
    assert (key, severity) == ("network_parts_mismatch:browser-settings", "major")
    assert message.startswith("browser settings: the path (browser.settings_file) is unset")
    # Readable again: the settings alert closes and alpha's paused browser entry is seen.
    found = await tick(db, places)
    assert found == {
        "mismatched": ["network_parts_mismatch:alpha"],
        "closed": [pause_parts.SETTINGS],
    }
    await set_setting(db, "browser.enabled", False)  # the browser off: nothing to compare
    assert await pause_parts.check(db, places.root, NOW) == {
        "mismatched": [],
        "closed": ["network_parts_mismatch:alpha"],
    }


async def test_with_the_browser_off_and_no_settings_file_pause_and_resume_skip_it(
    database, db, tmp_path
):
    """A manager whose browser is off plans no browser run: no settings file is no error there,
    while an unreadable path with the browser on still is (the 18 Nov resume)."""
    prepare(database, REGIONS)
    products(database, "alpha")
    places = manager(tmp_path)
    off = netpause.Places(places.root, None, browser_on=False)
    with connect(database) as conn:
        done = network_choice.pause_network(conn, off, "alpha", now=NOW)
        assert done["paused"] == ["pulses", "daily"] and "not_paused" not in done
        resumed = login_pause.resume(conn, off, "alpha", passed, NOW)
    assert resumed["resumed"] and resumed["restored"] == ["pulses", "daily"]
    assert query(database, PAUSES)[0][1] is True


async def test_a_paused_browser_entry_fails_the_resume_even_when_the_pause_did_not_list_it(
    database, db, tmp_path
):
    """The pause listed pulses and daily only (its browser path was unset); the browser entry
    was paused by hand later. A resume that cannot read the settings still refuses."""
    prepare(database, REGIONS)
    products(database, "alpha")
    places = manager(tmp_path)
    with connect(database) as conn:
        network_choice.pause_network(conn, netpause.Places(places.root), "alpha", now=NOW)
    netpause.pause(places, "alpha", "alpha/residential", NOW)  # the browser entry, by hand
    with connect(database) as conn:
        done = login_pause.resume(conn, netpause.Places(places.root), "alpha", passed, NOW)
    assert done["resumed"] is False and done["still_paused"] == [NO_BROWSER]
    with connect(database) as conn:
        done = login_pause.resume(conn, places, "alpha", passed, NOW)
    assert done["resumed"] and done["restored"] == ["pulses", "daily", "browser"]
