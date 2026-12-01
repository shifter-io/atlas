"""OVERLAP-EST-3: each build keeps a network window's counted overlap in an internal "counted"
block and serves the estimate of overlap/estimate.py in the existing exclusive and shared share.

Alpha is the network that limits our account. Beta has 200 IPs: 50 alpha saw too, 50 gamma saw
too and 100 nobody else saw; gamma (60 IPs, 50 of them beta's) has no reference row. Builds of
one UTC day, each published:

1. no settings: today's overlaps (the set rule), the counted block beside them;
2. mode counted with alpha's group: alpha is limited now, so the 7d and 30d windows are counted
   again; the served shares are still today's;
3. mode estimated: the 7d and 30d overlaps are carried and served again with the new mode; beta
   gets min(U - V, U * factor) / ips = min(150 - 50, 150 * 0.5) / 200 = 0.375 in every range,
   alpha (a member of the group) and gamma (no reference row) keep their counted shares;
4. limits that fail a check: one warning, and the counted shares served.
"""

from datetime import UTC, datetime

import pytest
from calculated_cases import lenient_policy
from calculated_network_scores_cases import assert_set_rule, place, run
from psycopg.types.json import Jsonb
from test_calculated_hourly_reads import BUCKET, DAY, HOUR, PRODUCT_IPS, History, floor_hour

from atlas.calculated import network, store
from atlas.calculated.calculator import calculate
from atlas.overlap import estimate
from atlas.storage import connect

pytest_plugins = ["test_storage"]

LABELS = ("24h", "7d", "30d")
DAILY = ("7d", "30d")
SERVED = ("exclusive_share", "shared_share", "compared_products", "peers")
WARNING = "calculate: overlap settings:"


def addresses(conn, count):
    """count new documentation IPv6 addresses' ip ids."""
    return [
        conn.execute(
            "INSERT INTO ip_addresses(ip) VALUES (%s) RETURNING ip_id", (f"2001:db8:e::{n:x}",)
        ).fetchone()[0]
        for n in range(1, count + 1)
    ]


def build(database, policy, as_of):
    """A published build at as_of whose payload validates: its networks by provider, its as_of."""
    found = calculate(database, policy, as_of=as_of, publish=True)
    payload = store.read(database, found["snapshot_id"])
    network.validate(payload)
    return {n["provider"]: n for n in payload["networks"]}, payload["as_of"]


def group(kind, end):
    """Alpha limits our account from 20 days before end on; the reference has beta only."""
    since = (end - 20 * DAY).isoformat()
    return {
        "id": "limit-a",
        "kind": kind,
        "members": [{"provider": "alpha", "since": since, "until": None}],
        "early": {"since": (end - 30 * DAY).isoformat(), "until": since},
        "reference": {"beta": {"p24": 0.5, "plong": 0.5, "age": 1.0}},
    }


def served(nets, provider, label):
    overlap = nets[provider]["windows"][label]["overlap"]
    return {key: overlap[key] for key in SERVED}


def as_of(nets, label):
    return {n["windows"][label]["overlap"]["as_of"] for n in nets.values()}


@pytest.mark.asyncio
async def test_the_served_shares_follow_the_settings(database, tmp_path, capfd):
    end = floor_hour(datetime.now(UTC)) + HOUR
    h = History(database, tmp_path, end)
    runs = {p: await run(h, p, 3 * HOUR, 300) for p in ("alpha", "beta", "gamma")}
    with connect(database) as conn:
        ips = addresses(conn, 260)
        place(conn, runs["alpha"], {end - 3 * HOUR: ips[:100]})
        place(conn, runs["beta"], {end - 3 * HOUR: ips[50:250]})
        place(conn, runs["gamma"], {end - 3 * HOUR: ips[200:260]})
        conn.execute(PRODUCT_IPS)
    policy = lenient_policy(tmp_path)

    first, at = build(database, policy, end)
    assert_set_rule(database, first, LABELS, at)  # counted block included, estimate null
    assert WARNING not in capfd.readouterr().err
    kind = first["alpha"]["kind"]
    assert {n["kind"] for n in first.values()} == {kind}

    with connect(database) as conn:
        estimate.write_mode(conn, "counted", apply=True)
        estimate.write_limits(conn, [group(kind, end)], apply=True)
    second, at = build(database, policy, end + BUCKET)
    for label in LABELS:
        assert as_of(second, label) == {at}, label  # alpha is limited now: counted again
        for provider, n in second.items():
            overlap = n["windows"][label]["overlap"]
            assert served(second, provider, label) == served(first, provider, label)
            assert overlap["estimate"] is None and overlap["counted"]["limited"] == ["alpha"]
        assert second["beta"]["windows"][label]["overlap"]["counted"] == {
            "exclusive_share": 0.5,
            "shared_share": 0.5,
            "ips": 200,
            "outside_normal": 150,
            "outside_normal_limited": 50,
            "limited": ["alpha"],
        }
    assert WARNING not in capfd.readouterr().err

    with connect(database) as conn:
        estimate.write_mode(conn, "estimated", apply=True)
    third, later = build(database, policy, end + 2 * BUCKET)
    assert as_of(third, "24h") == {later}
    assert all(as_of(third, label) == {at} for label in DAILY)  # carried, served again
    for label in LABELS:
        beta = third["beta"]["windows"][label]["overlap"]
        assert beta["exclusive_share"] == pytest.approx(0.375)
        assert beta["shared_share"] == pytest.approx(0.625)
        assert beta["estimate"] == {"factor": 0.5, "groups": ["limit-a"]}
        assert beta["counted"] == second["beta"]["windows"][label]["overlap"]["counted"]
        assert beta["peers"] == first["beta"]["windows"][label]["overlap"]["peers"]
        for provider in ("alpha", "gamma"):  # a member of the group; no reference row
            assert served(third, provider, label) == served(first, provider, label)
            assert third[provider]["windows"][label]["overlap"]["estimate"] is None

    with connect(database) as conn:
        conn.execute(
            "UPDATE settings SET value=%s WHERE key=%s", (Jsonb({"version": 2}), estimate.LIMITS)
        )
    fourth, last = build(database, policy, end + 3 * BUCKET)
    assert capfd.readouterr().err.count(WARNING) == 1  # one warning in the build
    for label in LABELS:
        assert as_of(fourth, label) == {last}  # no limited network now: counted again
        for provider, n in fourth.items():
            assert served(fourth, provider, label) == served(first, provider, label)
            assert n["windows"][label]["overlap"]["estimate"] is None
