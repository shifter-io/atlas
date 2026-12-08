"""PAUSE-ASK-1 (owner order, 8 Dec 2026): a network refusing our proxy login (HTTP 407) is never
paused automatically. The login_pause job raises one network_pause_ask per network, with the
evidence and both commands, and changes no file. A person pauses it (`atlas daily pause-network`:
its pulse fleet entry, daily formula and browser entry) or keeps it running (`keep-network`), and
resumes it with `atlas daily resume-network` only after a login test passes (PROXY-AUTH-PAUSE-1).
The hour report's side is in test_daily_verify.py."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from orchestrator_browser_cases import settings_file, settings_text
from orchestrator_cases import prepare, query, set_setting
from psycopg.types.json import Jsonb
from pulse_cases import evaluated, products
from test_proxy_login import REGIONS, pulse_run
from test_storage import measurement

from atlas import netpause
from atlas.cli import main
from atlas.daily import batches
from atlas.daily import ingest as daily_ingest
from atlas.models import ProxyConfig
from atlas.orchestrator import ask_login, login_pause, network_choice
from atlas.storage import connect, ingest

pytest_plugins = ["test_storage", "orchestrator_cases"]

NOW = datetime(2026, 10, 5, 13, 10, tzinfo=UTC)  # minute 10: files may move
PAUSES = (
    "SELECT severity,acknowledged_at IS NOT NULL,data,message FROM alerts "
    "WHERE kind='network_paused' ORDER BY alert_id"
)
ASKS = (
    "SELECT acknowledged_at IS NOT NULL,data,message,dedupe_key,occurrences FROM alerts "
    "WHERE kind='network_pause_ask' ORDER BY alert_id"
)
TRIGGERS = "SELECT acknowledged_at IS NOT NULL FROM alerts WHERE kind='proxy_login_refused'"
KEPT = "SELECT acknowledged_at IS NOT NULL,data,message FROM alerts WHERE kind='network_kept'"
PASSED = {"completed": 5, "successes": 5, "errors": {}}
REFUSED = {"completed": 5, "successes": 0, "errors": {"proxy_auth": 5}}
COUNTS = {"refused": 90, "requests": 100, "payment": 0}  # a daily test mostly refused at login
NOTHING = {"asked": [], "updated": [], "reopened": [], "outages_ended": 0}
ASKED = NOTHING | {"asked": ["alpha"]}
REAL_LOGIN = netpause.login_test  # the ask's login test, set to PASSED for every test here
PASSED_WORDS = "Login test now: passed, 5 of 5 answered, 0 refused."
NETWORK = {"provider": "alpha", "product": "residential"}


@pytest.fixture(autouse=True)
def login(monkeypatch):
    """The ask's login test (information only) passes; the calls are listed."""
    calls = []
    monkeypatch.setattr(netpause, "login_test", lambda *args: calls.append(args[1]) or PASSED)
    return calls


def manager(tmp_path, names=("alpha", "beta")):
    """A manager root with both networks in the pulse fleet, the daily formulas and alpha in the
    browser settings (as alpha/residential)."""
    root = tmp_path / "manager"
    (root / "pulse").mkdir(parents=True)
    (root / "daily" / "formulas").mkdir(parents=True)
    networks = {
        name: {"product": "residential", "provider_config": f"c/{name}.toml", "credentials": "s"}
        for name in names
    }
    (root / "pulse" / "fleet.json").write_text(json.dumps({"regions": [], "networks": networks}))
    for name in names:
        (root / "daily" / "formulas" / f"{name}.json").write_text(json.dumps({"network": name}))
    text = settings_text().replace("example-a/residential", "alpha/residential")
    return netpause.Places(root, settings_file(tmp_path, text))


def state(places, name="alpha"):
    """Which of the network's three parts are live: pulses, daily, browser."""
    fleet = json.loads(places.fleet.read_text())["networks"]
    text = places.browser.read_text()
    return (name in fleet, places.formula(name).exists(), f'"{name}/residential"' in text)


def files(places):
    """Every file under the manager root and the browser settings, with its bytes."""
    found = {path: path.read_bytes() for path in places.root.rglob("*") if path.is_file()}
    return found | {places.browser: places.browser.read_bytes()}


async def refused_pulses(tmp_path, database, db, k=0, regions=("DE", "GB")):
    (alpha,) = products(database, "alpha")
    for country in regions:
        await pulse_run(tmp_path, database, alpha, country, k, refused=100)
    await evaluated(db, k)
    return alpha


