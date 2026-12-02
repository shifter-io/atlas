"""`atlas overlap preview` (overlap/preview.py): the published, counted and served exclusive
shares of every network and range, read-only, on a published build and on hand-made rows."""

import json
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest
from calculated_cases import lenient_policy
from calculated_network_scores_cases import place, run
from psycopg.types.json import Jsonb
from test_calc_network_overlap import addresses
from test_calculated_hourly_reads import HOUR, PRODUCT_IPS, History, floor_hour

from atlas.browser.contracts import BROWSER_ENGINE, BROWSER_TARGETS
from atlas.calculated import store
from atlas.calculated.browser import engine
from atlas.calculated.calculator import calculate
from atlas.cli import main
from atlas.overlap import estimate, pairs, preview
from atlas.storage import connect

pytest_plugins = ["test_storage"]

T0 = datetime(2026, 11, 28, tzinfo=UTC)
PERIOD = {"hours": 24, "start": (T0 - timedelta(days=1)).isoformat(), "end": T0.isoformat()}


def limits(end):
    """A group: alpha limits our account over every range; beta's reference halves its U."""
    member = {"provider": "alpha", "since": (end - timedelta(days=34)).isoformat(), "until": None}
    early = {"since": (end - timedelta(days=40)).isoformat()}
    early["until"] = (end - timedelta(days=35)).isoformat()
    pair = {"ours24": 0.3, "theirs24": 0.3, "ourslong": 0.3, "theirslong": 0.3}
    reference = {"beta": {"p24": 0.5, "plong": 0.5, "age": 1.0, "pairs": {"alpha": pair}}}
    group = {"id": "limit-x", "kind": "residential", "members": [member], "early": early}
    return {"version": 1, "groups": [group | {"reference": reference}]}


async def published(database, tmp_path):
    """A published latest build of three networks: alpha ips 0-99, beta 90-189, gamma 180-249,
    so beta has 80 IPs of its own, 10 shared with alpha only and 10 with gamma only."""
    end = floor_hour(datetime.now(UTC)) + HOUR
    h = History(database, tmp_path, end)
    keys = [await run(h, name, 3 * HOUR, 120) for name in ("alpha", "beta", "gamma")]
    with connect(database) as conn:
        ips = addresses(conn, 260)
        for key, (low, high) in zip(keys, ((0, 100), (90, 190), (180, 250)), strict=True):
            place(conn, key, {end - 3 * HOUR: ips[low:high]})
        conn.execute(PRODUCT_IPS)
    found = calculate(
        database, lenient_policy(tmp_path), as_of=end, publish=True, mode="incremental"
    )
    return end, store.read(database, found["snapshot_id"])


def preview_cli(capsys, database, tmp_path, *extra):
    out = tmp_path / "preview.json"
    argv = ["overlap", "preview", "--database-file", str(database), "--json", str(out)]
    code = main([*argv, *extra])
    printed = capsys.readouterr().out
    return code, json.loads(out.read_text()), printed


