"""The wider checks of scripts/server-alerts/checks.sh (MONITOR-1, #1094) on the fake Canada
server of server_alerts_fake: each failure is posted once, its recovery once, nothing between."""

from __future__ import annotations

import json
import subprocess
import sys
import time

import pytest
from server_alerts_fake import API_BLUE, HEAD, ROOT, STAGING, T0, Server, server

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="GNU tools (stat -c, flock)")
__all__ = ["server"]  # the fixture


def manager(server: Server) -> None:
    """The production manager on, with both logins."""
    server.unit("atlas-orchestrator.service")
    server.set("tls-8443", "")
    server.set("tls-8444", "")
    server.database()


def once(server: Server, service: str, detail: str, heal) -> None:
    """One message for the failure, none on the next check, one "recovered" after heal()."""
    assert server.check() == [f"{HEAD}{service}: check failed: {detail}"]
    server.now += 3600
    assert server.check() == []
    heal()
    assert server.check() == [f"{HEAD}{service}: recovered: ok again"]
    assert server.check() == []


def openssl_date(seconds: int) -> str:
    return time.strftime("%b %d %H:%M:%S %Y GMT", time.gmtime(seconds))


def test_a_healthy_server_posts_nothing(server: Server) -> None:
    manager(server)
    server.unit(API_BLUE)
    server.set("healthz-8090", '{"status": "ok"}')
    server.set("healthz-8080", '{"status": "ok"}')
    server.set("minis", "browser-1\t30\nbrowser-2\t45\n")
    assert server.check() == []
    queries = [json.loads(line)["query"] for line in server.fake.joinpath("psql-env.jsonl").open()]
    assert any("FROM job_runs" in q for q in queries) and any("FROM nodes" in q for q in queries)


def test_a_failed_health_check_is_posted_once_until_it_recovers(server: Server) -> None:
    server.set("disk", "99")
    once(server, "disk", "the home file system is 99% full", lambda: server.set("disk", "40"))


def test_memory_load_and_failed_system_units(server: Server) -> None:
    server.memory(4_000_000, 300_000)
    once(
        server,
        "memory",
        "only 7% of the memory is available",
        lambda: server.memory(4_000_000, 2_000_000),
    )
    server.load("8.01")
    once(server, "load", "the 15-minute load is 8.01 on 4 CPUs", lambda: server.load("8.00"))
    server.set("failed-system", "postgresql.service loaded failed failed PostgreSQL\n")
    once(
        server,
        "system units",
        "failed system units: postgresql.service",
        lambda: server.set("failed-system", None),
    )


def test_host_checks_run_once_for_both_environments(server: Server) -> None:
    server.memory(4_000_000, 100_000)
    server.run("check-all")
    assert [t.split(": ")[1] for t in server.posts()] == ["memory"]


def test_public_site_contract(server: Server) -> None:
    server.set("public-down-healthz", "")
    once(
        server,
        "public atlas.shifter.io/healthz",
        "https://atlas.shifter.io/healthz did not answer 200: no answer",
        lambda: server.set("public-down-healthz", None),
    )
    server.set("public-v1-version", '{"revision": "r"}')
    once(
        server,
        "public atlas.shifter.io/v1/version",
        "https://atlas.shifter.io/v1/version: missing builtAt, contract",
        lambda: server.set("public-v1-version", None),
    )


CERT = "certificate atlas.shifter.io"


def quiet_twice(server: Server) -> None:
    """A certificate check fails only on its third failure in a row (CERT-CHECK-1)."""
    assert server.check() == []
    assert server.check() == []


def test_a_certificate_with_few_days_left_pages_after_its_grace(server: Server) -> None:
    server.set("cert-end", openssl_date(server.now + 5 * 86400 + 60))
    quiet_twice(server)
    once(
        server,
        CERT,
        "the certificate of atlas.shifter.io expires in 5 day(s)",
        lambda: server.set("cert-end", openssl_date(server.now + 14 * 86400)),
    )
    server.set("cert-end", openssl_date(server.now + 40 * 86400))
    for _ in range(4):
        assert server.check() == []


