"""ECHO-REFUSED-1: a gateway's BARE 403 to a request for our IP-check host is ours (proxy_auth,
the forbidden host) for every network, with or without a grammar marker; the alerts name the
host. From 11 Dec 2026 the gateways of fleetproxy, proxyempire and nodemaven answered every
request to ip-info.com so, and their pulses opened outages. Bare, from the operator's capture:
status 403, an empty body, and no header but "Connection: close"."""

import asyncio
from datetime import timedelta
from functools import partial

import pytest
from census_pulse_cases import batch, batch_run
from helpers import Gateway, server
from orchestrator_cases import prepare, query, set_setting
from psycopg.types.json import Jsonb
from pulse_cases import evaluated, products, run, window
from test_echo_urls import echo_network
from test_login_pause import ASKS, NETWORK, NOW, PASSED, REAL_LOGIN, manager
from test_network_protocol import tls_pair
from test_proxy_login import ALERTS, REGIONS

from atlas import JsonSink, ProxyConfig, RunConfig, RunOptions, netpause, proxy_login
from atlas import run as measure
from atlas.orchestrator import login_pause, pulse_login, upload_refused
from atlas.providers.grammar import load_grammar
from atlas.storage import connect
from atlas.targets import BrowserTarget, EchoIpTarget, TargetRegistry, echo_host, registry
from atlas.transport import HttpTransport

pytest_plugins = ["test_storage", "orchestrator_cases"]

BARE = b"HTTP/1.1 403 Forbidden\r\n\r\n"  # fleetproxy and proxyempire
CLOSE = b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n"  # nodemaven
TYPED = b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/html\r\n\r\n"
SIZED = b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
BODY = b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\nForbidden"
OWN = {"generic_http": "http://localhost:9/", "generic_https": "https://localhost:9/"}
IPIFY = {"generic_http": "http://api.ipify.org/", "generic_https": "https://api.ipify.org/"}
NETWORKS = ("fleetproxy", "proxyempire", "nodemaven")
BEFORE = {"generic_http": "http_status", "generic_https": "proxy_connect"}  # without the rule


class Refusing:
    """A gateway that answers every request, plain or CONNECT, with `answer` and closes."""

    def __init__(self, answer):
        self.answer, self.requests = answer, []

    async def __call__(self, reader, writer):
        self.requests.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(self.answer)
        await writer.drain()


async def through(tmp_path, answer, target, echo, *, url=None, targets=None):
    """Three requests for `target` through a Refusing gateway, the network's echo URLs `echo`."""
    gateway = Refusing(answer)
    async with server(gateway) as port:
        proxy = echo_network(ProxyConfig("http", "127.0.0.1", port), echo)
        config = RunConfig(target, proxy, requests=3, concurrency=1, processes=1, target_url=url)
        options = RunOptions(targets=targets) if targets else RunOptions()
        result = await measure(config, JsonSink(tmp_path), options)
    return result, gateway.requests


def test_bare_is_the_captured_form_only():
    for leg in ("plain", "connect"):
        assert proxy_login.bare(leg, 403, [])
        assert proxy_login.bare(leg, 403, None)
        assert proxy_login.bare(leg, 403, [(b"Connection", b"close")])
        assert proxy_login.bare(leg, 403, {"Connection": "Close"})
    assert not proxy_login.bare("plain", 403, [("Connection", "keep-alive")])
    assert not proxy_login.bare("plain", 403, [("Connection", "close"), ("Content-Length", "0")])
    assert not proxy_login.bare("plain", 403, [("Content-Type", "text/html")])
    assert not proxy_login.bare("connect", 403, {"Server": "Cisco Umbrella"})
    assert not proxy_login.bare("plain", 403, [], b"Forbidden")
    assert not proxy_login.bare("tunnel", 403, [])  # from inside a tunnel: the target's
    assert not proxy_login.bare("plain", 404, [])
    assert not proxy_login.bare("connect", None, [])


