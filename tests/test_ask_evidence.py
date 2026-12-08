"""ASK-EVIDENCE-2: a pause ask's times carry their date when not today, a reopened ask runs its
login test again, and the ask's login test and `pause-network`, `keep-network` and
`resume-network` find the network's pulse fleet entry by its provider and product, so a
`fleet.json` key that differs from its entry's provider is found (netpause.fleet_product)."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from census_pulse_cases import product
from orchestrator_cases import prepare, query, set_setting
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from test_login_pause import (
    ASKED,
    ASKS,
    NOTHING,
    NOW,
    PASSED,
    PASSED_WORDS,
    PAUSES,
    SEEN,
    files,
    manager,
    refused_pulses,
)
from test_proxy_login import REGIONS

from atlas import netpause
from atlas.cli import main
from atlas.orchestrator import ask_login, login_pause, network_choice
from atlas.storage import connect

pytest_plugins = ["test_storage", "orchestrator_cases"]

ENTRY = {"provider_config": "c/alpha.toml", "credentials": "s"}
DIFFERING = {"alpha-pulse": {"provider": "alpha", "product": "residential"}}
ASK_ROW = (
    "INSERT INTO alerts(kind,severity,message,data) VALUES ('network_pause_ask','major','m',%s)"
)
KEPT_COUNT = "SELECT count(*) FROM alerts WHERE kind='network_kept'"
TWO = {
    "alpha": {"product": "residential"},
    "alpha-dc": {"provider": "alpha", "product": "datacenter"},
}


@pytest.fixture(autouse=True)
def login(monkeypatch):
    """The login test passes; the fleet keys it ran with are listed."""
    calls = []
    monkeypatch.setattr(netpause, "login_test", lambda *args: calls.append(args[1]) or PASSED)
    return calls


def passed(*_):
    return PASSED


async def keyed_ask(database, db, tmp_path, fleet):
    """alpha refused at login from 12:00 with the pulse fleet `fleet` (its formulas by fleet
    key), and the job's tick at NOW."""
    prepare(database, REGIONS)
    places = manager(tmp_path, names=("alpha",))
    networks = {key: ENTRY | value for key, value in fleet.items()}
    places.fleet.write_text(json.dumps({"regions": [], "networks": networks}))
    places.formula("alpha").unlink()
    for key in fleet:
        places.formula(key).write_text(json.dumps({"network": key}))
    await set_setting(db, "browser.settings_file", str(places.browser))
    alpha = await refused_pulses(tmp_path, database, db)
    return places, alpha, await login_pause.login_pause(db, places.root, NOW)


def live(places, key):
    """Which of the network's parts are live: its fleet entry, daily formula, browser entry."""
    fleet = json.loads(places.fleet.read_text())["networks"]
    return (
        key in fleet,
        places.formula(key).exists(),
        '"alpha/residential"' in places.browser.read_text(),
    )


async def test_a_fleet_key_that_differs_from_its_provider_is_found_by_the_ask_and_commands(
    database, db, tmp_path, login
):
    places, _, done = await keyed_ask(database, db, tmp_path, DIFFERING)
    assert done == ASKED and login == ["alpha-pulse"]  # the ask's test found the entry
    message = query(database, ASKS)[0][2]
    assert PASSED_WORDS in message
    assert message.endswith(
        "pause-network alpha. To keep it running: atlas daily keep-network alpha."
    )
    before = files(places)
    with connect(database) as conn:
        with pytest.raises(
            netpause.PauseError, match="a pulse fleet key, not the network's name: use alpha"
        ):
            network_choice.pause_network(conn, places, "alpha-pulse", now=NOW)
        for name in ("gamma", "alpha/datacenter"):
            with pytest.raises(
                netpause.PauseError, match=f"{name.split('/')[0]}: no pulse fleet entry"
            ):
                login_pause.resume(conn, places, name, passed, NOW)
        assert network_choice.keep_network(conn, "gamma", NOW)["kept"] is False
    assert files(places) == before  # refused: nothing moved, no copies
    with connect(database) as conn:
        assert network_choice.keep_network(conn, "alpha", NOW)["kept"]
        paused = network_choice.pause_network(conn, places, "alpha", now=NOW)
    assert paused["paused"] == ["pulses", "daily", "browser"] and paused["posted"]
    assert live(places, "alpha-pulse") == (False, False, False)
    assert query(database, PAUSES)[0][3].endswith("atlas daily resume-network alpha.")
    with connect(database) as conn:
        resumed = login_pause.resume(conn, places, "alpha", passed, NOW)
    assert resumed["resumed"] and resumed["restored"] == ["pulses", "daily", "browser"]
    assert live(places, "alpha-pulse") == (True, True, True)