async def asked(database, db, tmp_path):
    """alpha refused at login in two regions from 12:00, and the job's tick at NOW."""
    prepare(database, REGIONS)
    places = manager(tmp_path)
    await set_setting(db, "browser.settings_file", str(places.browser))
    alpha = await refused_pulses(tmp_path, database, db)
    return places, alpha, await login_pause.login_pause(db, places.root, NOW)


async def paused(database, db, tmp_path):
    """alpha asked about, then paused by a person."""
    places, alpha, done = await asked(database, db, tmp_path)
    with connect(database) as conn:
        assert network_choice.pause_network(conn, places, "alpha", now=NOW)["posted"]
    return places, alpha, done


async def browser_trigger(tmp_path, database, alpha, refused=9, finished=None):
    """A browser run of alpha (x_web, US) with `refused` of its 10 requests refused at login."""
    from census_pulse_cases import batch, batch_run

    key = ingest(await measurement(tmp_path / f"browser-run-{refused}"), database)["run_key"]
    finished = finished or NOW - timedelta(minutes=20)
    with connect(database) as conn:
        conn.execute(
            "UPDATE test_runs SET summary=jsonb_set(summary,'{errors}',"
            "jsonb_build_object('proxy_auth',%s::int)) WHERE run_key=%s",
            (refused, key),
        )
        made = batch(conn, "browser", finished - timedelta(minutes=1), country="US", target="x_web")
        batch_run(conn, made, alpha, finished, run_key=key, requests=10)
    return made


async def test_407_in_two_regions_asks_and_pauses_nothing(database, db, tmp_path):
    prepare(database, REGIONS)
    places = manager(tmp_path)
    await set_setting(db, "browser.settings_file", str(places.browser))
    alpha = await refused_pulses(tmp_path, database, db)
    before = files(places)
    done = await login_pause.login_pause(db, places.root, NOW)
    assert done == ASKED
    assert files(places) == before and query(database, PAUSES) == []  # every file byte-identical
    ((acknowledged, data, message, key, _),) = query(database, ASKS)
    assert not acknowledged and key == f"network_pause_ask:{alpha}:20261005T120000"
    assert (data["product_id"], data["reason"], data["refused"], data["requests"]) == (
        alpha,
        "login refused",
        200,
        200,
    )
    (trigger,) = data["triggers"]
    assert (trigger["kind"], trigger["regions"], trigger["since"]) == (
        "pulse",
        ["fra1", "lon1"],
        "2026-10-05T12:00:00+00:00",
    )
    assert message == (
        "alpha: 200 of 200 requests refused at login (HTTP 401, 403 or 407, or Chrome auth "
        "errors) since 12:00 UTC. Trigger: pulse window 2026-10-05 12:00 UTC (fra1, lon1 refused). "
        f"{PASSED_WORDS} NOT paused. To pause: atlas daily pause-network alpha. To keep it "
        "running: atlas daily keep-network alpha."
    )
    assert query(database, TRIGGERS) == [(False,)]  # open until a person decides
    assert await login_pause.login_pause(db, places.root, NOW) == NOTHING  # nothing new


async def test_a_later_trigger_updates_the_open_ask_without_a_new_alert(database, db, tmp_path):
    places, alpha, _ = await asked(database, db, tmp_path)
    before = files(places)
    await refused_pulses(tmp_path, database, db, k=12)  # the next hour: a new trigger row
    later = NOW + timedelta(hours=1)
    assert await login_pause.login_pause(db, places.root, later) == NOTHING | {"updated": ["alpha"]}
    ((acknowledged, data, message, key, occurrences),) = query(database, ASKS)
    assert not acknowledged and occurrences == 1 and key.endswith(":20261005T120000")
    assert (data["refused"], data["requests"], len(data["triggers"])) == (400, 400, 2)
    assert "400 of 400 requests" in message and "pulse window 2026-10-05 13:00 UTC" in message
    assert query(database, TRIGGERS) == [(False,), (False,)]
    assert files(places) == before  # nothing moved