@pytest.mark.asyncio
async def test_counted_equals_published_and_the_estimate_follows_serve(database, tmp_path, capsys):
    end, payload = await published(database, tmp_path)
    code, report, printed = preview_cli(capsys, database, tmp_path)
    assert (code, report["problems"], report["mode"]) == (0, [], "counted")
    assert (report["compared"], report["carried"]) == (9, 0)
    assert "Stored settings: published vs served checked; compared 9 rows, 0 carried" in printed
    assert report["vector_rows"] > 0 and "| network | kind | range |" in printed
    shares = {
        (n["provider"], label): w["overlap"]["exclusive_share"]
        for n in payload["networks"]
        for label, w in n["windows"].items()
    }
    rows = {(r["provider"], r["range"]): r for r in report["rows"]}
    assert rows.keys() == shares.keys() and len(rows) == 9
    for key, row in rows.items():
        assert row["counted"] == pytest.approx(shares[key], abs=1e-12)
        assert row["served"] == row["counted"] and row["published"] == shares[key]
    file = tmp_path / "limits.json"
    file.write_text(json.dumps(limits(end)))
    extra = ("--limits", str(file), "--mode", "estimated", "--kind", "residential")
    code, report, printed = preview_cli(capsys, database, tmp_path, *extra)
    assert (code, report["problems"], report["groups"]) == (0, [], ["limit-x"])
    assert not report["served_checked"] and "What-if: published vs served shown only" in printed
    settings = estimate.Settings("estimated", estimate.check(limits(end)))
    for row in report["rows"]:
        period = next(
            w["period"]
            for n in payload["networks"]
            if n["provider"] == row["provider"]
            for label, w in n["windows"].items()
            if label == row["range"]
        )
        block = {k: row[k] for k in ("ips", "outside_normal", "outside_normal_limited")}
        block |= {"exclusive_share": row["counted"], "shared_share": 1 - row["counted"]}
        since, until = (datetime.fromisoformat(period[k]) for k in ("start", "end"))
        served = estimate.serve(
            settings, block, row["provider"], "residential", since, until, period["hours"]
        )
        assert row["served"] == served[0]
    beta = [r for r in report["rows"] if r["provider"] == "beta"]
    assert {(r["counted"], r["served"], r["factor"]) for r in beta} == {(0.8, 0.45, 0.5)}
    assert {(r["outside_normal"], r["outside_normal_limited"]) for r in beta} == {(90, 10)}
    assert all(r["served"] == r["counted"] for r in report["rows"] if r["provider"] != "beta")
    assert "limit-x" in printed and "Pairs with a limited network" in printed
    # beta and alpha share 10 of their 100 IPs; the early days measured 30% both ways.
    found = {(r["provider"], r["peer"], r["range"]): r for r in report["pairs"]}
    assert {key[:2] for key in found} == {("alpha", "beta"), ("beta", "alpha")}
    assert len(found) == 6
    for row in found.values():
        assert row["ours_published"] == row["ours_counted"] == pytest.approx(0.1)
        assert (row["ours_served"], row["theirs_served"]) == (0.3, 0.3)
    with connect(database) as conn:
        assert estimate.read(conn).groups == ()  # nothing written


@pytest.mark.asyncio
async def test_a_state_of_another_cutoff_is_refused(database, tmp_path, capsys):
    await published(database, tmp_path)
    with connect(database) as conn:
        conn.execute("UPDATE calculated_ip_vector_state SET as_of=as_of-interval '1 hour'")
    code, report, printed = preview_cli(capsys, database, tmp_path)
    assert (code, report["rows"]) == (1, [])
    assert "run it between builds" in report["problems"][0] and "FAILED" in printed
    with connect(database, preview.READ_ONLY) as conn:
        assert conn.execute("SHOW transaction_read_only").fetchone()[0] == "on"


def test_no_published_build_is_a_user_error(database, capsys):
    assert main(["overlap", "preview", "--database-file", str(database)]) == 2
    assert "no published build" in capsys.readouterr().err


def test_a_bad_limits_file_is_refused(database, tmp_path, capsys):
    bad = tmp_path / "limits.json"
    bad.write_text("{not json")
    argv = ["overlap", "preview", "--database-file", str(database), "--limits", str(bad)]
    assert main(argv) == 2
    assert "cannot read limits.json: JSONDecodeError" in capsys.readouterr().err


def test_pool_ips_is_the_api_pool():
    peers = {"peers": [{"ips_ours": 40}]}
    assert preview.pool_ips(peers, 30, 120.5, 9) == 121  # the estimate, half up
    assert preview.pool_ips(peers, 30, 120.5, 0) == 40  # no run: the pair rows' pool
    assert preview.pool_ips({"peers": []}, 30, None, 9) == 30
    assert preview.of_pool(121, 0.5) == 61 and preview.of_pool(None, 0.5) is None
    assert preview.js_round(2.5) == 3 and preview.js_round(2.49) == 2


def test_scopes_map_to_networks_by_kind_without_browser_targets(monkeypatch):
    monkeypatch.setattr(
        preview, "effective", lambda c, p, n: {"kind": "mobile"} if n == "mob" else {}
    )
    browser = BROWSER_TARGETS[0]
    assert engine(browser) == BROWSER_ENGINE
    rows = [
        (1, "generic_http", "net-a", "residential"),
        (2, "generic_http", "net-a", "mob"),
        (3, browser, "net-b", "residential"),
        (4, "generic_http", "net-z", "residential"),  # not a published network
    ]
    networks = {("net-a", "residential"), ("net-a", "mobile"), ("net-b", "residential")}
    found = preview.scope_networks(rows, {}, networks)
    assert found == {
        2: ("net-a", "residential"),
        3: ("net-a", "residential"),
        4: ("net-a", "mobile"),
        5: ("net-a", "mobile"),
    }