def test_an_empty_certificate_read_is_no_certificate_not_0_days(server: Server) -> None:
    server.set("cert-none", "")
    quiet_twice(server)
    once(
        server,
        CERT,
        "no certificate read from atlas.shifter.io",
        lambda: server.set("cert-none", None),
    )


def test_a_certificate_read_that_heals_within_its_grace_posts_nothing(server: Server) -> None:
    server.set("cert-none", "")
    quiet_twice(server)
    server.set("cert-none", None)
    assert server.check() == []
    server.set("cert-none", "")
    quiet_twice(server)  # the count starts again after a good read
    state = server.home / "atlas" / "production" / "alerts-state"
    (state / "cert.strikes").write_text("not a number\n")
    assert server.check() == []
    assert (state / "cert.strikes").read_text() == "1\n"


def test_staging_watches_its_own_public_name(server: Server) -> None:
    server.set("public-healthz", '{"status": "degraded"}')
    texts = server.check("staging")
    assert texts == [
        f"{STAGING}public staging.atlas.shifter.io/healthz: check failed: "
        "https://staging.atlas.shifter.io/healthz: status is degraded"
    ]


def test_no_serving_colour_and_caddy(server: Server) -> None:
    server.unit(API_BLUE, active="inactive")
    once(
        server,
        "atlas-api serving",
        "no API colour is running",
        lambda: (
            server.unit(API_BLUE),
            server.set("healthz-8090", '{"status": "ok"}'),
        ),
    )
    server.set("healthz-8080", None)
    once(
        server,
        "Caddy port 8080 /healthz",
        "no answer on port 8080",
        lambda: server.set("healthz-8080", '{"status": "ok"}'),
    )


@pytest.mark.parametrize(
    ("rows", "detail"),
    [
        (
            "calculate\t60\tfailed\tTimeout: calculation took too long\n",
            "the last run failed: Timeout: calculation took too long",
        ),
        ("calculate\t601\tok\t\n", "late: last run 10 min ago"),
        ("", "no run in the last 2 days"),
    ],
)
def test_manager_jobs_failed_or_late(server: Server, rows: str, detail: str) -> None:
    manager(server)
    others = "".join(
        f"{j}\t60\tok\t\n"
        for j in ("estimates_release", "browser_plan", "raw_upload", "dbip_update")
    )
    server.set("jobs", rows + others)
    once(server, "manager job calculate", detail, lambda: server.set("jobs", None))


def test_jobs_are_not_read_while_the_manager_is_off(server: Server) -> None:
    server.database()
    server.set("jobs", "")
    assert server.check() == []
    queries = [json.loads(line)["query"] for line in server.fake.joinpath("psql-env.jsonl").open()]
    assert not any("job_runs" in q or "current_calculation" in q for q in queries)


def test_manager_jobs_read_with_the_managers_login(server: Server) -> None:
    manager(server)
    server.check()
    envs = [json.loads(line) for line in server.fake.joinpath("psql-env.jsonl").open()]
    users = {e["PGUSER"] for e in envs if "job_runs" in e["query"] or "FROM nodes" in e["query"]}
    assert users == {"manager"}
    assert {e["PGUSER"] for e in envs if "current_calculation" in e["query"]} == {"api"}
    assert all("default_transaction_read_only=on" in e["PGOPTIONS"] for e in envs)


# The calculation's age, the ingest's and the API login's connections: one test each, from the
# same production manager (one test held all three, over 60 s in CI, CI-TIME-2).


def test_calculation_age(server: Server) -> None:
    manager(server)
    server.set("calc-age", "21660")  # two 3-hour builds back to back: normal (CALC-LIMITS-3)
    assert server.check() == []
    server.set("calc-age", "22260")
    once(
        server,
        "calculation",
        "the published calculation is 371 min old",
        lambda: server.set("calc-age", "60"),
    )
    server.set("calc-age", "")
    once(
        server, "calculation", "no published calculation yet", lambda: server.set("calc-age", "60")
    )