async def test_below_the_share_nothing_is_asked(database, db, tmp_path):
    prepare(database, REGIONS)
    places = manager(tmp_path)
    await set_setting(db, "browser.settings_file", str(places.browser))
    await refused_pulses(tmp_path, database, db, regions=("DE",))  # one region: no trigger
    assert await login_pause.login_pause(db, places.root, NOW) == NOTHING
    assert state(places) == (True, True, True)
    assert query(database, ASKS) == [] and query(database, PAUSES) == []


async def test_a_mostly_refused_browser_run_asks_and_pauses_nothing(database, db, tmp_path):
    """The 7 Dec 2026 case: one browser run mostly refused paused a network for 28 hours."""
    prepare(database, REGIONS)
    places = manager(tmp_path)
    await set_setting(db, "browser.settings_file", str(places.browser))
    (alpha,) = products(database, "alpha")
    made = await browser_trigger(tmp_path, database, alpha)
    before = files(places)
    done = await login_pause.login_pause(db, places.root, NOW)
    assert done == ASKED
    assert files(places) == before and query(database, PAUSES) == []
    ((_, data, message, _, _),) = query(database, ASKS)
    (trigger,) = data["triggers"]
    assert (trigger["kind"], trigger["batch"], trigger["target"], trigger["country"]) == (
        "browser",
        made,
        "x_web",
        "US",
    )
    assert (data["refused"], data["requests"]) == (9, 10)
    assert message.startswith("alpha: 9 of 10 requests refused at login")
    assert f"Trigger: browser run batch {made} (x_web, US). {PASSED_WORDS} NOT paused." in message


async def test_a_daily_trigger_and_payment_required_ask_with_its_words(database, db, tmp_path):
    prepare(database, REGIONS)
    places = manager(tmp_path)
    (alpha,) = products(database, "alpha")
    paid = {"refused": 90, "requests": 100, "payment": 80}  # mostly HTTP 402
    await login_pause.daily_refused(db, NETWORK, paid, NOW.replace(minute=0))
    assert (await login_pause.login_pause(db, places.root, NOW))["asked"] == ["alpha"]
    ((_, data, message, _, _),) = query(database, ASKS)
    assert data["reason"] == "payment required" and data["payment"] == 80
    assert message.startswith(
        "alpha: payment required. The gateway refuses our account for payment (HTTP 402 on 80 "
        "of 100 requests since 13:00 UTC). Trigger: daily test of the hour 2026-10-05 13:00 UTC."
    )
    assert state(places) == (True, True, True)


async def test_keep_network_answers_the_ask_and_only_a_newer_refusal_asks_again(
    database, db, tmp_path
):
    places, alpha, _ = await asked(database, db, tmp_path)
    await browser_trigger(tmp_path, database, alpha)  # an older trigger, still in the window
    with connect(database) as conn:
        kept = network_choice.keep_network(conn, "alpha", NOW)
        none = network_choice.keep_network(conn, "beta", NOW)
    assert kept == {"network": "alpha", "kept": True, "since": "2026-10-05T12:00:00+00:00"}
    assert none == {"network": "beta", "kept": False}
    ((acknowledged, data, message),) = query(database, KEPT)
    assert acknowledged and data["by"] == "person" and data["product_id"] == alpha
    assert message.startswith("alpha: kept running by a person (200 of 200 requests refused")
    assert [row[0] for row in query(database, ASKS)] == [True]
    assert query(database, TRIGGERS) == [(True,)]
    # The older browser run is still in the window, but before the decision: no new ask.
    assert await login_pause.login_pause(db, places.root, NOW) == NOTHING
    later = datetime.now(UTC) + timedelta(minutes=5)  # a refusal after the keep
    await browser_trigger(tmp_path, database, alpha, refused=8, finished=later)
    tick = await login_pause.login_pause(db, places.root, later + timedelta(minutes=1))
    assert tick["asked"] == ["alpha"]
    asks = query(database, ASKS)
    assert [row[0] for row in asks] == [True, False] and asks[0][3] != asks[1][3]  # a new key
    assert asks[1][1]["refused"] == 8 and state(places) == (True, True, True)