def test_combinations_count_each_kind_apart():
    scope_of = {2: ("a", "r"), 3: ("a", "r"), 4: ("b", "r"), 6: ("c", "m"), 8: ("z", "r")}
    vectors = [((2, 3), 5), ((2, 4, 6), 3), ((8,), 7), ((6,), 1)]
    found = preview.combinations(vectors, scope_of, {("a", "r"), ("b", "r"), ("c", "m")})
    assert found == {
        "r": Counter({frozenset({"a"}): 5, frozenset({"a", "b"}): 3}),
        "m": Counter({frozenset({"c"}): 4}),
    }


def window(hours=24, overlap=None):
    return preview.Window("a", "r", "24h", hours, T0 - timedelta(days=1), T0, overlap or {}, 10)


def problems(row, w, **gate):
    return preview.window_problems(row, w, preview.Gate(T0, **gate))


def test_the_tolerance_follows_the_range_and_a_fresh_counted_block():
    row = {"counted": 0.5, "served": 0.5}
    assert problems(row, window(overlap={"exclusive_share": 0.5009})) == []
    assert problems(row, window(overlap={"exclusive_share": 0.502}))
    assert problems(row, window(168, {"exclusive_share": 0.509})) == []
    fresh = {"exclusive_share": 0.5, "counted": {"exclusive_share": 0.5001}, "as_of": str(T0)}
    assert problems(row, window(168, fresh)) == [
        "a r 24h: counted 0.5 but head counted 0.5001 (allowed difference 1e-09)"
    ]
    day = {"exclusive_share": 0.502, "counted": {"exclusive_share": 0.502}, "as_of": str(T0 - HOUR)}
    assert "allowed difference 0.001" in problems(row, window(24, day))[0]  # 24h: never carried
    assert problems({"counted": None}, window(overlap={"exclusive_share": None})) == []
    assert problems({"counted": None}, window(overlap={"exclusive_share": 0.2}))


def test_a_carried_row_is_not_compared_unless_strict():
    """A 7d overlap counted an hour before the head, its share drifted by 0.05 since."""
    row = {"counted": 0.5, "served": 0.5}
    drifted = {"exclusive_share": 0.55, "counted": {"exclusive_share": 0.55}}
    carried = window(168, drifted | {"as_of": str(T0 - HOUR)})
    assert preview.carried_since(carried, T0) == str(T0 - HOUR)
    assert problems(row, carried) == []
    assert problems(row, carried, strict=True) == [
        "a r 24h: counted 0.5 but head counted 0.55 (allowed difference 0.01)",
        "a r 24h: served 0.5 but published 0.55 (allowed difference 0.01)",
    ]
    fresh = window(168, drifted | {"as_of": str(T0)})
    assert preview.carried_since(fresh, T0) is None and len(problems(row, fresh)) == 2


def test_the_served_share_is_checked_with_the_stored_settings_only():
    """Estimated: the head serves 0.45 of a counted 0.8; counted: it serves the 0.8."""
    estimated = {"exclusive_share": 0.45, "counted": {"exclusive_share": 0.8}, "as_of": str(T0)}
    w = window(overlap=estimated)
    assert problems({"counted": 0.8, "served": 0.45}, w) == []
    as_counted = {"counted": 0.8, "served": 0.8}  # the head estimated, the preview did not
    assert problems(as_counted, w) == [
        "a r 24h: served 0.8 but published 0.45 (allowed difference 1e-09)"
    ]
    assert problems(as_counted, w, served=False) == []
    assert len(problems({"counted": 0.7, "served": 0.45}, w, served=False)) == 1
    counted = window(overlap=estimated | {"exclusive_share": 0.8})
    assert problems(as_counted, counted) == []
    assert problems({"counted": 0.7, "served": 0.7}, counted) == [
        "a r 24h: counted 0.7 but head counted 0.8 (allowed difference 1e-09)",
        "a r 24h: served 0.7 but published 0.8 (allowed difference 1e-09)",
    ]


def edit_head(database, change):
    """change(payload) on the published head's stored payload."""
    with connect(database) as conn:
        build, payload = conn.execute(
            "SELECT build_id,payload FROM current_calculation JOIN calculated_snapshots "
            "USING(build_id)"
        ).fetchone()
        change(payload)
        conn.execute(
            "UPDATE calculated_snapshots SET payload=%s WHERE build_id=%s", (Jsonb(payload), build)
        )