def manager_and_hourly(server: Server) -> None:
    manager(server)
    server.unit("atlas-hourly.timer", LastTriggerUSec=f"@{T0 + 86400}")  # on time all test


def test_ingest_age(server: Server) -> None:
    manager_and_hourly(server)
    server.set("ingest-age", "5460")
    once(
        server,
        "ingest",
        "the newest stored test run is 91 min old",
        lambda: server.set("ingest-age", "60"),
    )


def test_api_connections(server: Server) -> None:
    manager_and_hourly(server)
    server.set("connections", "16\t-1")  # no role limit: 20
    once(
        server,
        "API connections",
        "the API login uses 16 of its 20 connections",
        lambda: server.set("connections", "15\t-1"),
    )


def test_hourly_and_pulse_timers_fire_on_time(server: Server) -> None:
    server.unit("atlas-pulse.timer", LastTriggerUSec=f"@{T0 - 3781}", ActiveEnterTimestamp="@1")
    # once() moves the clock by an hour before the recovery: the timer fired a minute before it
    once(
        server,
        "atlas-pulse.timer on time",
        "did not fire for 63 min",
        lambda: server.unit("atlas-pulse.timer", LastTriggerUSec=f"@{T0 + 3600 - 60}"),
    )
    since = f"@{server.now - 600}"
    server.unit("atlas-hourly.timer", LastTriggerUSec="", ActiveEnterTimestamp=since)
    assert server.check() == []  # just switched on, not fired yet
    server.unit("atlas-hourly.timer", active="inactive", LastTriggerUSec=f"@{T0 - 99999}")
    assert server.check() == []  # off: not watched


def test_a_mini_offline_for_30_minutes(server: Server) -> None:
    manager(server)
    server.set("minis", "browser-1\t60\nbrowser-2\t1801\n")
    once(
        server,
        "mini browser-2",
        "offline: last seen 30 min ago",
        lambda: server.set("minis", "browser-1\t60\nbrowser-2\t10\n"),
    )


def test_daily_all_good_heartbeat(server: Server) -> None:
    server.heartbeat_hour = "8"  # T0 is 08:00 UTC
    assert server.check() == ["Atlas production on canada-test: all good"]
    server.now += 1800
    assert server.check() == []  # once a day
    server.now += 86400
    server.set("disk", "99")
    texts = server.check()
    assert texts == [HEAD + "disk: check failed: the home file system is 99% full"]  # not all good


