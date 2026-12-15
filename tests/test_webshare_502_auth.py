"""WEBSHARE-502-AUTH-1: a gateway's 502 saying its own authentication service failed (webshare's
X-Webshare-Reason internal_error_auth_*) is the network's failure, recorded as gateway_auth: a
proxy error counted against it, never a "no exit" answer (answer classes, the low-availability
rule, the pulse "no exit" rule). Every other 502 stays "no exit". The pulse evaluator names a
network whose window holds enough of them in the digest (gateway_auth_failures, info)."""

import json

import pytest
from answer_classes_cases import config
from calculated_pulse_cases import T0, after, pulses
from census_pulse_cases import product
from helpers import Gateway, Network, server
from orchestrator_cases import prepare, query
from pulse_cases import evaluated, products, run, tape, window
from test_forbidden_host import grammar_data
from test_pulse_no_exit import JUDGED, OUTAGES, judged, stored

from atlas import GrammarProxy, JsonSink, ProxyConfig, RunConfig, RunOptions, outcome, proxy_login
from atlas import run as measure
from atlas.answers import Answers
from atlas.availability import failures, no_exit
from atlas.country_status import FAILING, LOW, DailyTest, status
from atlas.daily import tape as daily_tape
from atlas.models import Outcome
from atlas.orchestrator import pulse_gateway_auth
from atlas.providers.grammar import Grammar, answer_classes, grammar_ids, load_grammar
from atlas.storage import connect, seed
from atlas.targets import EchoIpTarget, TargetRegistry

pytest_plugins = ["test_storage", "orchestrator_cases"]

MARKER = ("x-webshare-reason", "internal_error_auth")
REASONS = ("queue_full", "circuit_breaker_open", "circuit_breaker_half_open", "timeout")
AUTH = "X-Webshare-Reason: internal_error_auth_queue_full\r\n"
OTHER = "X-Webshare-Reason: target_connect_unknown_error\r\n"  # webshare's "no exit" 502
FORBIDDEN = ("x-webshare-reason", "forbidden_host")
REGIONS = ("CA", "DE", "GB", "NL", "US")  # tor1, fra1, lon1, ams3, nyc3
ALERTS = (
    "SELECT severity,occurrences,acknowledged_at IS NOT NULL,data,message FROM alerts "
    "WHERE kind='gateway_auth_failures' ORDER BY alert_id"
)


def test_webshare_declares_its_auth_failure_answer_and_no_other_network_does():
    assert load_grammar("webshare").gateway_auth == MARKER
    proxy = GrammarProxy("webshare", "fixture1", "secret", parameters={"country": "us"})
    assert proxy.gateway_auth == MARKER and "gateway_auth" not in proxy.public()
    others = [p for p in grammar_ids() if p != "webshare"]
    assert others and all(load_grammar(p).gateway_auth is None for p in others)
    assert no_exit("webshare") == ("422", "502")  # LOWAVAIL-1 keeps 502 a "no exit" answer


def test_grammar_gateway_auth_validation():
    assert Grammar.parse(grammar_data()).gateway_auth is None
    parsed = Grammar.parse(grammar_data(gateway_auth={"header": "X-R", "contains": " Auth "}))
    assert parsed.gateway_auth == ("x-r", "auth")
    for value in ("x", {"header": "X-R"}, {"header": "X R", "contains": "a"}):
        with pytest.raises(ValueError, match="Grammar gateway_auth must name a header"):
            Grammar.parse(grammar_data(gateway_auth=value))


@pytest.mark.parametrize("reason", REASONS)
def test_the_gateways_own_502_with_the_reason_matches(reason):
    pairs = [(b"Content-Length", b"0"), (b"X-Webshare-Reason", f"internal_error_auth_{reason}")]
    assert outcome.gateway_auth(MARKER, "plain", 502, pairs)
    assert outcome.gateway_auth(MARKER, "connect", 502, dict(pairs[1:]))


def test_other_answers_do_not_match():
    pairs = [("X-Webshare-Reason", "internal_error_auth_queue_full")]
    assert not outcome.gateway_auth(None, "plain", 502, pairs)  # no marker declared
    assert not outcome.gateway_auth(MARKER, "tunnel", 502, pairs)  # the target's own 502
    assert not outcome.gateway_auth(MARKER, "plain", 503, pairs)
    assert not outcome.gateway_auth(
        MARKER, "plain", 502, [("X-Webshare-Reason", "target_read_eof")]
    )
    assert not outcome.gateway_auth(MARKER, "plain", 502, None)
    assert outcome.from_error(outcome.GATEWAY_AUTH) is outcome.Verdict.PROXY_ERROR