def test_echo_host_is_our_ip_check_host_only():
    plain = ProxyConfig("http", "127.0.0.1", 8080)
    network = echo_network(plain, IPIFY)
    http, https = registry.get("generic_http"), registry.get("generic_https")
    assert echo_host(http, "http://ip-info.com/myip", plain)
    assert echo_host(https, "https://ip-info.com/myip", plain)
    assert echo_host(http, "https://ip-info.com/myip", plain)  # an https-only network's move
    assert echo_host(http, "http://api.ipify.org/", network)  # the network's own echo URL
    assert echo_host(https, "https://ip-info.com/myip", network)
    assert not echo_host(http, "http://api.ipify.org/", plain)
    assert not echo_host(http, "http://echo.example.test/ip", network)  # given with the run
    adhoc = EchoIpTarget("echo", "http://ip-info.com/myip")
    assert not echo_host(adhoc, adhoc.url, plain)
    page = BrowserTarget("generic_https", "https://ip-info.com/")
    assert not echo_host(page, page.url, plain)


@pytest.mark.parametrize("answer", [BARE, CLOSE])
@pytest.mark.parametrize("target", ["generic_http", "generic_https"])
@pytest.mark.parametrize("echo", [OWN, {}])
async def test_a_bare_403_on_our_ip_check_host_is_ours(tmp_path, answer, target, echo):
    """On the plain leg (generic_http) and on the CONNECT (generic_https), at the network's own
    echo URL and at the built-in one, with no grammar marker."""
    result, requests = await through(tmp_path, answer, target, echo)
    assert (result.errors, result.status_codes) == ({proxy_login.ERROR: 3}, {"403": 3})
    assert proxy_login.summary_refused(result.to_dict())
    host = (echo.get(target) or registry.get(target).url).split("/")[2]
    first = b"GET http://" if target == "generic_http" else b"CONNECT "
    assert all(r.startswith(first + host.encode()) for r in requests)


@pytest.mark.parametrize("answer", [TYPED, SIZED])
@pytest.mark.parametrize("target", ["generic_http", "generic_https"])
async def test_a_403_with_a_header_is_not_bare(tmp_path, answer, target):
    result, _ = await through(tmp_path, answer, target, OWN)
    assert result.errors == {BEFORE[target]: 3}


async def test_a_403_with_a_body_is_not_bare(tmp_path):
    result, _ = await through(tmp_path, BODY, "generic_http", OWN)
    assert result.errors == {"http_status": 3}


async def test_a_bare_403_for_another_target_or_host_keeps_todays_counting(tmp_path):
    targets = TargetRegistry()
    targets.register(EchoIpTarget("echo", OWN["generic_http"]))
    other, _ = await through(tmp_path / "a", BARE, "echo", OWN, targets=targets)
    assert other.errors == {"http_status": 3}
    given, requests = await through(
        tmp_path / "b", BARE, "generic_http", OWN, url="http://echo.example.test/ip"
    )
    assert all(r.startswith(b"GET http://echo.example.test/ip ") for r in requests)
    assert given.errors == {"http_status": 3}