def test_install_copies_the_checks_beside_the_script(server: Server) -> None:
    server.run("install", "production")
    installed = server.home / "atlas" / "bin" / "server-alerts" / "checks.sh"
    assert installed.read_bytes() == (ROOT / "scripts" / "server-alerts" / "checks.sh").read_bytes()
    server.set("disk", "99")
    result = subprocess.run(
        ["bash", str(server.home / "atlas" / "bin" / "atlas-alerts"), "check", "production"],
        env=server.env(),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert server.posts()[-1] == HEAD + "disk: check failed: the home file system is 99% full"


def test_a_database_outage_is_one_message_not_one_per_query(server: Server) -> None:
    manager(server)
    server.unit("atlas-hourly.timer", LastTriggerUSec=f"@{T0}")
    server.set("db-down", "")
    assert server.check() == [HEAD + "database: check failed: SELECT 1 failed"]
    server.set("db-down", None)
    assert server.check() == [HEAD + "database: recovered: ok again"]


def test_silence_holds_every_message_until_it_ends(server: Server) -> None:
    result = server.run("silence", "production", "30")
    assert result.stdout.strip() == "Atlas production alerts silenced for 30 minute(s)"
    server.set("disk", "99")
    assert server.check() == []
    server.now += 30 * 60
    assert server.check() == [HEAD + "disk: check failed: the home file system is 99% full"]
    server.run("silence", "production", "10")
    server.run("silence", "production", "0")
    server.set("disk", "40")
    assert server.check() == [HEAD + "disk: recovered: ok again"]
    assert server.run("silence", "production", "soon", check=False).returncode == 1


def test_just_switched_on_is_not_late(server: Server) -> None:
    """The jobs, the calculation and the ingest wait one limit after their unit is switched on."""
    manager(server)
    on = f"@{server.now - 300}"
    server.unit("atlas-orchestrator.service", ActiveEnterTimestamp=on)
    server.unit("atlas-hourly.timer", LastTriggerUSec="", ActiveEnterTimestamp=on)
    server.set("jobs", "")  # off for days: no run in the last 2 days
    server.set("calc-age", "99999")
    server.set("ingest-age", "99999")
    assert server.check() == []
    server.now += 601  # calculate, estimates_release and browser_plan are due now
    texts = server.check()
    assert [t.split(": ")[1] for t in texts] == [
        "manager job calculate",
        "manager job estimates_release",
        "manager job browser_plan",
    ]
    server.now += 5400 + 3600  # the ingest's limit plus an hour
    services = [t.split(": ")[1] for t in server.check()]
    assert "ingest" in services and "calculation" not in services
    server.now += 13200  # the calculation's limit (370 min, CALC-LIMITS-3) after the switch-on
    assert "calculation" in [t.split(": ")[1] for t in server.check()]


def test_a_check_that_stops_running_is_closed(server: Server) -> None:
    manager(server)
    server.set("minis", "browser-1\t9999\nbrowser-2\t10\n")
    server.set("calc-age", "99999")
    assert len(server.check()) == 2
    server.set("minis", "browser-2\t10\n")  # browser-1 left the node list
    assert server.check() == [HEAD + "mini browser-1: recovered: no longer checked"]
    server.unit("atlas-orchestrator.service", active="inactive", filestate="disabled")
    assert server.check() == [HEAD + "calculation: recovered: no longer checked"]


def test_an_unreadable_node_list_is_reported(server: Server) -> None:
    manager(server)
    server.set("nodes-down", "")
    once(
        server,
        "manager nodes",
        "the nodes table could not be read",
        lambda: server.set("nodes-down", None),
    )


def test_silence_with_a_leading_zero(server: Server) -> None:
    assert server.run("silence", "production", "08").stdout.startswith("Atlas production alerts")
    server.set("disk", "99")
    assert server.check() == []


def droplets_cli(server: Server, script: str) -> None:
    """A fake `atlas` in the environment's venv and the DigitalOcean token file beside it."""
    cli = server.home / "atlas" / "production" / "venv" / "bin" / "atlas"
    cli.parent.mkdir(parents=True, exist_ok=True)
    cli.write_text(f'#!/bin/sh\necho "$@" > {server.fake}/atlas-args\n{script}\n')
    cli.chmod(0o755)
    token = server.home / "atlas" / "production" / ".secrets" / "do-token"
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text("x")


def lines(pulses: str) -> str:
    return f"printf 'workers\\tok\\t0 up, 0 orphans\\npulses\\t{pulses}\\ncount\\tok\\t1 up\\n'"


def test_droplet_orphans_and_count(server: Server) -> None:
    droplets_cli(server, lines("failed\\t1 up, 1 orphans: pulse-b") + "; exit 3")
    once(
        server,
        "droplets pulses",
        "1 up, 1 orphans: pulse-b",
        lambda: droplets_cli(server, lines("ok\\t0 up, 0 orphans")),
    )
    args = (server.fake / "atlas-args").read_text().split()
    assert args[:2] == ["daily", "droplets"] and args[3].endswith("/.secrets/do-token")


def test_droplets_unreadable_then_not_checked(server: Server) -> None:
    droplets_cli(server, "echo 'Traceback'; echo 'TokenError: empty'; exit 1")
    assert server.check() == [
        HEAD + "droplets: check failed: atlas daily droplets failed (exit 1): TokenError: empty"
    ]
    (server.home / "atlas" / "production" / ".secrets" / "do-token").unlink()
    assert server.check() == [HEAD + "droplets: recovered: no longer checked"]
    assert server.check() == []


def test_a_cloud_read_again_closes_its_list_failure(server: Server) -> None:
    droplets_cli(server, "printf 'list\\tfailed\\tnot listed (TokenError)\\n'; exit 3")
    assert server.check() == [HEAD + "droplets list: check failed: not listed (TokenError)"]
    droplets_cli(server, lines("ok\\t0 up, 0 orphans"))
    assert server.check() == [HEAD + "droplets list: recovered: no longer checked"]
    assert not list((server.home / "atlas" / "production" / "alerts-state").glob("*.down"))


def image_cli(server: Server, script: str) -> None:
    """A fake `atlas` in the environment's venv and the daily template beside it."""
    cli = server.home / "atlas" / "production" / "venv" / "bin" / "atlas"
    cli.parent.mkdir(parents=True, exist_ok=True)
    cli.write_text(f'#!/bin/sh\necho "$@" > {server.fake}/atlas-args\n{script}\n')
    cli.chmod(0o755)
    (server.home / "atlas" / "production" / "daily" / "template").mkdir(parents=True, exist_ok=True)


def test_an_image_that_no_longer_fits_the_code(server: Server) -> None:
    """IMAGE-AUTO-1: `atlas daily image` lines become one check each."""
    image_cli(
        server,
        "printf 'dependencies\\tfailed\\tdependencies changed: rebuild\\n"
        "db-ip\\tok\\tnew\\n'; exit 3",
    )
    once(
        server,
        "image dependencies",
        "dependencies changed: rebuild",
        lambda: image_cli(server, "printf 'dependencies\\tok\\tsame\\ndb-ip\\tok\\tnew\\n'"),
    )
    args = (server.fake / "atlas-args").read_text().split()
    assert args[:3] == ["daily", "image", "--template"]
    assert args[3].endswith("/production/daily/template") and args[5].endswith("images.json")


def test_an_image_check_that_cannot_run_then_is_not_checked(server: Server) -> None:
    image_cli(server, "echo 'Traceback'; echo 'KeyError: x'; exit 1")
    assert server.check() == [
        HEAD + "image: check failed: atlas daily image failed (exit 1): KeyError: x"
    ]
    (server.home / "atlas" / "production" / "daily" / "template").rmdir()
    assert server.check() == [HEAD + "image: recovered: no longer checked"]


def public_build(server: Server, path: str, generated_at: str | None) -> None:
    """The public answer of path (such as "v1/home?range=30d") carries generated_at."""
    body = None if generated_at is None else json.dumps({"generatedAt": generated_at})
    server.set("public-" + path.replace("/", "-"), body)


def test_public_answers_from_two_builds_for_15_minutes(server: Server) -> None:
    """#1267: through the CDN, home?range=30d and the networks list kept the 15:10 build while
    every other range served 16:10; a mix shorter than 15 minutes (a build reaching the CDN) is
    not posted."""
    for path in ("v1/home?range=30d", "v1/networks"):
        public_build(server, path, "2026-11-16T15:10:00.000Z")
    assert server.check() == []
    server.now += 840
    assert server.check() == []
    server.now += 60
    service = "public atlas.shifter.io snapshot"
    assert server.check() == [
        f"{HEAD}{service}: check failed: two builds served for 15 min: "
        "2026-11-16T15:10:00.000Z: /v1/networks, /v1/home?range=30d; g: 11 answers"
    ]
    server.now += 3600
    assert server.check() == []
    public_build(server, "v1/networks", None)
    public_build(server, "v1/home?range=30d", "g")
    assert server.check() == [f"{HEAD}{service}: recovered: ok again"]
    public_build(server, "v1/overlap?range=7d", "2026-11-16T15:10:00.000Z")
    assert server.check() == []  # a new mix waits its own 15 minutes
    server.now += 900
    assert len(server.check()) == 1


def test_a_public_answer_that_does_not_answer_fails_the_snapshot_check(server: Server) -> None:
    server.set("public-down-v1-targets?range=24h", "")
    once(
        server,
        "public atlas.shifter.io snapshot",
        "https://atlas.shifter.io/v1/targets?range=24h did not answer 200",
        lambda: server.set("public-down-v1-targets?range=24h", None),
    )