async def run_through(tmp_path, gateway, url, forbidden, auth=None):
    """Three requests to an echo target through the loopback `gateway`, by a network declaring
    the `forbidden` and `auth` markers (test_forbidden_host.run_through)."""
    targets = TargetRegistry()
    targets.register(EchoIpTarget("echo", url))
    async with server(gateway) as port:
        network = Network(ProxyConfig("http", "127.0.0.1", port, "u", "p"), "default")
        network.forbidden_host, network.gateway_auth = forbidden, auth
        config = RunConfig("echo", network, requests=3, concurrency=1)
        return await measure(config, JsonSink(tmp_path), RunOptions(targets=targets))


CASES = [
    (lambda h: Gateway(status=502, body=b"", headers=h), "http://localhost:9/", "http_status"),
    (
        lambda h: Gateway(auth=lambda *_: False, refusal=502, headers=h),
        "https://localhost:9/",
        "proxy_connect",
    ),
]


@pytest.mark.parametrize(("gateway", "url", "before"), CASES)
async def test_a_marked_502_is_gateway_auth_and_any_other_502_as_before(
    tmp_path, gateway, url, before
):
    """Through a loopback gateway, to a plain-HTTP request or to our CONNECT: the 502 with the
    reason is gateway_auth, a proxy error, its status kept; without the reason, or without the
    network's marker, it stays as before."""
    summary = await run_through(tmp_path / "a", gateway(AUTH), url, None, auth=MARKER)
    assert (summary.errors, summary.status_codes, summary.proxy_errors) == (
        {outcome.GATEWAY_AUTH: 3},
        {"502": 3},
        3,
    )
    plain = await run_through(tmp_path / "b", gateway(OTHER), url, None, auth=MARKER)
    assert (plain.errors, plain.status_codes) == ({before: 3}, {"502": 3})
    unmarked = await run_through(tmp_path / "c", gateway(AUTH), url, None)
    assert unmarked.errors == {before: 3}


async def test_the_forbidden_host_403_is_unchanged(tmp_path):
    gateway = Gateway(status=403, body=b"", headers="X-Webshare-Reason: forbidden_host\r\n")
    url = "http://localhost:9/"
    summary = await run_through(tmp_path, gateway, url, FORBIDDEN, auth=MARKER)
    assert (summary.errors, summary.status_codes) == ({proxy_login.ERROR: 3}, {"403": 3})


def test_an_auth_502_is_never_a_no_ip_answer():
    answers = Answers(config(answer_classes=answer_classes("webshare")))
    auth = Outcome(1, error=outcome.GATEWAY_AUTH, status=502, verdict="proxy_error")
    other = Outcome(1, error="http_status", status=502, verdict="proxy_error")
    assert [answers.add(auth, 0), answers.add(other, 1)] == ["answer", "no_inventory"]
    assert answers.no_inventory == 1


def test_an_auth_502_is_its_own_failure_and_never_makes_a_country_low_availability():
    errors = {"gateway_auth": 60, "http_status": 40}
    assert failures({"502": 100}, errors, 100) == {"502": 40, "gateway_auth": 60}
    codes = no_exit("webshare")
    plain = DailyTest.of(2, 100, {"502": 100}, {"http_status": 100})
    auth = DailyTest.of(2, 100, {"502": 100}, {"gateway_auth": 100})
    assert (status(plain, codes), status(auth, codes)) == (LOW, FAILING)
    # Mixed: the plain 502s are still most of the failures (60 of 100), so the country stays
    # low availability; the auth ones alone (60 of 100 above) never explain it.
    mixed = {"gateway_auth": 40, "http_status": 60}
    assert status(DailyTest.of(2, 100, {"502": 100}, mixed), codes) == LOW
    assert status(DailyTest.of(2, 100, {"502": 100}, errors), codes) == FAILING


async def test_a_pulse_of_plain_502s_stays_hidden(database, tmp_path):
    """webshare's other 502 on every request of pulses 6 and 7: no exits, no outage (as
    PULSE-NOEXIT-OUTAGE-1)."""
    seed(database)
    keys = await stored(tmp_path, database, [{"502": 100, "http_status": 100}] * 4)
    with connect(database) as conn:
        webshare = product(conn, "webshare")
        for target, (six, seven) in (("generic_http", keys[0:2]), ("generic_https", keys[2:4])):
            pulses(
                conn, webshare, [95] * 6 + [0, 0, 95], run_keys={6: six, 7: seven}, target=target
            )
    with connect(database) as conn:
        daily_tape.replay(conn, T0, after(9), fast=True)
        assert conn.execute(JUDGED).fetchall() == [(webshare, "pulse_finished", "no_exits")]
        assert conn.execute(OUTAGES).fetchall() == []


