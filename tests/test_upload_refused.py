"""PULSE-REFUSED-SKIP-1: a pulse or census upload mostly refused for our account (proxy_login)
is not imported. Its run fails "account refused", it is spooled, the node gets 200 ingested:
false (also on a retry), its refusal counts stay on batch_runs and its hour is recorded as not
measured; the pulse evaluator still raises proxy_login_refused and the pause ask from them. A
partly refused upload is imported as before."""

import logging
from datetime import timedelta

import pytest
from census_pulse_cases import batch, batch_run
from helpers import FakeTransport
from orchestrator_cases import planned_run, prepare, product_id, query, set_setting
from pulse_cases import evaluated, products, window
from test_login_pause import ASKED, NOW, PASSED, manager
from test_proxy_login import ALERTS, REGIONS
from test_storage import measurement

from atlas import netpause
from atlas.models import Outcome
from atlas.orchestrator import login_pause
from atlas.orchestrator.archive import pack
from atlas.storage import connect

pytest_plugins = ["test_storage", "orchestrator_cases"]

RUN = "SELECT status,error,run_key,requests,refused_count,payment_count FROM batch_runs"
STORED = (
    "SELECT (SELECT count(*) FROM test_runs),(SELECT count(*) FROM run_buckets),"
    "(SELECT count(*) FROM run_geo_buckets),(SELECT count(*) FROM run_enrichments)"
)
HOURS = "SELECT product_id,hour,reason FROM not_measured_hours"
ASK_REASON = "SELECT data->>'reason' FROM alerts WHERE kind='network_pause_ask'"


def refusing(refused, status=407):
    """A transport factory whose first `refused` requests of the run the gateway refuses."""
    seen = [0]

    class Refusing(FakeTransport):
        async def execute(self, target, *, context=None):
            seen[0] += 1
            if seen[0] <= refused:
                return Outcome(1.0, error="proxy_auth", status=status)
            return await super().execute(target, context=context)

    return Refusing


async def upload(database, db, client, tmp_path, *, refused, kind="pulse", status=407):
    """A 4-request run of `kind` with `refused` requests refused, uploaded twice (a retry after a
    lost response): the batch id and both replies."""
    await set_setting(db, "raw.spool_dir", str(tmp_path / "spool"))
    batch_id, headers = await planned_run(database, db, client)
    query(database, "UPDATE test_batches SET kind=%s RETURNING batch_id", (kind,))
    factory = refusing(refused, status)
    directory = await measurement(tmp_path / "run", requests=4, transport_factory=factory)
    body = pack(directory, tmp_path / "run.tar.gz").read_bytes()
    replies = []
    for _ in range(2):
        reply = await client.post(f"/v1/results?batch_id={batch_id}", data=body, headers=headers)
        assert reply.status == 200, await reply.text()
        replies.append(await reply.json())
    return batch_id, replies


@pytest.mark.parametrize(
    ("status", "reason", "payment"),
    [(407, "login refused", 0), (402, "payment required", 3)],
)
async def test_a_mostly_refused_pulse_upload_is_spooled_and_not_imported(
    database, db, client, tmp_path, caplog, status, reason, payment
):
    caplog.set_level(logging.INFO, logger="atlas.orchestrator.upload_refused")
    batch_id, replies = await upload(database, db, client, tmp_path, refused=3, status=status)
    answer = {"ok": True, "ingested": False, "status": "failed", "reason": "account_refused"}
    assert replies == [answer, answer]  # the retry gets the same answer, no 409
    assert query(database, STORED) == [(0, 0, 0, 0)]
    error = f"account refused: 3 of 4 ({reason})"
    assert query(database, RUN) == [("failed", error, None, 4, 3, payment)]
    assert query(database, "SELECT status FROM test_batches") == [("failed",)]
    (spooled,) = (tmp_path / "spool").glob("*/*/*/*/fixture/*.tar.gz")
    assert spooled.name.startswith(f"pulse-b{batch_id}-")
    ((product, hour, why),) = query(database, HOURS)
    assert product == product_id(database, "fixture", "residential")
    (start,) = query(database, "SELECT start_at FROM test_batches")[0]
    assert hour == start.replace(minute=0, second=0, microsecond=0)
    assert why == "account refused (PULSE-REFUSED-SKIP-1)"
    lines = [r.getMessage() for r in caplog.records if r.name.endswith("upload_refused")]
    assert lines == [f"pulse upload of batch {batch_id} (fixture) not imported: {error}"]


