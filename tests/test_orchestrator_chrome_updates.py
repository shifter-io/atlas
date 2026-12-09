"""The minis' automatic Chrome update on the manager (orchestrator/chrome_updates.py,
CHROME-AUTO-UPDATE-1): each report of a host's job becomes one alert, and the canary's state
(its version, and whether a CURRENT_CHROME run was done on it since) comes from its reports."""

from datetime import datetime, timedelta

import pytest
from orchestrator_cases import bearer, prepare, query

from atlas.orchestrator import chrome_updates
from atlas.orchestrator.nodes import issue_token

pytest_plugins = ["test_storage", "orchestrator_cases"]

OLD, NEW, NEWER = "158.0.8127.37", "159.0.8154.13", "159.0.8154.20"
MARKER = "STATE/chrome-update/STOPPED"
ALERTS = "SELECT kind,severity,dedupe_key,message,data->>'host' FROM alerts ORDER BY alert_id"


def browser_node(database, host="browser-1", product="residential"):
    return issue_token(
        database, provider="example-10", product=product, region="browser", host=host
    )


def failed(step="check", failures=1, stopped=False, **extra):
    body = {"event": "failed", "from": OLD, "to": NEW, "step": step, "reason": "launch failed"}
    body |= {"restore": f"restored {OLD}; check passed", "failures": failures}
    return body | {"stopped": stopped, "marker": MARKER} | extra


async def post(client, node, body):
    return await client.post("/v1/chrome-update", json=body, headers=bearer(node["token"]))


async def test_each_report_becomes_one_alert(database, client):
    prepare(database)
    node = browser_node(database)
    reports = [
        {"event": "updated", "from": OLD, "to": NEW},
        failed(),
        {"event": "restored", "from": NEW, "to": OLD, "check": f"restored {OLD}; check passed"},
        failed(failures=2, stopped=True),
        failed(step="update", failures=3, restore="not needed"),
    ]
    for body in reports:
        assert (await post(client, node, body)).status == 200
    rows = query(database, ALERTS)
    fail = "browser_chrome_update_failed"
    assert [row[:3] for row in rows] == [
        ("browser_chrome_updated", "info", f"browser_chrome_updated:browser-1:{NEW}"),
        (fail, "major", f"{fail}:browser-1:{NEW}:check:1"),
        ("browser_chrome_restored", "major", f"browser_chrome_restored:browser-1:{OLD}"),
        (fail, "major", f"{fail}:browser-1:{NEW}:check:2"),
        (fail, "major", f"{fail}:browser-1:{NEW}:update:3"),
    ]
    assert {row[4] for row in rows} == {"browser-1"}
    texts = [row[3] for row in rows]
    assert texts[0] == f"browser-1: Chrome {OLD} updated to {NEW}; its launch check passed"
    assert "failed at its check (launch failed); restore: restored 158" in texts[1]
    assert "updates Chrome no more" not in texts[1]
    assert f"Chrome {NEW} failed its launch check; Chrome {OLD} restored (restored" in texts[2]
    stop = "2 failed launch checks in a row: this mini updates Chrome no more until"
    assert f"{stop} a person removes {MARKER}" in texts[3]
    assert texts[4].endswith("restore: not needed; nothing changed, 3 tries in a row")


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"event": "updated", "from": OLD, "to": "159"},
        {"event": "updated", "from": "x", "to": NEW},
        {"event": "deleted", "from": OLD, "to": NEW},
        failed(step="download"),
        failed(failures=0),
        failed(failures=True),
        failed(stopped="yes"),
        failed(reason=5),
        {"event": "restored", "from": NEW, "to": OLD, "check": ["x"]},
    ],
)
async def test_a_malformed_report_is_refused(database, client, body):
    prepare(database)
    response = await post(client, browser_node(database), body)
    assert response.status == 400
    assert query(database, "SELECT count(*) FROM alerts") == [(0,)]


async def test_only_a_browser_host_reports(database, client):
    prepare(database)
    node = issue_token(database, provider="alpha", product="res", region="fra1")
    response = await post(client, node, {"event": "updated", "from": OLD, "to": NEW})
    assert response.status == 400
    assert (await client.post("/v1/chrome-update", json={})).status == 401  # no token


def done_run(database, node, target, started):
    """A browser run of `target` on the node's host, done, started at `started`."""
    (batch,) = query(
        database,
        "INSERT INTO test_batches(kind,country_code,region_id,target_id,scheduled_for,start_at,"
        "status) SELECT 'browser','DE',region_id,%s,%s,%s,'done' FROM nodes WHERE node_id=%s "
        "RETURNING batch_id",
        # A batch is one slot per target: each node's run gets its own slot here.
        (target, started + timedelta(seconds=node["node_id"]), started, node["node_id"]),
    )[0]
    query(
        database,
        "INSERT INTO batch_runs(batch_id,product_id,node_id,status,started_at) "
        "SELECT %s,p.product_id,n.node_id,'done',%s FROM nodes n JOIN products p "
        "ON p.provider=n.provider AND p.name=n.product WHERE n.node_id=%s RETURNING 1",
        (batch, started, node["node_id"]),
    )


async def canary(client, node, host="browser-1"):
    response = await client.get(
        "/v1/chrome-canary", params={"host": host}, headers=bearer(node["token"])
    )
    assert response.status == 200
    return await response.json()


async def test_the_canary_counts_once_a_current_chrome_run_is_done_after_its_report(
    database, client
):
    prepare(database)
    first, other = browser_node(database), browser_node(database, "browser-2", "datacenter")
    nothing = {"version": None, "since": None, "counted": False}
    assert await canary(client, other) == nothing  # no report: nobody follows (updated by hand)
    assert (await post(client, first, {"event": "updated", "from": OLD, "to": NEW})).ok
    state = await canary(client, other)
    assert (state["version"], state["counted"]) == (NEW, False)
    since = datetime.fromisoformat(state["since"])
    done_run(database, first, "amazon_pdp", since - timedelta(minutes=5))  # before: not counted
    done_run(database, first, "google_search", since + timedelta(minutes=5))  # not CURRENT_CHROME
    done_run(database, other, "amazon_pdp", since + timedelta(minutes=5))  # another host
    assert (await canary(client, other))["counted"] is False
    done_run(database, first, "amazon_pdp", since + timedelta(minutes=5))
    assert (await canary(client, other))["counted"] is True
    # A restore after a failed check: the canary runs the restored version, counted from then.
    body = {"event": "restored", "from": NEWER, "to": NEW, "check": "restored; check passed"}
    assert (await post(client, first, body)).ok
    state = await canary(client, other)
    assert state["version"] == NEW and datetime.fromisoformat(state["since"]) > since
    assert (await client.get("/v1/chrome-canary", headers=bearer(other["token"]))).status == 400


def test_the_current_chrome_targets_are_read_from_the_targets():
    assert chrome_updates.current_chrome_targets() == ["amazon_pdp"]