async def test_a_person_pauses_the_three_parts_and_answers_the_ask(database, db, tmp_path):
    places, alpha, _ = await asked(database, db, tmp_path)
    with connect(database) as conn:
        done = network_choice.pause_network(conn, places, "alpha", "renewing the login", NOW)
    assert done == {"network": "alpha", "paused": ["pulses", "daily", "browser"], "posted": True}
    assert state(places) == (False, False, False)
    assert state(places, "beta")[:2] == (True, True)  # beta is not touched
    held = json.loads(places.held.read_text())
    assert held["alpha"]["provider_config"] == "c/alpha.toml"
    assert places.formula("alpha", paused=True).exists()
    assert '"alpha/paused"' in places.browser.read_text()
    (copies,) = (places.root / "archive").iterdir()
    assert copies.name == "alpha-pause-20261005T131000"
    assert {path.name for path in copies.iterdir()} == {
        "pulse-fleet.json",
        "formulas-alpha.json",
        f"{places.browser.parent.name}-browser-pulse.toml",
    }
    ((severity, acknowledged, data, message),) = query(database, PAUSES)
    assert (severity, acknowledged, data["product_id"]) == ("major", False, alpha)
    assert (data["by"], data["reason"]) == ("person", "paused by a person: renewing the login")
    assert data["since"] == "2026-10-05T12:00:00+00:00"  # the ask's since
    assert (data["refused"], data["requests"], data["paused"]) == (200, 200, done["paused"])
    assert message == (
        "alpha: paused by a person: renewing the login. Its tests are paused and its open "
        "outages end, not measured, at 12:00 UTC. Resume after a passing login test: atlas "
        "daily resume-network alpha."
    )
    assert [row[0] for row in query(database, ASKS)] == [True]
    assert query(database, TRIGGERS) == [(True,)]
    # While it is paused, a new refusal asks nothing: the pause stands for its triggers.
    await refused_pulses(tmp_path, database, db, k=12)
    assert await login_pause.login_pause(db, places.root, NOW + timedelta(hours=1)) == NOTHING
    assert len(query(database, ASKS)) == 1 and query(database, TRIGGERS) == [(True,), (True,)]


async def test_an_ask_raised_while_a_person_paused_is_answered_by_the_next_tick(
    database, db, tmp_path
):
    """A person's pause between the tick's read and its ask leaves an open ask on a paused
    network: the next tick acknowledges it with the triggers, so it stops paging."""
    places, alpha, _ = await asked(database, db, tmp_path)
    with connect(database) as conn:
        conn.execute(
            "INSERT INTO alerts(kind,severity,message,data) "
            "VALUES ('network_paused','major','m',%s)",
            (Jsonb({"product_id": alpha, "network": "alpha", "since": NOW.isoformat()}),),
        )
    assert await login_pause.login_pause(db, places.root, NOW) == NOTHING
    assert [row[0] for row in query(database, ASKS)] == [True]
    assert query(database, TRIGGERS) == [(True,)]


async def test_a_pause_without_an_ask_starts_now_and_never_posts_twice(database, db, tmp_path):
    prepare(database, REGIONS)
    products(database, "alpha")
    places = manager(tmp_path)
    with connect(database) as conn:
        first = network_choice.pause_network(conn, places, "alpha", now=NOW)
        again = network_choice.pause_network(conn, places, "alpha", now=NOW)
    assert first["posted"] and not again["posted"] and again["paused"] == first["paused"]
    ((_, _, data, _),) = query(database, PAUSES)
    assert data["since"] == NOW.isoformat() and data["reason"] == "paused by a person"
    assert (data["refused"], data["requests"]) == (0, 0)
    with connect(database) as conn, pytest.raises(netpause.PauseError):
        network_choice.pause_network(conn, places, "gamma", now=NOW)  # not in the fleet
    gone = manager(tmp_path / "other", names=("beta",))  # beta: no product in the database
    with connect(database) as conn, pytest.raises(netpause.PauseError):
        network_choice.pause_network(conn, gone, "beta", now=NOW)


async def test_the_ask_goes_on_at_minutes_54_to_58_but_no_file_moves(database, db, tmp_path):
    quiet = NOW.replace(minute=56)
    prepare(database, REGIONS)
    places = manager(tmp_path)
    await set_setting(db, "browser.settings_file", str(places.browser))
    await refused_pulses(tmp_path, database, db)
    done = await login_pause.login_pause(db, places.root, quiet)
    assert done["asked"] == ["alpha"]  # the job asks whatever the minute: it moves nothing
    with connect(database) as conn, pytest.raises(netpause.PauseError):
        network_choice.pause_network(conn, places, "alpha", now=quiet)
    with pytest.raises(netpause.PauseError):
        login_pause.resume(None, places, "alpha", now=quiet)
    assert state(places) == (True, True, True)