@pytest.mark.parametrize(
    "answers",
    [
        {"502": 100, "gateway_auth": 100},  # every answer the gateway's auth failure
        {"502": 100, "gateway_auth": 20, "http_status": 80},  # 80 "no exit": under the share
    ],
)
async def test_a_pulse_of_auth_502s_is_judged(database, tmp_path, answers):
    """Two such pulses: the first waits, the second is 'down' and opens the outage."""
    seed(database)
    keys = await stored(tmp_path, database, [answers] * 2)
    with connect(database) as conn:
        webshare = product(conn, "webshare")
        pulses(conn, webshare, [95] * 6 + [0, 0], run_keys=dict(zip((6, 7), keys, strict=True)))
    with connect(database) as conn:
        events = [(webshare, "pulse_finished", None), (webshare, "down", None)]
        assert judged(conn, 8) == (events, [(webshare, "DE", True)])


async def pulse_run(tmp_path, database, network, country, k, auth, plain=0, timeouts=0):
    """A 100-request pulse run of the network in window k: `auth` answers of the gateway's failing
    authentication service (502, gateway_auth), `plain` other 502s ("no exit") and `timeouts`."""
    failed = auth + plain
    rows = [(window(k), 100, failed + timeouts, 300)]
    key = await run(tmp_path, database, "pulse", window(k), network, country, rows)
    errors = json.dumps({"gateway_auth": auth, "http_status": plain, "timeout": timeouts})
    statuses = json.dumps({"502": failed})
    with connect(database) as conn:
        conn.execute(
            "UPDATE run_buckets SET errors=%s::jsonb,status_codes=%s::jsonb,proxy_errors=%s,"
            "timeouts=%s WHERE run_key=%s",
            (errors, statuses, failed, timeouts, key),
        )
        conn.execute(
            "UPDATE test_runs SET summary=summary||jsonb_build_object('completed',100,"
            "'status_codes',%s::jsonb,'errors',%s::jsonb) WHERE run_key=%s",
            (statuses, errors, key),
        )


@pytest.mark.parametrize(("auth", "plain", "opened"), [(100, 0, 1), (0, 100, 0)])
async def test_the_evaluator_counts_auth_502s_and_leaves_plain_ones_out(
    database, db, tmp_path, auth, plain, opened
):
    """DE and GB answer every pulse request with a 502, NL times out 60: the auth 502s make the
    window down (280 of 500 requests, 3 regions over); the "no exit" ones leave it (80 of 300)."""
    prepare(database, REGIONS)
    (webshare,) = products(database, "webshare")
    for country in ("DE", "GB"):
        await pulse_run(tmp_path, database, webshare, country, 0, auth=auth, plain=plain)
    for country, timeouts in (("NL", 60), ("CA", 10), ("US", 10)):
        await pulse_run(tmp_path, database, webshare, country, 0, 0, timeouts=timeouts)
    assert (await evaluated(db, 0))["opened"] == opened
    assert len(tape(database, "pulse_down")) == opened
    assert len(query(database, ALERTS)) == opened  # 200 of 500: the digest line too


async def test_the_digest_line_names_the_network_once_an_hour_and_clears(database, db, tmp_path):
    """30 of 100 in every region (30%): one info row for the hour, two windows; the next
    window's 5 of 100 (under SHARE) acknowledges it. It opens no outage of its own."""
    prepare(database, REGIONS)
    (webshare,) = products(database, "webshare")
    for k, auth in ((0, 30), (1, 30), (2, 5)):
        for country in REGIONS:
            await pulse_run(tmp_path, database, webshare, country, k, auth=auth)
    # Each evaluation starts at the newest settled window: one per window, as live.
    assert (await evaluated(db, 0))["opened"] == 0
    assert (await evaluated(db, 1))["opened"] == 0
    ((severity, occurrences, acknowledged, data, message),) = query(database, ALERTS)
    assert (severity, occurrences, acknowledged) == ("info", 2, False)
    assert data == {
        "product_id": webshare,
        "network": "webshare/residential",
        "share": 0.3,
        "gateway_auth": 150,
        "requests": 500,
        "since": window(0).isoformat(),
        "window_start": window(1).isoformat(),
    }
    assert message.startswith("webshare/residential: 30% of its pulse requests (150 of 500)")
    assert "Information only: nothing is paused." in message
    await evaluated(db, 2)
    assert [row[2] for row in query(database, ALERTS)] == [True]
    assert query(database, "SELECT count(*) FROM outages") == [(0,)]


@pytest.mark.parametrize(
    ("stats", "found"),
    [
        ({"requests": 500, "gateway_auth": 50}, True),  # 10%, 50 answers
        ({"requests": 500, "gateway_auth": 45}, False),  # 9%: under SHARE
        ({"requests": 100, "gateway_auth": 19}, False),  # 19%, under MIN answers
        ({"requests": 100, "gateway_auth": 20}, True),
        ({"requests": 100}, False),
    ],
)
def test_the_threshold(stats, found):
    assert (pulse_gateway_auth.SHARE, pulse_gateway_auth.MIN) == (0.1, 20)
    assert pulse_gateway_auth.failing(stats) is found