async def test_two_products_of_one_provider_need_product_and_nothing_moves_without_it(
    database, db, tmp_path, login, monkeypatch, capsys
):
    places, _, done = await keyed_ask(database, db, tmp_path, TWO)
    assert done == ASKED and login == ["alpha"]
    message = query(database, ASKS)[0][2]
    assert message.endswith(
        "To pause: atlas daily pause-network alpha --product residential. To keep it running: "
        "atlas daily keep-network alpha --product residential."
    )
    before = files(places)
    refused = "alpha: products residential, datacenter in the pulse fleet: add --product <name>"
    with connect(database) as conn:
        datacenter = product(conn, "alpha", "datacenter")
        conn.execute(ASK_ROW, (Jsonb({"product_id": datacenter, "network": "alpha"}),))
        with pytest.raises(netpause.PauseError, match=refused):
            network_choice.pause_network(conn, places, "alpha", now=NOW)
        with pytest.raises(netpause.PauseError, match=refused):
            login_pause.resume(conn, places, "alpha", passed, NOW)
        both = "alpha: asks open for products residential, datacenter: add --product"
        with pytest.raises(netpause.PauseError, match=both):  # never keeps one of them blindly
            network_choice.keep_network(conn, "alpha", NOW)
    assert files(places) == before and query(database, KEPT_COUNT) == [(0,)]
    monkeypatch.setattr(netpause, "quiet", lambda now: False)
    base = ["--database-file", str(database), "--root", str(places.root)]
    # PAUSE-PARTS-1: alpha/datacenter has no browser entry and no exemption: named, exit 3.
    assert main(["daily", "pause-network", "alpha", "--product", "datacenter", *base]) == 3
    printed = json.loads(capsys.readouterr().out)
    assert printed["paused"] == ["pulses", "daily"] and printed["not_paused"] == [
        "browser (no entry)"
    ]
    assert live(places, "alpha-dc")[:2] == (False, False)
    assert live(places, "alpha") == (True, True, True)
    assert query(database, PAUSES)[0][3].endswith(
        "resume-network alpha --product datacenter. Not paused: browser (no entry)."
    )
    keep = ["daily", "keep-network", "alpha", "--product", "residential", base[0], base[1]]
    assert main(keep) == 0 and json.loads(capsys.readouterr().out)["kept"]
    assert main(["daily", "resume-network", "alpha", "--product", "datacenter", *base]) == 0
    assert json.loads(capsys.readouterr().out)["restored"] == ["pulses", "daily"]
    assert live(places, "alpha-dc")[:2] == (True, True)


async def test_an_ask_for_a_product_without_a_fleet_entry_names_it_and_moves_nothing(
    database, tmp_path
):
    """alpha/datacenter (no pulse fleet entry) beside alpha/residential: the printed command
    names datacenter, so it is refused, never pausing residential (review of #1555)."""
    places = manager(tmp_path, names=("alpha",))
    assert netpause.product_option(places, "alpha", "datacenter") == " --product datacenter"
    assert netpause.product_option(places, "alpha", "residential") == ""
    places.fleet.write_text("{")  # unreadable: the product is always named
    assert netpause.product_option(places, "alpha", "residential") == " --product residential"
    places = manager(tmp_path / "again", names=("alpha",))
    before = files(places)
    with connect(database) as conn:
        product(conn, "alpha", "residential")
        product(conn, "alpha", "datacenter")
        refused = r"alpha: no pulse fleet entry for datacenter \(its products: residential\)"
        with pytest.raises(netpause.PauseError, match=refused):
            network_choice.pause_network(conn, places, "alpha/datacenter", now=NOW)
    assert files(places) == before and query(database, PAUSES) == []


async def test_resume_without_a_products_row_puts_the_files_back_and_posts_nothing(
    database, tmp_path
):
    places = manager(tmp_path, names=("zeta",))  # zeta: in the fleet, not in the database
    held, _ = netpause.pause(places, "zeta", "zeta/residential", NOW)
    with connect(database) as conn:
        done = login_pause.resume(conn, places, "zeta", passed, NOW)
    assert held == ["pulses", "daily"] and done["restored"] == ["pulses", "daily"]
    assert done["posted"] is False and query(database, "SELECT count(*) FROM alerts") == [(0,)]


async def test_a_reopened_ask_from_two_days_ago_shows_dated_times_and_a_fresh_login_test(
    database, db, tmp_path, login
):
    places, _, _ = await keyed_ask(database, db, tmp_path, {"alpha": {"product": "residential"}})
    with connect(database) as conn:
        conn.execute(SEEN, (NOW,))  # acknowledged by hand: seen, no decision
    later = NOW + timedelta(days=2)
    assert await login_pause.login_pause(db, places.root, later) == NOTHING | {
        "reopened": ["alpha"]
    }
    message = query(database, ASKS)[0][2]
    assert (
        "refused at login (HTTP 401, 403 or 407, or Chrome auth errors) since 5 Oct 12:00 UTC."
        in message
    )
    assert (
        "Login test now: passed, 5 of 5 answered, 0 refused. NOT paused, still awaiting" in message
    )
    assert login == ["alpha", "alpha"]  # run again on the reopen, once
    assert await login_pause.login_pause(db, places.root, later + timedelta(minutes=1)) == NOTHING
    assert login == ["alpha", "alpha"]
    with connect(database) as conn:
        cur = conn.cursor(row_factory=dict_row)
        dated = login_pause.asked_lines(cur, later)
        today = login_pause.asked_lines(cur, NOW)
    assert dated == ["alpha: login refused, awaiting a decision since 5 Oct 12:00 UTC"]
    assert today == ["alpha: login refused, awaiting a decision since 12:00 UTC"]
    stored = {"at": later.isoformat(), "verdict": "passed", "completed": 5, "successes": 5}
    stored |= {"refused": 0, "payment": 0}
    assert ask_login.words(stored, later + timedelta(days=1), new=False) == (
        " Login test at 7 Oct 13:10 UTC: passed, 5 of 5 answered, 0 refused."
    )


def test_a_same_day_time_reads_as_today_and_another_day_carries_its_date():
    at = datetime(2026, 12, 5, 9, 14, tzinfo=UTC)
    assert ask_login.moment(at, at.replace(hour=23, minute=59)) == "09:14 UTC"
    assert ask_login.moment(at.isoformat(), at + timedelta(days=1)) == "5 Dec 09:14 UTC"
    assert ask_login.moment("2026-12-05T23:30:00-02:00", at + timedelta(days=1)) == "01:30 UTC"
