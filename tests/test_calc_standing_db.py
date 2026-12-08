"""STANDING-FREEZE-1 through published builds, PostgreSQL 17: a network with no new run for
freeze_after_hours keeps the standing of the newest published build in which it was still
measured, is no peer of the measured networks, and lifts only once measured and covered again."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from calculated_cases import lenient_policy
from calculated_network_scores_cases import run
from test_calculated_hourly_reads import HOUR, History, floor_hour
from test_ingest_role import psql

from atlas.calculated import standing, store
from atlas.calculated.calculator import calculate
from atlas.providers.credentials import read_credentials
from atlas.storage import connect

pytest_plugins = ["test_storage"]

PROVIDERS = ("alpha", "beta", "gamma", "delta")
NOT_MEASURED = Path(__file__).parents[1] / "scripts/db/not-measured-hours.sql"
RECORDED = "SELECT product_id,hour,reason FROM not_measured_hours ORDER BY 1,2"
# What a frozen window keeps unchanged from the build its values are from.
KEPT = ("metrics", "series", "period", "uptime", "readiness")


def policy(tmp_path, hours=3, lift=0.9):
    """The lenient test policy with the freeze on (lenient_policy() turns it off)."""
    text = lenient_policy(tmp_path).read_text()
    text = text.replace("freeze_after_hours = 0", f"freeze_after_hours = {hours}", 1)
    text = text.replace("lift_coverage = 0.9", f"lift_coverage = {lift}", 1)
    path = tmp_path / f"standing-{hours}-{lift}.toml"
    path.write_text(text)
    return path


def networks(database, build):
    head = store.read_head(database, build["snapshot_id"])
    return {n["provider"]: n for n in head["networks"]}


def assert_frozen_from(net, source, values_from, since):
    for label, w in net["windows"].items():
        old = source["windows"][label]
        assert w["standing"]["status"] == standing.FROZEN, label
        assert w["standing"]["values_from"] == values_from.isoformat()
        assert w["standing"]["frozen_since"] == since.isoformat()
        assert {k: w[k] for k in KEPT} == {k: old[k] for k in KEPT}, label
        new, before = w["scores"]["balanced"], old["scores"]["balanced"]
        assert {k: new[k] for k in ("score", "grade", "components", "state")} == {
            k: before[k] for k in ("score", "grade", "components", "state")
        }
        if "success_overall" in old:
            assert w["success_overall"]["score"] == old["success_overall"]["score"]


@pytest.mark.asyncio
async def test_a_stopped_network_keeps_its_standing_until_measured_again(database, tmp_path):
    """delta stops after the first build: five hours later it is frozen at that build's values,
    no peer of the others (they rank 3 for a target, its frozen overall among 4), and carried
    unchanged by the next build. Measured again it stays frozen while its windows are not
    covered (lift_coverage 0.9), and lifts once covered (lift_coverage 0 here)."""
    end = floor_hour(datetime.now(UTC)) + HOUR
    h = History(database, tmp_path, end)
    for provider in PROVIDERS:
        await run(h, provider, HOUR, 150)
    on = policy(tmp_path)
    first = networks(database, calculate(database, on, as_of=end, publish=True))
    assert {w["standing"]["status"] for n in first.values() for w in n["windows"].values()} == {
        standing.MEASURED
    }
    for provider in PROVIDERS[:3]:
        await run(h, provider, -4 * HOUR, 150)
    later = end + 5 * HOUR
    second = networks(database, calculate(database, on, as_of=later, publish=True))
    assert_frozen_from(second["delta"], first["delta"], end, later)
    # The API shifts it by the first build's group bests: it serves what that build published.
    for label, w in second["delta"]["windows"].items():
        assert w["standing"]["bests"] == standing.bests(list(first.values()), label), label
    for provider in PROVIDERS[:3]:
        w = second[provider]["windows"]["24h"]
        assert w["standing"]["status"] == standing.MEASURED
        assert w["targets"]["generic_http"]["scores"]["success"]["ranked_of"] == 3
        assert all("success_score" in p for p in w["series"])
    frozen = second["delta"]["windows"]["24h"]
    if frozen["success_overall"]["rank"] is not None:
        assert frozen["success_overall"]["ranked_of"] == 4
    third = networks(database, calculate(database, on, as_of=later + HOUR, publish=True))
    assert_frozen_from(third["delta"], first["delta"], end, later)
    await run(h, "delta", -6 * HOUR, 150)
    again = networks(database, calculate(database, on, as_of=later + 2 * HOUR, publish=True))
    assert_frozen_from(again["delta"], first["delta"], end, later)
    assert again["delta"]["windows"]["24h"]["standing"]["last_measured"] > end.isoformat()
    lifted = calculate(database, policy(tmp_path, lift=0), as_of=later + 2 * HOUR, publish=True)
    windows = networks(database, lifted)["delta"]["windows"].values()
    assert {w["standing"]["status"] for w in windows} == {standing.MEASURED}


@pytest.mark.asyncio
async def test_a_stop_longer_than_a_day_stays_frozen_on_its_first_hour_back(database, tmp_path):
    """delta stops for more than a day; measured again for an hour, its 24h window holds that
    hour alone, yet the stopped hours count as uncovered: it stays frozen at the first build's
    values instead of ranking on one hour."""
    end = floor_hour(datetime.now(UTC)) + HOUR
    h = History(database, tmp_path, end)
    for provider in PROVIDERS:
        await run(h, provider, HOUR, 150)
    on = policy(tmp_path)
    first = networks(database, calculate(database, on, as_of=end, publish=True))
    for provider in PROVIDERS[:3]:
        await run(h, provider, -26 * HOUR, 150)
    calculate(database, on, as_of=end + 27 * HOUR, publish=True)  # delta frozen
    await run(h, "delta", -28 * HOUR, 150)
    back = networks(database, calculate(database, on, as_of=end + 29 * HOUR, publish=True))
    for label, w in back["delta"]["windows"].items():
        old = first["delta"]["windows"][label]
        assert w["standing"]["status"] == standing.FROZEN, label
        assert {k: w[k] for k in KEPT} == {k: old[k] for k in KEPT}, label
        assert w["standing"]["last_measured"] > (end + 27 * HOUR).isoformat()


@pytest.mark.asyncio
async def test_the_first_frozen_build_looks_back_for_the_last_measured_values(database, tmp_path):
    """Builds made before the rule (freeze off) published delta's stale windows; the first build
    with the rule freezes it at the newest published build in which it was still measured, not at
    the stale one before (retention keeps the newest build of each UTC day: the first build is the
    last of its day). epsilon, measured in no published build, is stopped: no score."""
    end = floor_hour(datetime.now(UTC)).replace(hour=23)
    h = History(database, tmp_path, end)
    for provider in PROVIDERS:
        await run(h, provider, HOUR, 150)
    await run(h, "epsilon", 50 * HOUR, 150)
    off = policy(tmp_path, hours=0)
    first = networks(database, calculate(database, off, as_of=end, publish=True))
    for provider in PROVIDERS[:3]:
        await run(h, provider, -3 * HOUR, 150)
    calculate(database, off, as_of=end + 4 * HOUR, publish=True)
    later = end + 5 * HOUR
    found = networks(database, calculate(database, policy(tmp_path), as_of=later, publish=True))
    assert_frozen_from(found["delta"], first["delta"], end, later)
    for w in found["epsilon"]["windows"].values():
        assert w["standing"]["status"] == standing.STOPPED
        assert w["scores"] == {} and "success_overall" not in w


def not_measured(database, provider, since, until, *, apply=True):
    """Record provider's hours from since up to until as not measured with the operator's file
    (scripts/db/not-measured-hours.sql), as a correction does; its dry run unless apply."""
    with connect(database) as conn:
        found = conn.execute("SELECT product_id FROM products WHERE provider=%s", (provider,))
        product = found.fetchone()[0]
    names = {"product": product, "from": since.isoformat(), "until": until.isoformat()}
    names["reason"] = "our IP-check host was refused"
    head = "".join(f"\\set {k} '{v}'\n" for k, v in names.items())
    credentials = read_credentials(database, "postgres")
    return product, psql(credentials, head + NOT_MEASURED.read_text(), apply=apply)


@pytest.mark.asyncio
async def test_a_stop_removed_as_not_measured_lifts_at_the_next_build(database, tmp_path):
    """FREEZE-FAULT-1: delta's stop of more than a day is frozen, as in the case above; once the
    operator records the stopped hours as not measured (their data were removed as our fault),
    they count as covered, and the first build with delta measured again lifts every window at
    once with that build's own values. The file's dry run records nothing; applied twice, the
    hours are recorded once."""
    end = floor_hour(datetime.now(UTC)) + HOUR
    h = History(database, tmp_path, end)
    for provider in PROVIDERS:
        await run(h, provider, HOUR, 150)
    on = policy(tmp_path)
    first = networks(database, calculate(database, on, as_of=end, publish=True))
    for provider in PROVIDERS[:3]:
        await run(h, provider, -26 * HOUR, 150)
    frozen = networks(database, calculate(database, on, as_of=end + 27 * HOUR, publish=True))
    assert frozen["delta"]["windows"]["24h"]["standing"]["status"] == standing.FROZEN
    await run(h, "delta", -28 * HOUR, 150)
    _, out = not_measured(database, "delta", end, end + 27 * HOUR + HOUR / 2, apply=False)
    assert "dry run: rolled back" in out
    with connect(database) as conn:
        assert conn.execute(RECORDED).fetchall() == []
    product, out = not_measured(database, "delta", end, end + 27 * HOUR + HOUR / 2)
    assert "dry run" not in out
    not_measured(database, "delta", end, end + 27 * HOUR + HOUR / 2)
    with connect(database) as conn:
        recorded = conn.execute(RECORDED).fetchall()
    assert [(p, at) for p, at, _ in recorded] == [(product, end + k * HOUR) for k in range(28)]
    back = networks(database, calculate(database, on, as_of=end + 29 * HOUR, publish=True))
    for label, w in back["delta"]["windows"].items():
        assert w["standing"]["status"] == standing.MEASURED, label
        assert w["metrics"]["last_observed"] > (end + 27 * HOUR).isoformat(), label
        assert w["metrics"] != first["delta"]["windows"][label]["metrics"], label


# HELD-POOL-1: what a frozen window keeps beside its scores.
POOL = ("pool", "estimated", "breakdown_entries", "overlap")
ROWS = (
    "SELECT dimension,position,place_id,asn_label_id,ips,observations,completed,successes "
    "FROM calculated_list_rows WHERE list_id=%s ORDER BY dimension,position"
)


def list_rows(database, window):
    with connect(database) as conn:
        return conn.execute(ROWS, (window["lists"]["id"],)).fetchall()


def group_ips(database, build, provider, label):
    """The current unique IPs of provider's product groups in a build's window label."""
    payload = store.read(database, build["snapshot_id"])
    groups = [g for g in payload["products"] if g["provider"] == provider]
    return sum(g["windows"][label]["pool"]["unique_ips"] or 0 for g in groups)


@pytest.mark.asyncio
async def test_a_frozen_window_keeps_its_pool_places_lists_and_estimates(database, tmp_path):
    """delta stops after the first build. More than a day later its 24h window holds none of its
    IPs, yet for three builds in a row its frozen windows keep the first build's pool, place
    counts and list rows, estimates and overlap (standing pool_from), while the measured windows
    are counted as before. The daily 30d overlap is counted once that UTC day, held network or
    not. Measured again, its windows lift and take the current build's values."""
    end = floor_hour(datetime.now(UTC)) + HOUR
    h = History(database, tmp_path, end)
    for provider in PROVIDERS:
        await run(h, provider, HOUR, 150)
    on = policy(tmp_path)
    first = networks(database, calculate(database, on, as_of=end, publish=True))
    kept = {label: list_rows(database, w) for label, w in first["delta"]["windows"].items()}
    assert first["delta"]["windows"]["24h"]["pool"]["unique_ips"] > 0
    base = 26  # three builds of one UTC day, the first more than a day after delta's last run
    while (end + base * HOUR).date() != (end + (base + 2) * HOUR).date():
        base += 1
    found = []
    for n in range(3):
        for provider in PROVIDERS[:3] if n != 1 else ():  # each build: a request under 3 h old
            await run(h, provider, -(base + n - 1) * HOUR, 150)
        build = calculate(database, on, as_of=end + (base + n) * HOUR, publish=True)
        assert group_ips(database, build, "delta", "24h") == 0  # what the window now counts
        found.append(networks(database, build))
        for label, w in found[-1]["delta"]["windows"].items():
            old = first["delta"]["windows"][label]
            assert w["standing"]["status"] == standing.FROZEN, label
            assert w["standing"]["pool_from"] == end.isoformat(), label
            assert {k: w.get(k) for k in POOL} == {k: old.get(k) for k in POOL}, label
            assert w["lists"]["entries"] == old["lists"]["entries"], label
            assert list_rows(database, w) == kept[label], label
        alpha = found[-1]["alpha"]["windows"]["24h"]
        assert alpha["standing"]["status"] == standing.MEASURED
        assert "pool_from" not in alpha["standing"] and alpha["pool"]["unique_ips"] > 0
    counted = [f["alpha"]["windows"]["30d"]["overlap"]["as_of"] for f in found]
    assert counted[1] == counted[2] == counted[0]  # carried: no count at every build
    await run(h, "delta", -(base + 2) * HOUR, 150)
    lift = end + (base + 3) * HOUR
    lifted = calculate(database, policy(tmp_path, lift=0), as_of=lift, publish=True)
    back = networks(database, lifted)
    for label, w in back["delta"]["windows"].items():
        assert w["standing"]["status"] == standing.MEASURED, label
        assert w["period"]["end"] == lift.isoformat() and "pool_from" not in w["standing"], label
    day = back["delta"]["windows"]["24h"]
    assert day["overlap"]["as_of"] == lift.isoformat()
    assert day["pool"]["unique_ips"] == group_ips(database, lifted, "delta", "24h") > 0