def drift(at):
    """beta's 7d overlap counted at `at`, its shares 0.05 above the count."""

    def change(payload):
        beta = next(n for n in payload["networks"] if n["provider"] == "beta")
        w = next(w for w in beta["windows"].values() if w["period"]["hours"] == 168)
        w["overlap"]["as_of"] = at.isoformat()
        w["overlap"]["exclusive_share"] += 0.05
        w["overlap"]["counted"]["exclusive_share"] += 0.05

    return change


@pytest.mark.asyncio
async def test_a_carried_drifted_row_exits_0_but_1_with_strict(database, tmp_path, capsys):
    end, _ = await published(database, tmp_path)
    edit_head(database, drift(end - HOUR))
    code, report, printed = preview_cli(capsys, database, tmp_path)
    assert (code, report["problems"], report["carried"], report["compared"]) == (0, [], 1, 8)
    carried = [r for r in report["rows"] if r["carried"]]
    assert [(r["provider"], r["carried"]) for r in carried] == [("beta", (end - HOUR).isoformat())]
    assert "compared 8 rows, 1 carried." in printed
    code, report, printed = preview_cli(capsys, database, tmp_path, "--strict")
    assert (code, len(report["problems"]), report["compared"]) == (1, 2, 9)
    assert "(compared too: --strict)" in printed
    edit_head(database, drift(end))  # counted at the head's as_of: not carried
    code, report, _ = preview_cli(capsys, database, tmp_path)
    assert (code, report["carried"]) == (1, 0)
    assert "allowed difference 1e-09" in report["problems"][0]


@pytest.mark.asyncio
async def test_stored_estimated_settings_check_the_served_share(database, tmp_path, capsys):
    """The head served counted shares; the stored settings now estimate beta's 0.8 at 0.45."""
    end, _ = await published(database, tmp_path)
    with connect(database) as conn:
        estimate.write_limits(conn, limits(end)["groups"], apply=True)
        estimate.write_mode(conn, "estimated", apply=True)
    code, report, printed = preview_cli(capsys, database, tmp_path, "--mode", "estimated")
    assert (code, report["served_checked"]) == (1, True)
    assert {p.split(":")[0] for p in report["problems"]} == {
        f"beta residential {label}" for label in {r["range"] for r in report["rows"]}
    }
    assert all("served 0.45 but published 0.8" in p for p in report["problems"])
    code, report, printed = preview_cli(capsys, database, tmp_path, "--mode", "counted")
    assert (code, report["problems"], report["served_checked"]) == (0, [], False)
    assert "What-if" in printed


def test_rank_by_exclusive_ips_per_kind_and_range():
    rows = [
        {"kind": "r", "range": "24h", "x": 5},
        {"kind": "r", "range": "24h", "x": 9},
        {"kind": "r", "range": "24h", "x": None},
        {"kind": "m", "range": "24h", "x": 1},
    ]
    preview.rank(rows, "x", "rank")
    assert [r["rank"] for r in rows] == [2, 1, None, 1]


def test_markdown_names_a_stored_settings_problem():
    report = {"as_of": str(T0), "mode": "counted", "groups": [], "vector_rows": 0}
    report |= {"rows": [], "problems": [], "problem": "overlap_limits is not set"}
    assert "Stored settings: overlap_limits is not set" in preview.markdown(report)
    assert preview.cell(["g1", "g2"]) == "g1, g2" and preview.cell(None) == "-"
    assert preview.window(("a", "r", "24h", PERIOD, None, 7, None, 0)).pool_ips == 7


def pair_window(provider, peers=None, counted=None):
    overlap = {"peers": peers or []} | ({"counted": {"peers": counted}} if counted else {})
    return preview.Window(provider, "r", "24h", 24, T0 - timedelta(days=1), T0, overlap, 100)


def peer(provider, shared, ours=100, theirs=100):
    return {"provider": provider, "shared_ips": shared, "ips_ours": ours, "ips_theirs": theirs}