async def test_a_bare_403_from_inside_the_tunnel_never_counts(tmp_path):
    async def origin(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(BARE)
        await writer.drain()

    tls_server, tls_client = tls_pair()
    async with server(origin, tls=tls_server) as origin_port, server(Gateway()) as port:
        echo = {"generic_https": f"https://localhost:{origin_port}/"}
        proxy = echo_network(ProxyConfig("http", "127.0.0.1", port), echo)
        result = await measure(
            RunConfig("generic_https", proxy, requests=3, concurrency=1, processes=1),
            JsonSink(tmp_path),
            RunOptions(transport_factory=partial(HttpTransport, ssl_context=tls_client)),
        )
    assert (result.errors, result.status_codes) == ({"http_status": 3}, {"403": 3})


def test_the_three_networks_ask_their_own_ip_check_host():
    for name in NETWORKS:
        assert dict(load_grammar(name).echo_urls) == IPIFY
        assert load_grammar(name).forbidden_host is None  # the generic rule covers them
        assert proxy_login.echo_hosts(name) == "api.ipify.org"
    assert proxy_login.echo_hosts("alpha") == proxy_login.echo_hosts(None) == "ip-info.com"


async def test_the_resume_login_test_asks_the_networks_own_ip_check_host(tmp_path, monkeypatch):
    """netpause.login_test (`resume-network`, the ask's test) runs through runner.run, so a
    network with its own echo URL is tested there, not at the host its gateway refuses."""
    import atlas.providers

    places, gateway = manager(tmp_path), Refusing(BARE)
    async with server(gateway) as port:
        network = echo_network(ProxyConfig("http", "127.0.0.1", port), IPIFY)
        monkeypatch.setattr(atlas.providers, "load_provider", lambda *_, **__: network)
        summary = await asyncio.to_thread(REAL_LOGIN, places, "alpha")
    assert len(gateway.requests) == netpause.LOGIN_REQUESTS
    assert all(r.startswith(b"CONNECT api.ipify.org:443 ") for r in gateway.requests)
    assert summary["errors"] == {proxy_login.ERROR: netpause.LOGIN_REQUESTS}


def test_the_inference_needs_mostly_403s_and_more_than_the_logins():
    assert proxy_login.forbidden(60, 100, 40) and proxy_login.forbidden(100, 100, 0)
    assert not proxy_login.forbidden(49, 100, 0)
    assert not proxy_login.forbidden(50, 100, 50)  # a 407 refusal with as many 403s stays one
    assert proxy_login.forbiddens({"403": 7, "407": 2}) == 7
    assert proxy_login.logins({"401": 1, "402": 2, "407": 3, "403": 9}) == 6
    assert proxy_login.forbiddens(None) == proxy_login.logins(None) == 0
    base = {"refused": 100, "payment": 0}
    assert (
        pulse_login._text(base | {"forbidden": 100, "logins": 0}) == pulse_login.FORBIDDEN_MESSAGE
    )
    assert pulse_login._text(base | {"forbidden": 50, "logins": 50}) == pulse_login.MESSAGE
    assert pulse_login._text(base) == pulse_login.MESSAGE
    paid = {"refused": 100, "payment": 100, "forbidden": 0, "logins": 100}
    assert pulse_login._text(paid) == pulse_login.PAYMENT_MESSAGE


def test_the_refused_runs_error_names_the_forbidden_host():
    refused = {"completed": 4, "errors": {proxy_login.ERROR: 3}}
    forbidden = upload_refused.failure(refused | {"status_codes": {"403": 3, "200": 1}})
    assert forbidden == f"account refused: 3 of 4 ({proxy_login.FORBIDDEN_TAG})"
    mixed = upload_refused.failure(refused | {"status_codes": {"403": 1, "407": 2, "200": 1}})
    assert mixed == "account refused: 3 of 4 (login refused)"


def forbidden_hour(database, product, countries, k=0):
    """Pulse runs of window 0 not imported as refused for the IP-check host, their error the one
    upload_refused writes (failure), so the writer and the evaluator's SQL agree."""
    summary = {"completed": 100, "errors": {proxy_login.ERROR: 100}, "status_codes": {"403": 100}}
    with connect(database) as conn:
        for country in countries:
            made = batch(conn, "pulse", window(k), country=country)
            counts = {"successes": 0, "proxy_errors": 100, "timeouts": 0, "refused_count": 100}
            batch_run(conn, made, product, window(k) + timedelta(minutes=1), **counts)
        conn.execute(
            "UPDATE batch_runs SET status='failed',error=%s WHERE run_key IS NULL",
            (upload_refused.failure(summary),),
        )


async def forbidden_buckets(tmp_path, database, product, countries):
    """Imported pulse runs of window 0 whose buckets hold 100 bare 403s each."""
    for country in countries:
        rows = [(window(0), 100, 100, 300)]
        key = await run(tmp_path, database, "pulse", window(0), product, country, rows)
        with connect(database) as conn:
            conn.execute(
                "UPDATE run_buckets SET errors=%s,status_codes=%s,proxy_errors=100,timeouts=0 "
                "WHERE run_key=%s",
                (Jsonb({proxy_login.ERROR: 100}), Jsonb({"403": 100}), key),
            )


@pytest.mark.parametrize("imported", [False, True])
async def test_a_window_refused_for_the_ip_check_host_names_it(
    database, db, tmp_path, monkeypatch, imported
):
    monkeypatch.setattr(netpause, "login_test", lambda *_: PASSED)  # the ask's, information only
    prepare(database, REGIONS)
    places = manager(tmp_path)
    await set_setting(db, "browser.settings_file", str(places.browser))
    (alpha,) = products(database, "alpha")
    if imported:
        await forbidden_buckets(tmp_path, database, alpha, ("DE", "GB"))
    else:
        forbidden_hour(database, alpha, ("DE", "GB"))
    assert (await evaluated(db, 0))["opened"] == 0
    ((severity, _, acknowledged, data, message),) = query(database, ALERTS)
    assert (severity, acknowledged) == ("major", False)
    assert (data["forbidden"], data["logins"], data["refused"]) == (200, 0, 200)
    assert message.startswith(
        "alpha/residential: the gateway refuses the IP-check host ip-info.com with a 403 on 100% "
        "of its pulse requests in 2 regions (fra1, lon1) since 2026-10-05 12:00 UTC."
    )
    assert (await login_pause.login_pause(db, places.root, NOW))["asked"] == ["alpha"]
    ((_, data, message, _, _),) = query(database, ASKS)
    assert data["reason"] == proxy_login.FORBIDDEN_TAG
    assert message.startswith(
        "alpha: the gateway refuses the IP-check host ip-info.com (HTTP 403 on 200 of 200 "
        "requests since 12:00 UTC): our measuring host, not its login."
    )


async def test_a_daily_test_refused_for_the_ip_check_host_says_so(database, db, tmp_path):
    prepare(database, REGIONS)
    products(database, "alpha")
    counts = {"refused": 90, "requests": 100, "payment": 0, "forbidden": 90, "logins": 0}
    await login_pause.daily_refused(db, NETWORK, counts, NOW.replace(minute=0))
    ((_, _, _, data, message),) = query(database, ALERTS)
    assert data["forbidden"] == 90
    assert message == (
        "alpha: 90 of 100 daily test requests of the hour 2026-10-05 13:00 UTC were refused for "
        "the IP-check host (HTTP 403)."
    )


def test_webshare_keeps_its_marker_and_moves_to_its_new_host():
    marker = load_grammar("webshare").forbidden_host
    reason = {"X-Webshare-Reason": "client_connect_forbidden_host_account"}  # 11 Dec, api.ipify.org
    assert proxy_login.forbidden_host(marker, "connect", 403, reason)
    assert proxy_login.forbidden_host(marker, "plain", 403, reason)
    assert proxy_login.echo_hosts("webshare") == "icanhazip.com"
    # icanhazip.com answers the address and a final newline: one bare IP, as the echo rule wants.
    own = EchoIpTarget("generic_https", load_grammar("webshare").echo_urls["generic_https"])
    assert own.assess(200, b"203.0.113.8\n").ip == "203.0.113.8"
    assert own.assess(200, b"2001:db8::8\n").ip == "2001:db8::8"


# An open ask holding a trigger stored before ECHO-REFUSED-1 (no forbidden or logins counts) that
# no longer comes back from the database (a browser run older than the browser window), so the
# ask's counts read its stored copy.
STORED = {
    "kind": "browser",
    "run": "stored-before",
    "batch": 1,
    "target": "x_web",
    "country": "US",
    "refused": 10,
    "requests": 10,
    "payment": 0,
    "since": "2026-10-05T11:00:00+00:00",
}
OLD_TRIGGERS = (
    "UPDATE alerts SET data=jsonb_set(data,'{triggers}',data->'triggers'||%s) "
    "WHERE kind='network_pause_ask'"
)


async def test_an_ask_open_before_the_deploy_is_updated(database, db, tmp_path, monkeypatch):
    monkeypatch.setattr(netpause, "login_test", lambda *_: PASSED)
    prepare(database, REGIONS)
    places = manager(tmp_path)
    await set_setting(db, "browser.settings_file", str(places.browser))
    (alpha,) = products(database, "alpha")
    forbidden_hour(database, alpha, ("DE", "GB"))
    await evaluated(db, 0)
    assert (await login_pause.login_pause(db, places.root, NOW))["asked"] == ["alpha"]
    query(database, OLD_TRIGGERS + " RETURNING alert_id", (Jsonb([STORED]),))
    forbidden_hour(database, alpha, ("DE", "GB"), k=12)
    await evaluated(db, 12)
    later = await login_pause.login_pause(db, places.root, NOW + timedelta(hours=1))
    assert later["updated"] == ["alpha"]
    ((_, data, _, _, _),) = query(database, ASKS)
    assert (data["forbidden"], data["refused"], data["requests"]) == (400, 410, 410)
    assert data["reason"] == proxy_login.FORBIDDEN_TAG