async def test_the_pause_and_keep_commands_print_one_line_and_exit_3_without_work(
    database, db, tmp_path, monkeypatch, capsys
):
    places, _, _ = await asked(database, db, tmp_path)
    monkeypatch.setattr(netpause, "quiet", lambda now: False)
    base = ["--database-file", str(database)]
    assert main(["daily", "keep-network", "beta", *base]) == 3
    assert json.loads(capsys.readouterr().out) == {"network": "beta", "kept": False}
    args = ["daily", "pause-network", "alpha", *base, "--reason", "owner said so"]
    assert main([*args, "--root", str(places.root)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["paused"] == ["pulses", "daily", "browser"] and printed["posted"]
    assert query(database, PAUSES)[0][2]["reason"] == "paused by a person: owner said so"
    assert main(["daily", "keep-network", "alpha", *base]) == 3  # the pause answered the ask
    capsys.readouterr()
    assert main([*args, "--root", str(places.root)]) == 0  # already paused: nothing new
    assert json.loads(capsys.readouterr().out)["posted"] is False
    bare = netpause.Places(tmp_path / "bare")  # only a held fleet entry: nothing to move
    bare.held.parent.mkdir(parents=True)
    bare.held.write_text(json.dumps({"alpha": {"product": "residential"}}))
    with connect(database) as conn:
        nothing = network_choice.pause_network(conn, bare, "alpha", now=NOW)
    assert nothing == {"network": "alpha", "paused": [], "posted": False}


async def test_resume_refuses_on_407_and_restores_the_three_parts_after_a_passing_test(
    database, db, tmp_path
):
    places, _, _ = await paused(database, db, tmp_path)
    with connect(database) as conn:
        refused = login_pause.resume(conn, places, "alpha", lambda *_: REFUSED, NOW)
    assert refused["resumed"] is False and refused["login"]["refused"] == 5
    assert state(places) == (False, False, False)
    with connect(database) as conn:
        done = login_pause.resume(conn, places, "alpha", lambda *_: PASSED, NOW)
    assert done["resumed"] is True and done["restored"] == ["pulses", "daily", "browser"]
    assert state(places) == (True, True, True)
    assert '"alpha/paused"' not in places.browser.read_text()
    assert json.loads(places.held.read_text()) == {}
    assert query(database, PAUSES)[0][1] is True  # the pause is acknowledged
    resumed = "SELECT message,acknowledged_at IS NOT NULL FROM alerts WHERE kind='network_resumed'"
    ((message, acknowledged),) = query(database, resumed)
    assert acknowledged and message.startswith("alpha: the login test passed (5 of 5 requests")
    # The old triggers are done with: the next tick asks nothing.
    assert await login_pause.login_pause(db, places.root, NOW) == NOTHING


async def test_the_resume_command_prints_one_line_and_exits_3_while_refused(
    database, db, tmp_path, monkeypatch, capsys
):
    places, _, _ = await paused(database, db, tmp_path)
    monkeypatch.setattr(netpause, "quiet", lambda now: False)
    monkeypatch.setattr(netpause, "login_test", lambda *_: REFUSED)
    args = ["daily", "resume-network", "alpha", "--database-file", str(database)]
    assert main([*args, "--root", str(places.root)]) == 3
    assert json.loads(capsys.readouterr().out)["resumed"] is False
    monkeypatch.setattr(netpause, "login_test", lambda *_: PASSED)
    assert main([*args, "--root", str(places.root)]) == 0
    assert state(places) == (True, True, True)


def test_the_login_test_uses_the_pulse_config_and_credentials(tmp_path, monkeypatch):
    import atlas.providers
    import atlas.runner

    places, seen = manager(tmp_path), {}

    def provider(path, credentials_file):
        seen["files"] = (path, credentials_file)
        return ProxyConfig.from_url("http://user:secret@192.0.2.1:8080")

    async def run(config, sink):
        seen["config"] = config
        return SimpleNamespace(to_dict=lambda: PASSED)

    monkeypatch.setattr(atlas.providers, "load_provider", provider)
    monkeypatch.setattr(atlas.runner, "run", run)
    assert REAL_LOGIN(places, "alpha") == PASSED
    pulse = places.root / "pulse"
    assert seen["files"] == (pulse / "c/alpha.toml", pulse / "s")
    config = seen["config"]
    assert (config.target, config.requests, config.processes) == ("generic_https", 5, 1)
    with pytest.raises(netpause.PauseError):
        netpause.entry(places, "gamma")
    assert netpause.passed(PASSED) and not netpause.passed(REFUSED)
    assert not netpause.passed({"successes": 0})


def test_a_browser_edit_the_settings_refuse_changes_nothing_and_is_reported(tmp_path):
    places = manager(tmp_path)
    before = places.browser.read_text()
    places.browser.write_text(before.replace('"alpha/residential"', '"alpha/residential", "x"'))
    edited = places.browser.read_text()
    held, problems = netpause.pause(places, "alpha", "alpha/residential", NOW)
    assert held == ["pulses", "daily"]
    assert problems and problems[0].startswith("browser settings refused the edit")
    assert places.browser.read_text() == edited
    assert not list(places.browser.parent.glob(".*.partial"))


async def test_a_daily_test_mostly_refused_raises_the_trigger(database, db):
    prepare(database, REGIONS)
    alpha, _beta = products(database, "alpha", "beta")
    hour = SimpleNamespace(db=db, fallback=datetime(2026, 10, 5, 13, tzinfo=UTC))

    def cell(network, *logins):
        countries = [batches.Country(f"C{i}", {}, login=login) for i, login in enumerate(logins)]
        manifest = {"provider": network, "product": "residential"}
        return daily_ingest.Cell(network, network, manifest, {}, countries)

    cells = [cell("alpha", (90, 100), (0, 50)), cell("alpha", (10, 10)), cell("beta", (40, 100))]
    await daily_ingest._login_triggers(hour, cells)
    rows = query(database, "SELECT severity,data FROM alerts WHERE kind='proxy_login_refused'")
    ((severity, data),) = rows  # alpha: 100 of 160 refused; beta: 40 of 100, below the share
    assert severity == "minor"
    assert (data["product_id"], data["refused"], data["requests"]) == (alpha, 100, 160)
    assert data["since"] == "2026-10-05T13:00:00+00:00" and data["source"] == "daily"


async def test_a_trigger_from_before_the_resume_does_not_ask_again(database, db, tmp_path):
    """The runs of the hour of the pause go on: hour 13's daily import, after the resume, still
    raises a trigger dated 13:00. Only a refusal after the resume asks again."""
    places, alpha, _ = await paused(database, db, tmp_path)
    with connect(database) as conn:
        assert login_pause.resume(conn, places, "alpha", lambda *_: PASSED, NOW)["posted"]
    await login_pause.daily_refused(db, NETWORK, COUNTS, NOW.replace(minute=0))
    assert await login_pause.login_pause(db, places.root, NOW) == NOTHING
    assert len(query(database, ASKS)) == 1
    later = datetime.now(UTC) + timedelta(hours=1)  # a daily test of an hour after the resume
    await login_pause.daily_refused(db, NETWORK, COUNTS, later)
    again = await login_pause.login_pause(db, places.root, NOW + timedelta(minutes=1))
    assert again["asked"] == ["alpha"] and len(query(database, ASKS)) == 2
    assert state(places) == (True, True, True) and len(query(database, PAUSES)) == 1


async def test_resuming_a_network_that_is_not_paused_posts_nothing(database, db, tmp_path):
    prepare(database, REGIONS)
    products(database, "alpha")
    places = manager(tmp_path)
    with connect(database) as conn:
        done = login_pause.resume(conn, places, "alpha", lambda *_: PASSED, NOW)
    assert (done["resumed"], done["posted"]) == (True, False)
    assert query(database, "SELECT count(*) FROM alerts") == [(0,)]


SEEN = "UPDATE alerts SET acknowledged_at=%s WHERE kind='network_pause_ask'"


async def test_the_ask_shows_a_refused_login_test_once_and_it_decides_nothing(
    database, db, tmp_path, monkeypatch, login
):
    monkeypatch.setattr(netpause, "login_test", lambda *args: login.append(args[1]) or REFUSED)
    places, _, done = await asked(database, db, tmp_path)
    assert done == ASKED and state(places) == (True, True, True)  # refused: still not paused
    ((_, data, message, _, _),) = query(database, ASKS)
    assert data["login"] == {
        "at": NOW.isoformat(),
        "verdict": "refused",
        "completed": 5,
        "successes": 0,
        "refused": 5,
        "payment": 0,
    }
    assert "Login test now: refused, 0 of 5 answered, 5 refused. NOT paused." in message
    await refused_pulses(tmp_path, database, db, k=12)
    later = await login_pause.login_pause(db, places.root, NOW + timedelta(hours=1))
    assert later["updated"] == ["alpha"] and login == ["alpha"]  # once per ask, not per trigger
    # The update keeps the ask's test, with its time: it is not run again.
    assert "Login test at 13:10 UTC: refused, 0 of 5 answered" in query(database, ASKS)[0][2]


@pytest.mark.parametrize(
    ("error", "words"),
    [
        (
            netpause.PauseError("alpha: no pulse fleet entry, so no login to test"),
            "could not run: alpha: no pulse fleet entry, so no login to test.",
        ),
        (RuntimeError("http://user:secret@192.0.2.1:8080 refused"), "could not run: RuntimeError."),
    ],
)
async def test_a_login_test_that_cannot_run_says_why_and_the_ask_posts(
    database, db, tmp_path, monkeypatch, error, words
):
    def broken(*_):
        raise error

    monkeypatch.setattr(netpause, "login_test", broken)
    _, _, done = await asked(database, db, tmp_path)
    assert done == ASKED
    ((_, data, message, _, _),) = query(database, ASKS)
    assert f"Login test now: {words} NOT paused." in message
    assert "secret" not in message and "secret" not in json.dumps(data)  # only our own words


async def test_a_login_test_past_its_timeout_could_not_run(database, db, tmp_path, monkeypatch):
    import time

    monkeypatch.setattr(ask_login, "TIMEOUT", 0.05)
    monkeypatch.setattr(netpause, "login_test", lambda *_: time.sleep(0.5) or PASSED)
    _, _, done = await asked(database, db, tmp_path)
    assert done == ASKED
    message = query(database, ASKS)[0][2]
    assert "Login test now: could not run: no result within 0.05 s. NOT paused." in message


async def test_an_ask_acknowledged_by_hand_pages_again_only_after_an_hour(
    database, db, tmp_path, login
):
    """Acknowledging by hand is "seen", not a decision: the ask reopens an hour later, with a
    fresh login test, run once (ASK-EVIDENCE-2)."""
    places, _, _ = await asked(database, db, tmp_path)
    with connect(database) as conn:
        conn.execute(SEEN, (NOW,))
    assert await login_pause.login_pause(db, places.root, NOW + timedelta(minutes=59)) == NOTHING
    assert [row[0] for row in query(database, ASKS)] == [True]
    done = await login_pause.login_pause(db, places.root, NOW + timedelta(minutes=60))
    assert done == NOTHING | {"reopened": ["alpha"]}
    ((acknowledged, _, message, _, occurrences),) = query(database, ASKS)
    assert not acknowledged and occurrences == 2
    reopened = "Login test now: passed, 5 of 5 answered, 0 refused. NOT paused, still "
    assert reopened + "awaiting a decision. To pause:" in message
    assert login == ["alpha", "alpha"]  # the reopened ask runs its login test again
    assert await login_pause.login_pause(db, places.root, NOW + timedelta(minutes=61)) == NOTHING
    assert login == ["alpha", "alpha"]  # once: the open ask is not tested again
    assert state(places) == (True, True, True)


async def test_keep_network_after_a_hand_acknowledgment_ends_the_ask(database, db, tmp_path, login):
    places, alpha, _ = await asked(database, db, tmp_path)
    with connect(database) as conn:
        conn.execute(SEEN, (NOW,))
        kept = network_choice.keep_network(conn, "alpha", NOW + timedelta(minutes=30))
    assert kept["kept"] and query(database, KEPT)[0][1]["product_id"] == alpha
    assert await login_pause.login_pause(db, places.root, NOW + timedelta(minutes=60)) == NOTHING
    assert [row[0] for row in query(database, ASKS)] == [True]
    assert query(database, TRIGGERS) == [(True,)]
    # A refusal after the keep is a new ask, with its own login test, not the old one reopened.
    later = datetime.now(UTC) + timedelta(minutes=5)
    await browser_trigger(tmp_path, database, alpha, refused=8, finished=later)
    tick = await login_pause.login_pause(db, places.root, later + timedelta(minutes=1))
    assert tick == ASKED and login == ["alpha", "alpha"]
    asks = query(database, ASKS)
    assert [row[0] for row in asks] == [True, False] and PASSED_WORDS in asks[1][2]