async def test_a_partly_refused_pulse_upload_is_imported(database, db, client, tmp_path):
    _, replies = await upload(database, db, client, tmp_path, refused=1)
    assert replies[0]["ingested"] and replies[0]["run_key"] == replies[1]["run_key"]
    assert query(database, "SELECT count(*) FROM test_runs") == [(1,)]
    assert query(database, RUN) == [("done", None, replies[0]["run_key"], 4, None, None)]
    assert query(database, HOURS) == []


async def test_a_mostly_refused_census_opens_no_outage_and_no_rerun(database, db, client, tmp_path):
    _, replies = await upload(database, db, client, tmp_path, refused=4, kind="census")
    assert replies[0]["reason"] == "account_refused"
    assert query(database, STORED) == [(0, 0, 0, 0)]
    assert query(database, RUN) == [
        ("failed", "account refused: 4 of 4 (login refused)", None, 4, 4, 0)
    ]
    assert query(database, "SELECT count(*) FROM test_batches") == [(1,)]  # no census_retry
    assert query(database, "SELECT count(*) FROM outages") == [(0,)]


def refused_hour(database, product, countries, *, payment=0):
    """Pulse runs of window 0 that were not imported as mostly refused: counts on batch_runs."""
    with connect(database) as conn:
        for country in countries:
            made = batch(conn, "pulse", window(0), country=country)
            counts = {"successes": 0, "proxy_errors": 100, "timeouts": 0}
            refused = {"refused_count": 100, "payment_count": payment}
            batch_run(conn, made, product, window(0) + timedelta(minutes=1), **counts, **refused)
        conn.execute("UPDATE batch_runs SET status='failed',error='account refused: 100 of 100'")


@pytest.mark.parametrize("payment", [0, 100])
async def test_a_refused_hour_not_imported_still_raises_the_alert_and_the_ask(
    database, db, tmp_path, monkeypatch, payment
):
    monkeypatch.setattr(netpause, "login_test", lambda *args: PASSED)  # information only
    prepare(database, REGIONS)
    places = manager(tmp_path)
    await set_setting(db, "browser.settings_file", str(places.browser))
    (alpha,) = products(database, "alpha")
    refused_hour(database, alpha, ("DE", "GB"), payment=payment)
    assert (await evaluated(db, 0))["opened"] == 0
    assert query(database, "SELECT count(*) FROM outages") == [(0,)]
    ((_, _, acknowledged, data, message),) = query(database, ALERTS)
    assert not acknowledged
    assert (data["refused"], data["requests"], data["payment"]) == (200, 200, 2 * payment)
    assert data["regions"] == ["fra1", "lon1"]
    words = "payment required." if payment else "100% of its pulse requests"
    assert message.startswith(f"alpha/residential: {words}")
    assert await login_pause.login_pause(db, places.root, NOW) == ASKED
    ((reason,),) = query(database, ASK_REASON)
    assert reason == ("payment required" if payment else "login refused")


async def test_a_refused_run_counts_only_in_the_window_it_started_in(database, db):
    """Window 1 has no pulse data of its own: the run of window 0 is not counted there."""
    prepare(database, REGIONS)
    (alpha,) = products(database, "alpha")
    refused_hour(database, alpha, ("DE", "GB"))
    await evaluated(db, 0)
    await evaluated(db, 1)
    ((_, occurrences, _, data, _),) = query(database, ALERTS)
    assert occurrences == 1 and data["window_start"] == window(0).isoformat()