def test_pair_checks_compare_counted_with_published_and_exactly_with_counted_peers():
    """alpha limits our account; alpha and beta each have 100 IPs and share 10."""
    group = limits(T0)["groups"][0] | {"kind": "r"}
    settings = estimate.Settings("estimated", estimate.check({"version": 1, "groups": [group]}))
    combos = {(24, "r"): Counter({frozenset({"alpha", "beta"}): 10, frozenset({"alpha"}): 90})}
    combos[24, "r"][frozenset({"beta"})] = 90
    windows = [
        pair_window("alpha", [peer("beta", 10.05)]),
        pair_window("beta", [peer("alpha", 20)]),
    ]
    rows, problems = pairs.compare(windows, combos, settings, preview.range_tolerance)
    assert [(r["provider"], r["peer"]) for r in rows] == [("alpha", "beta"), ("beta", "alpha")]
    assert problems == [
        "beta toward alpha r 24h: ours counted 0.1 but published 0.2",
        "beta toward alpha r 24h: theirs counted 0.1 but published 0.2",
    ]
    windows[0] = pair_window("alpha", counted=[peer("beta", 10.05)])
    _, problems = pairs.compare(windows, combos, settings, preview.range_tolerance)
    assert len(problems) == 4 and "ours counted 0.1 but published 0.1005" in problems[0]
    none = estimate.Settings("estimated", ())
    assert pairs.compare(windows, combos, none, preview.range_tolerance) == ([], [])


def test_pair_checks_name_shares_out_of_range_below_counted_pools_and_asymmetry():
    row = {"provider": "a", "peer": "b", "kind": "r", "range": "24h", "ips_ours": 90}
    row |= {"ips_theirs": 100, "ours_published": 0.5, "ours_counted": 0.5, "ours_served": 1.2}
    row |= {"theirs_published": 0.5, "theirs_counted": 0.5, "theirs_served": 0.4}
    found = pairs._problems(row, 0.001, 100)
    assert found == [
        "a toward b r 24h: ours served 1.2 is not in [0, 1]",
        "a toward b r 24h: theirs served 0.4 is below counted 0.5",
        "a toward b r 24h: ips_ours 90 is not the counted pool 100",
    ]
    other = row | {"provider": "b", "peer": "a", "ours_served": 0.4, "theirs_served": 1.0}
    assert pairs.symmetry([row, other]) == [
        "a toward b r 24h: served ours 1.2 but b's served theirs 1.0",
    ]
    assert pairs.symmetry([row, other | {"theirs_served": 1.2005}]) == []
    assert pairs.symmetry([row]) == []


def test_a_served_share_may_sit_half_an_ip_below_counted():
    """beta (100 IPs) and alpha, which limits our account (31), share 10. The early days give
    beta's ours 0.27 (27 IPs) and theirs 0.2, so the counted theirs 10/31 wins and alpha's
    implied pool, 27 / (10/31) = 83.7, is rounded to 84: served 27/84 sits below 10/31."""
    group = limits(T0)["groups"][0] | {"kind": "r"}
    pair = {"ours24": 0.27, "theirs24": 0.2, "ourslong": 0.27, "theirslong": 0.2}
    group["reference"] = {"beta": group["reference"]["beta"] | {"pairs": {"alpha": pair}}}
    settings = estimate.Settings("estimated", estimate.check({"version": 1, "groups": [group]}))
    combos = Counter({frozenset({"alpha", "beta"}): 10, frozenset({"beta"}): 90})
    combos[frozenset({"alpha"})] = 21
    windows = [
        pair_window("alpha", [peer("beta", 10, 31, 100)]),
        pair_window("beta", [peer("alpha", 10, 100, 31)]),
    ]
    rows, problems = pairs.compare(windows, {(24, "r"): combos}, settings, preview.range_tolerance)
    beta = next(r for r in rows if r["provider"] == "beta")
    assert (beta["theirs_served"], beta["ips_theirs"]) == (27 / 84, 84)
    assert beta["theirs_served"] < beta["theirs_counted"] and problems == []


def test_a_served_share_more_than_half_an_ip_below_counted_fails():
    row = {"provider": "a", "peer": "b", "kind": "r", "range": "24h", "ips_ours": 100}
    row |= {"ips_theirs": 40, "ours_published": 0.1, "ours_counted": 0.1}
    row |= {"theirs_published": 0.25, "theirs_counted": 0.25}
    near = row | {"ours_served": 0.1 - 0.4 / 100, "theirs_served": 0.25 - 0.4 / 40}
    assert pairs._problems(near, 0.001, None) == []
    far = row | {"ours_served": 0.1 - 0.6 / 100, "theirs_served": 0.25 - 0.6 / 40}
    found = pairs._problems(far, 0.001, None)
    where = "a toward b r 24h:"
    assert [p.split(" served")[0] for p in found] == [f"{where} ours", f"{where} theirs"]
    assert all("is below counted" in p for p in found)
    assert pairs._problems(far, None, None) == found  # a carried row still checks what it serves
