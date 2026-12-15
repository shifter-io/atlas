"""scripts/server-alerts/router.py (ALERT-POLICY-1, #1297): the policy of every Slack sender.
Grace and dedupe timing, recovery in the page's thread, the 407 page at once, the rate limit, the
daily digest, dry run versus live posting, and a post that fails."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("router", ROOT / "scripts/server-alerts/router.py")
router = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(router)

T0 = 1_800_000_000  # 2027-01-15 08:00 UTC
MIN = 60
TITLE = "Atlas production on canada-test"
LOGIN = "manager:network_pause_ask:7:20270115T075900"  # PAUSE-ASK-1: pages at once
STUCK = "manager:job_stuck:calculate:4242"  # at once, again after 6 hours


class FakeSlack:
    """Records posts; each page's thread id is its own number."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, str, str | None]] = []
        self.down = False

    def post(self, kind: str, text: str, thread: str | None = None) -> str | None:
        if self.down:
            raise OSError("Slack is down")
        self.posts.append((kind, text, thread))
        return thread or f"ts-{len(self.posts)}"


class World:
    def __init__(self, tmp: Path) -> None:
        self.state, self.slack, self.now = tmp, FakeSlack(), T0

    def run(self, *lines: str, silenced: bool = False, quiet: bool = False) -> list[tuple]:
        before = len(self.slack.posts)
        r = router.Router(self.state, TITLE, self.slack, self.now)
        self.code = r.run(list(lines), silenced, quiet)
        return self.slack.posts[before:]

    def later(self, minutes: float) -> None:
        self.now += minutes * MIN


def opened(obj: str, kind: str = "check-failed", text: str = "broken", since: str = "", level=2):
    return f"open\t{obj}\t{kind}\t{text}\t{since}\t{level}"


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_a_problem_that_heals_within_its_grace_never_pages(world: World) -> None:
    assert world.run(opened("disk", text="the disk is 90% full")) == []
    world.later(14)
    assert world.run() == []
    world.later(0.5)
    assert world.run("ok\tdisk") == []
    events = json.loads((world.state / "router.json").read_text())["events"]
    assert [(e["group"], e["status"]) for e in events] == [("disk (check failed)", "healed")]


def test_a_problem_still_open_after_its_grace_pages_once_and_recovers_in_its_thread(world):
    world.run(opened("disk", text="the disk is 90% full"))
    world.later(15)
    [(kind, text, thread)] = world.run()
    assert kind == "page" and thread is None
    assert text.startswith(f"<!everyone> {TITLE}: disk: check failed: the disk is 90% full\n")
    assert "Since 08:00 UTC (15 min). It did not heal by itself within 15 min." in text
    assert "What to do: " in text
    world.later(60)
    assert world.run(opened("disk")) == []  # no repeat while open
    world.later(10)
    [(kind, text, thread)] = world.run("ok\tdisk")
    assert (kind, thread) == ("followup", "ts-1")
    assert text == f"{TITLE}: disk: recovered at 09:25 UTC, after 1 h 25 min."
    world.later(10)
    assert world.run("ok\tdisk") == []  # one follow-up only


def test_a_dead_unit_pages_and_its_restart_is_the_follow_up(world: World) -> None:
    unit = "atlas-orchestrator.service"
    world.run(opened(unit, kind="could-not-restart", text="the unit is failed (result: exit)"))
    world.later(16)
    [(_, text, _)] = world.run(opened(unit, kind="could-not-restart"))
    assert "could not restart" in text and f"journalctl --user -u {unit}," in text
    world.later(4)
    [(kind, text, thread)] = world.run(f"ok\t{unit}")
    assert (kind, thread) == ("followup", "ts-1")
    assert text == f"{TITLE}: {unit}: restarted ok at 08:20 UTC, after 20 min."


def test_a_restart_that_worked_is_digest_only(world: World) -> None:
    assert world.run("once\tatlas-caddy.service\trestarted\trestarted 1 time(s)") == []
    world.now = T0 + 20 * 3600  # the next 04:00 UTC
    [(kind, text, _)] = world.run()
    assert kind == "digest" and "atlas-caddy.service (restarted): 1 time(s)" in text


def test_login_refused_pages_at_once_even_past_the_hourly_limit(world: World) -> None:
    flood = [opened(f"mini browser-{n}", text="x", since=str(T0 - 3600)) for n in range(6)]
    assert len(world.run(*flood)) == 6  # the hour's 6 pages are used
    login = opened(LOGIN, kind="network_pause_ask", text="proxyempire refused our login (407)")
    [(kind, text, _)] = world.run(login)
    assert kind == "page"
    assert text.startswith(f"<!everyone> {TITLE}: manager alert: proxyempire refused our login")
    assert "It did not heal" not in text and "pause-network" in text and "keep-network" in text


def test_the_same_open_problem_repeats_after_6_hours_or_when_it_gets_worse(world: World) -> None:
    world.run(opened(STUCK, kind="job_stuck"))
    world.later(60)
    assert world.run(opened(STUCK, kind="job_stuck")) == []
    [(_, _, thread)] = world.run(opened(STUCK, kind="job_stuck", level=3))
    assert thread == "ts-1"  # worse: paged again, in the same thread
    world.later(5 * 60 + 59)
    assert world.run(opened(STUCK, kind="job_stuck", level=3)) == []
    world.later(1)
    [(_, _, thread)] = world.run(opened(STUCK, kind="job_stuck", level=3))
    assert thread == "ts-1"


def test_a_pause_ask_repeats_every_hour_until_acknowledged(world: World) -> None:
    """PAUSE-ASK-1: no network is paused automatically; the ask pages until a person decides."""
    ask = opened(LOGIN, kind="network_pause_ask", text="alpha: 94 of 100 requests refused")
    assert [kind for kind, _, _ in world.run(ask)] == ["page"]
    world.later(59)
    assert world.run(ask) == []
    world.later(1)
    [(kind, text, thread)] = world.run(ask)
    assert (kind, thread) == ("page", "ts-1") and "atlas daily keep-network" in text
    world.later(10)
    [(kind, _, _)] = world.run(f"ok\t{LOGIN}")  # acknowledged: the page's follow-up, no more
    assert kind == "followup"
    world.later(60)
    assert world.run() == []


def test_more_pages_than_the_hourly_limit_fold_into_one_summary(world: World) -> None:
    lines = [opened(f"check {n}", text=f"problem {n}", since=str(T0 - 3600)) for n in range(10)]
    posts = world.run(*lines)
    assert [kind for kind, _, _ in posts] == ["page"] * 5 + ["summary"]
    assert posts[-1][1].startswith(f"<!everyone> {TITLE}: 5 more alerts this hour: check 5 ")
    [(kind, text, thread)] = world.run("ok\tcheck 7")
    assert (kind, thread) == ("followup", "ts-6")  # in the summary's thread
    world.run(opened("check 11", since=str(T0 - 3600)))
    assert world.run() == []  # the hour is full: it waits
    world.later(61)
    [(kind, text, _)] = world.run()
    assert kind == "page" and "check 11" in text


def test_expected_conditions_never_page_and_reach_the_digest(world: World) -> None:
    gap = opened("manager:pulse_runs_open:20270115T07:proxy-cheap/lon1", kind="pulse_runs_open")
    cover = opened("manager:coverage_missing:soax:20270115", kind="coverage_missing")
    assert world.run(gap, cover, "sweep\tmanager:") == []
    world.later(8 * 60)
    assert world.run(cover, "sweep\tmanager:") == []  # the gap was acknowledged: healed
    world.now = T0 + 20 * 3600 + 30
    [(kind, text, thread)] = world.run(cover, "sweep\tmanager:")
    assert kind == "digest" and thread is None and "<!everyone>" not in text
    assert text.splitlines()[1:] == [
        "- pulse_runs_open: 1 time(s), the longest 8 h",
        "- coverage_missing: 1 time(s), the longest 20 h",
    ]
    world.later(2)
    assert world.run(cover, "sweep\tmanager:") == []  # once a day


def test_a_pulse_leftover_never_pages_and_reaches_the_digest(world: World) -> None:
    # POLICY-LEFTOVER-1: the guarded sweep removes the leftovers in the same pass; a record only.
    leftover = opened("manager:pulse_leftover:20270115T07", kind="pulse_leftover")
    assert world.run(leftover, "sweep\tmanager:") == []
    world.later(8 * 60)
    assert world.run(leftover, "sweep\tmanager:") == []  # past the 15 min of manager:*
    world.now = T0 + 20 * 3600 + 30
    [(kind, text, thread)] = world.run(leftover, "sweep\tmanager:")
    assert kind == "digest" and thread is None and "<!everyone>" not in text
    assert "- pulse_leftover: 1 time(s), the longest 20 h" in text.splitlines()


@pytest.mark.parametrize("kind", ["pulse_teardown_refused", "pulse_assign_recovered"])
def test_a_first_pulse_refusal_or_a_recovery_never_pages_and_reaches_the_digest(
    world: World, kind: str
) -> None:
    # PULSE-TEARDOWN-3: the next leftover sweep tries again; only its second refusal pages.
    record = opened(f"manager:{kind}:20270115T07", kind=kind)
    assert world.run(record, "sweep\tmanager:") == []
    world.later(8 * 60)
    assert world.run(record, "sweep\tmanager:") == []  # past the 15 min of manager:*
    world.now = T0 + 20 * 3600 + 30
    [(digest, text, _)] = world.run(record, "sweep\tmanager:")
    assert digest == "digest" and f"- {kind}: 1 time(s), the longest 20 h" in text.splitlines()


def test_a_second_pulse_refusal_at_the_sweep_pages(world: World) -> None:
    key = "manager:pulse_teardown_failed:20270115T08:sweep"
    again = opened(key, kind="pulse_teardown_failed", text="refused again (in none of ours)")
    assert world.run(again, "sweep\tmanager:") == []
    world.later(15)
    [(kind, text, _)] = world.run(again, "sweep\tmanager:")
    assert kind == "page" and text.startswith(f"<!everyone> {TITLE}: manager alert: refused")


OLD = "Open for more than 24 hours: "
DAYS_AGO_10 = T0 - 10 * 86400  # 05 Jan 08:00 UTC


def test_the_digest_names_what_is_open_for_more_than_a_day(world: World) -> None:
    world.run(opened("manager:coverage_missing:soax", kind="coverage_missing"))
    world.now = T0 + 44 * 3600  # the second 04:00 UTC
    [(_, text, _)] = world.run()
    assert f"{OLD}coverage_missing: 1 item(s), the oldest since 15 Jan 08:00 UTC" in text


def digest_of(world: World, items: list[tuple[str, str, float]]) -> list[str]:
    """The digest at the next 04:00 UTC of a state with these (object, kind, since) open rows."""
    r = router.Router(world.state, TITLE, world.slack, T0 + 20 * 3600)
    for obj, kind, since in items:
        name = obj if obj.startswith("manager:") else f"{kind}:{obj}"
        r.open[obj] = {"object": obj, "kind": kind, "since": since, "name": name, "paged": None}
    return r.digest_text().splitlines()


def test_120_old_rows_of_one_kind_are_one_line_with_their_count_and_oldest_date(world) -> None:
    rows = [f"manager:pulse_runs_open:20261119T{i:03}:net" for i in range(120)]
    since = [str(DAYS_AGO_10 + i * 60) for i in range(120)]
    world.run(*[opened(o, "pulse_runs_open", since=t) for o, t in zip(rows, since, strict=True)])
    world.now = T0 + 20 * 3600
    [(kind, text, _)] = world.run(*[opened(o, "pulse_runs_open") for o in rows])
    lines = text.splitlines()
    assert kind == "digest" and len(lines) == 3
    assert lines[1].startswith("- pulse_runs_open: 120 time(s)")
    assert lines[2] == f"{OLD}pulse_runs_open: 120 item(s), the oldest since 05 Jan 08:00 UTC"


def test_old_rows_are_one_line_per_group_the_biggest_group_first(world: World) -> None:
    items = [("h1", "check-failed", DAYS_AGO_10 + 3600), ("disk", "check-failed", DAYS_AGO_10)]
    items += [(f"manager:job_failed:a{i}", "job_failed", DAYS_AGO_10 + 60) for i in range(4)]
    assert digest_of(world, items)[1:] == [
        f"{OLD}job_failed: 4 item(s), the oldest since 05 Jan 08:01 UTC",
        f"{OLD}disk (check failed): 1 item(s), the oldest since 05 Jan 08:00 UTC",
        f"{OLD}h1 (check failed): 1 item(s), the oldest since 05 Jan 09:00 UTC",
    ]


def test_40_old_groups_show_10_lines_and_how_many_more(world: World) -> None:
    lines = digest_of(world, [(f"h{i:02}", "check-failed", DAYS_AGO_10 + i) for i in range(40)])
    assert len(lines) == 12 and lines[1].startswith(f"{OLD}h00 (check failed): 1 item(s)")
    assert lines[-1] == "... and 30 more groups"


def test_a_digest_is_never_longer_than_25_lines(world: World) -> None:
    items = [(f"manager:coverage_k{i:02}", f"coverage_k{i:02}", DAYS_AGO_10) for i in range(40)]
    lines = digest_of(world, items)  # 1 + 40 counts + 10 old + 1 more = 52 lines
    assert len(lines) == 25 and lines[-1] == "... and 28 more lines left out"


def test_an_empty_digest_says_all_good_or_is_quiet_on_a_mini(world: World) -> None:
    world.now = T0 + 20 * 3600
    [(_, text, _)] = world.run()
    assert text == f"{TITLE}: daily digest: all good, nothing in the last 24 hours."
    world.now += 86400
    assert world.run(quiet=True) == []


def test_a_failed_post_is_kept_and_sent_by_the_next_run(world: World) -> None:
    world.run(opened(LOGIN, kind="network_pause_ask"))  # paged
    world.slack.down = True
    world.run(opened("disk", since=str(T0 - 3600)), f"ok\t{LOGIN}")
    assert world.code == router.POST_FAILED
    world.slack.down = False
    posts = world.run()
    assert [kind for kind, _, _ in posts] == ["page", "followup"]


def test_silence_holds_pages_until_it_ends(world: World) -> None:
    assert world.run(opened(LOGIN, kind="network_pause_ask"), silenced=True) == []
    [(kind, _, _)] = world.run()
    assert kind == "page"


def test_the_policy_table(tmp_path: Path) -> None:
    rules, settings = router.load_policy()
    assert settings == {"max_pages_per_hour": 6, "digest_hour_utc": 4}
    expect = {
        # PAUSE-ASK-1: the ask pages; the triggers, a person's pause and a keep are digest lines.
        "manager:network_pause_ask:7:20261128T100000": ("now", 0),
        "manager:proxy_login_refused:proxyempire": ("digest", 0),
        "manager:network_paused:x": ("digest", 0),
        "manager:network_kept:7:20261128T103000": ("digest", 0),
        # PAUSE-PARTS-1: a partly paused network pages after 15 minutes (a pause in progress heals).
        "manager:network_parts_mismatch:proxy-cheap": ("page", 15 * MIN),
        "manager:network_parts_mismatch:browser-settings": ("page", 15 * MIN),
        "manager:pulse_runs_open:20261116T22:proxy-cheap/lon1": ("digest", 0),
        "manager:coverage_summary": ("digest", 0),
        "manager:job_failed:raw_upload:reset:20261116T17": ("page", 180 * MIN),
        "manager:job_failed:coverage": ("page", 15 * MIN),
        "manager:job_stuck:calculate:4242": ("now", 0),
        # A failed calculation waits for its own retry (ALERT-RETRY-1), before the generic lines.
        "manager:job_failed:calculate": ("page", 100 * MIN),
        "check-failed:manager job calculate": ("page", 100 * MIN),
        "check-failed:manager job coverage": ("page", 60 * MIN),
        "manager:job_stuck:raw_upload:4243": ("page", 15 * MIN),
        "check-failed:queue": ("page", 60 * MIN),
        "network-down:network proxy-cheap residential": ("page", 30 * MIN),
        "restarted:atlas-caddy.service": ("digest", 0),
        # The page rules of 28 Nov 2026 (#1435), first match before the digest lines.
        "manager:pulse_nodes_lost:20261128T10": ("page", 15 * MIN),
        "manager:pulse_cells_lost:20261128T10": ("digest", 0),
        "manager:browser_host_over_limit:mini-2": ("page", 60 * MIN),
        # Its own row (ALERT-ABANDONED-1): a late finish closes it first; one reminder a day.
        "manager:browser_run_abandoned:mini-2:2026-11-28": ("page", 60 * MIN),
        "event:atlas-hourly-1764324000.service": ("page", 0),
        "event:atlas-pulse-1764324000.service": ("page", 0),
        "event:test machines": ("page", 0),
        "event:atlas-caddy.service": ("digest", 0),
        "info:deployed": ("digest", 0),
        # A database restart is a digest line, never a page (CALC-DBRESTART-2).
        "manager:db_restarted:2026-12-03T06:44:00.123456+00:00": ("digest", 0),
        # CHROME-AUTO-UPDATE-1: an update is a digest line; a failure or a restore pages at once.
        "manager:browser_chrome_updated:browser-1:159.0.8154.13": ("digest", 0),
        "manager:browser_chrome_update_failed:browser-2:159.0.8154.13:check:1": ("now", 0),
        "manager:browser_chrome_update_failed:browser-2:159.0.8154.13:update:3": ("now", 0),
        "manager:browser_chrome_restored:browser-2:158.0.8127.37": ("now", 0),
        "manager:browser_chrome_outdated:browser-2:2026-12-08": ("page", 15 * MIN),
        # CHROME-AUTO-UPDATE-2: an updater that stopped ticking is a digest line, never a page.
        "manager:browser_chrome_updater_stale:browser-2": ("digest", 0),
        # Every pause reason (407 login, 402 payment, forbidden host) has the same key forms.
        "manager:network_paused:7:20261128T103000": ("digest", 0),
        "manager:proxy_login_refused:7:20261128T10": ("digest", 0),
        "manager:proxy_login_refused:7:daily:20261128T10": ("digest", 0),
        # WEBSHARE-502-AUTH-1: the gateway's own auth service failing is a digest line.
        "manager:gateway_auth_failures:7:20261128T10": ("digest", 0),
    }
    for name, (action, grace) in expect.items():
        rule = router.rule_for(rules, name)
        assert (rule.action, rule.grace) == (action, grace), name
    abandoned = router.rule_for(rules, "manager:browser_run_abandoned:mini-2:2026-11-28")
    assert abandoned.repeat == 24 * 60 * MIN
    assert "a run that finishes later closes this alert" in abandoned.todo
    bad = tmp_path / "policy.txt"
    bad.write_text("x* | sometimes | 0 | 6 |\n")
    with pytest.raises(ValueError, match="unknown action"):
        router.load_policy(bad)


FAKE_CURL = r"""
import json, os, sys
from pathlib import Path
fake = Path(os.environ["FAKE"])
with open(fake / "curl.jsonl", "a") as out:
    out.write(json.dumps({"config": sys.stdin.read(), "argv": sys.argv[1:]}) + "\n")
if (fake / "slack-down").exists():
    sys.exit(22)
print(json.dumps({"ok": True, "ts": "1800000000.0001"}))
"""


def main_run(tmp: Path, monkeypatch, lines: str, now: int) -> int:
    monkeypatch.setenv("ATLAS_ALERTS_NOW", str(now))
    monkeypatch.setattr(sys, "stdin", io.StringIO(lines))
    return router.main(["router.py", str(tmp / "state"), TITLE, str(tmp / "cfg/slack-webhook")])


@pytest.fixture
def config(tmp_path: Path, monkeypatch) -> Path:
    (tmp_path / "state").mkdir()
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "slack-webhook").write_text("https://hooks.example.invalid/services/T0KEN-x\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text(f"#!{sys.executable}\n{FAKE_CURL}")
    (bin_dir / "curl").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("FAKE", str(tmp_path))
    return cfg


def test_dry_run_records_what_it_would_post_and_posts_nothing(tmp_path, monkeypatch, config):
    assert main_run(tmp_path, monkeypatch, opened(LOGIN, kind="network_pause_ask"), T0) == 0
    assert main_run(tmp_path, monkeypatch, f"ok\t{LOGIN}\n", T0 + 600) == 0
    lines = (tmp_path / "state/router-dry-run.jsonl").read_text().splitlines()
    page, follow = (json.loads(line) for line in lines)
    assert page["kind"] == "page" and follow["kind"] == "followup"
    assert follow["thread"] == f"dry-{T0}-1"  # paired with its page
    assert not (tmp_path / "curl.jsonl").exists()


def test_live_with_the_webhook_names_the_page_in_its_follow_up(tmp_path, monkeypatch, config):
    (config / "alert-router").write_text("live\n")
    main_run(tmp_path, monkeypatch, opened(LOGIN, kind="network_pause_ask", text="407"), T0)
    main_run(tmp_path, monkeypatch, f"ok\t{LOGIN}\n", T0 + 600)
    calls = [json.loads(line) for line in (tmp_path / "curl.jsonl").read_text().splitlines()]
    assert all("T0KEN" not in " ".join(c["argv"]) for c in calls)  # the URL is on stdin only
    assert calls[0]["config"] == 'url = "https://hooks.example.invalid/services/T0KEN-x"\n'
    follow = json.loads(calls[1]["argv"][calls[1]["argv"].index("--data-binary") + 1])
    assert follow["text"].endswith("(Page of 08:00 UTC: 407)")


def test_live_with_a_bot_replies_in_the_pages_thread(tmp_path, monkeypatch, config):
    (config / "alert-router").write_text("live\n")
    (config / "slack-bot").write_text("bot-secret-placeholder\nC0CHANNEL\n")
    main_run(tmp_path, monkeypatch, opened(LOGIN, kind="network_pause_ask"), T0)
    main_run(tmp_path, monkeypatch, f"ok\t{LOGIN}\n", T0 + 600)
    calls = [json.loads(line) for line in (tmp_path / "curl.jsonl").read_text().splitlines()]
    assert "Authorization: Bearer bot-secret-placeholder" in calls[0]["config"]
    assert all("bot-secret" not in " ".join(c["argv"]) for c in calls)
    bodies = [json.loads(c["argv"][c["argv"].index("--data-binary") + 1]) for c in calls]
    assert bodies[0]["channel"] == "C0CHANNEL" and "thread_ts" not in bodies[0]
    assert bodies[1]["thread_ts"] == "1800000000.0001"


def test_live_slack_down_exits_3_and_retries(tmp_path, monkeypatch, config):
    (config / "alert-router").write_text("live\n")
    (tmp_path / "slack-down").write_text("")
    assert main_run(tmp_path, monkeypatch, opened(LOGIN, kind="network_pause_ask"), T0) == 3
    (tmp_path / "slack-down").unlink()
    assert main_run(tmp_path, monkeypatch, "", T0 + 120) == 0
    assert len((tmp_path / "curl.jsonl").read_text().splitlines()) == 2


def test_the_digest_leaves_out_what_was_paged(world: World) -> None:
    world.run(opened(LOGIN, kind="network_pause_ask"), opened("load", since=str(T0)))
    world.later(10)
    world.run(f"ok\t{LOGIN}", "ok\tload")
    world.now = T0 + 20 * 3600
    [(_, text, _)] = world.run()
    assert text.splitlines()[1:] == ["- load (check failed): 1 time(s), the longest 10 min"]


def test_a_job_row_that_fails_again_after_healing_gets_its_grace_again(world: World) -> None:
    """job_failed:<job> is one row per job: a new failure bumps it and keeps its old first_at."""
    row = opened("manager:job_failed:raw_upload", kind="job_failed", since=str(T0))
    world.run(row)
    world.later(60)
    assert world.run("sweep\tmanager:") == []  # the next run was ok
    world.later(15 * 60)
    assert world.run(row, "sweep\tmanager:") == []  # fails again; first_at is 16 h old
    world.later(179)
    assert world.run(row, "sweep\tmanager:") == []
    world.later(1)
    [(kind, text, _)] = world.run(row, "sweep\tmanager:")
    assert kind == "page" and "Since 00:00 UTC (3 h)" in text


def test_a_bot_file_without_a_channel_is_a_failed_post(tmp_path, monkeypatch, config):
    (config / "alert-router").write_text("live\n")
    (config / "slack-bot").write_text("bot-secret-only\n")
    assert main_run(tmp_path, monkeypatch, opened(LOGIN, kind="network_pause_ask"), T0) == 3


NODES_LOST = "manager:pulse_nodes_lost:20270115T07"


def test_lost_pulse_nodes_page_after_15_minutes_and_runs_left_open_stay_digest(world) -> None:
    lost = opened(NODES_LOST, kind="pulse_nodes_lost", text="pulse hour 07: 2 of 9 nodes lost")
    gap = opened("manager:pulse_runs_open:20270115T07:proxy-cheap/lon1", kind="pulse_runs_open")
    assert world.run(lost, gap, "sweep\tmanager:") == []
    world.later(14)
    assert world.run(lost, gap, "sweep\tmanager:") == []  # within its grace
    world.later(1)
    [(kind, text, _)] = world.run(lost, gap, "sweep\tmanager:")
    assert kind == "page" and "2 of 9 nodes lost" in text and "pulse_runs_open" not in text
    assert "within 15 min" in text and "check the manager (a reset?)" in text
    restart = opened("atlas-caddy.service", kind="restarted")
    assert world.run(lost, gap, restart, "sweep\tmanager:") == []  # paged once; restart: digest


def test_a_failed_hour_unit_or_create_failed_pages_at_once_with_its_unit(world) -> None:
    hourly, pulse = "atlas-hourly-1768464000.service", "atlas-pulse-1768464000.service"
    posts = world.run(
        f"once\t{hourly}\tevent\tthe hourly test failed (journalctl --user -u {hourly})",
        f"once\t{pulse}\tevent\tthe pulse hour stopped with an error",
        "once\ttest machines\tevent\tcreate_failed: no capacity",
        "once\tatlas-caddy.service\tevent\tsomething else",
    )
    assert [kind for kind, _, _ in posts] == ["page", "page", "page"]
    hourly_text, pulse_text, machines_text = (text for _, text, _ in posts)
    assert f"Read journalctl --user -u {hourly}: the hourly test failed." in hourly_text
    assert f"Read journalctl --user -u {pulse}: the pulse hour crashed." in pulse_text
    assert "Read the create_failed line in the orchestrator journal." in machines_text
    assert "something else" not in "".join(text for _, text, _ in posts)  # other events: digest


@pytest.mark.parametrize(
    "why",
    [
        "refused our login (HTTP 401, 403 or 407 on 40 of 50 requests)",
        "payment required (HTTP 402 on 40 of 50 requests)",
        "refuses our account the IP-check host (HTTP 403 forbidden host on 40 of 50 requests)",
    ],
)
def test_every_pause_reason_pages_at_once(world: World, why: str) -> None:
    ask = opened(LOGIN, kind="network_pause_ask", text=why)
    [(kind, text, _)] = world.run(ask, "sweep\tmanager:")
    assert kind == "page" and why in text and "did not heal" not in text  # no grace
    paused = opened("manager:network_paused:7:20270115T081000", kind="network_paused", text=why)
    assert world.run(ask, paused, "sweep\tmanager:") == []  # a person's pause: the digest only


def test_a_lost_node_row_closes_after_the_next_hour_and_never_reminds(world) -> None:
    """ALERT-REPEAT-1: the row of a reset's lost nodes stays unacknowledged in the manager, but
    once the next pulse hour has run too it closes by itself: one page, one "recovered", no more."""
    since = str(T0 - 22 * MIN)  # lost at 07:38 in the 07:00 hour
    text = "pulse hour 07: 6 of 8 nodes lost"
    lost = opened(NODES_LOST, kind="pulse_nodes_lost", text=text, since=since)
    [(kind, _, _)] = world.run(lost, "sweep\tmanager:")
    assert kind == "page"  # its Slack thread is "ts-1"
    world.later(59)
    assert world.run(lost, "sweep\tmanager:") == []  # 08:59: the 08:00 hour is not over yet
    world.later(1)
    [(kind, text, thread)] = world.run(lost, "sweep\tmanager:")  # 09:00: the next hour ran
    assert kind == "followup" and thread == "ts-1" and "recovered at 09:00 UTC" in text
    posts = []
    for _ in range(4 * 30):  # the row stays in the manager's table for 30 days
        world.later(6 * 60)
        posts += [p for p in world.run(lost, "sweep\tmanager:") if p[0] != "digest"]
    assert posts == []
    assert NODES_LOST not in json.loads((world.state / "router.json").read_text())["open"]


def test_one_off_rules_repeat_after_30_days_and_the_others_after_6_hours() -> None:
    rules, _ = router.load_policy()
    one_off = {
        "manager:pulse_nodes_lost*",
        "event:atlas-hourly-*",
        "event:atlas-pulse-*",
        "event:test machines",
    }
    daily = {
        "manager:browser_run_abandoned*",  # one alert per host and UTC day (ALERT-ABANDONED-1)
        "manager:browser_chrome_update_failed*",  # one reminder a day (CHROME-AUTO-UPDATE-1)
        "manager:browser_chrome_restored*",
    }
    hourly = {"manager:network_pause_ask*"}  # until a person decides (PAUSE-ASK-1)
    assert {r.name for r in rules if r.repeat == 3600} == hourly
    assert {r.name for r in rules if r.repeat == 720 * 3600} == one_off
    assert {r.name for r in rules if r.repeat == 24 * 3600} == daily
    assert all(r.repeat == 6 * 3600 for r in rules if r.name not in one_off | daily | hourly)


def test_a_failed_hour_unit_pages_once_in_30_days(world) -> None:
    unit = "atlas-pulse-1768464000.service"
    line = f"once\t{unit}\tevent\tthe pulse hour stopped with an error"
    assert [kind for kind, _, _ in world.run(line)] == ["page"]
    posts = []
    for _ in range(4 * 30 - 1):  # the same unit failing again within 30 days: the digest only
        world.later(6 * 60)
        posts += [p for p in world.run(line) if p[0] != "digest"]
    assert posts == []


def test_an_ended_hour_first_seen_late_never_pages_and_other_rows_stay(world) -> None:
    old = opened(NODES_LOST, kind="pulse_nodes_lost", since=str(T0 - 4 * 60 * MIN))
    odd = opened("manager:pulse_nodes_lost:soon", kind="pulse_nodes_lost")  # since: now
    world.later(9 * 60)  # 17:00, ten hours after the 07:00 hour
    assert world.run(old, odd, "sweep\tmanager:") == []
    world.later(15)
    assert [kind for kind, _, _ in world.run(old, odd, "sweep\tmanager:")] == ["page"]  # odd only
    assert list(json.loads((world.state / "router.json").read_text())["open"]) == [
        "manager:pulse_nodes_lost:soon"
    ]


CALC = "manager:job_failed:calculate"
CALC_CHECK = "manager job calculate"
MIDNIGHT = 1_796_169_600  # 2026-12-02 00:00 UTC


def calc_failed(world: World, until: float) -> list[tuple]:
    """Runs the router every minute while the calculate job's last run is failed, as the manager
    row and the job check report it; returns every post."""
    posts = []
    while world.now < until:
        posts += world.run(
            opened(CALC, kind="job_failed", text="calculate failed", since=str(MIDNIGHT + 396)),
            opened(CALC_CHECK, text="the last run failed: database error"),
            "sweep\tmanager:",
        )
        world.later(1)
    return posts


def test_a_failed_calculation_its_retry_heals_within_100_minutes_never_pages(world) -> None:
    """ALERT-RETRY-1, 2 Dec: failed at 00:06:36, its retry (a first build of a day) ok at 01:10."""
    world.now = MIDNIGHT + 6 * MIN + 36
    assert calc_failed(world, MIDNIGHT + 70 * MIN) == []
    assert world.run("sweep\tmanager:", f"ok\t{CALC_CHECK}") == []
    events = json.loads((world.state / "router.json").read_text())["events"]
    assert {e["status"] for e in events} == {"healed"}


def test_a_failed_calculation_whose_retry_fails_too_pages_once_after_100_minutes(world) -> None:
    world.now = MIDNIGHT + 6 * MIN + 36
    assert calc_failed(world, MIDNIGHT + 106 * MIN) == []
    posts = calc_failed(world, MIDNIGHT + 150 * MIN)  # still failed at 02:30
    assert [p[0] for p in posts] == ["page", "page"]  # the manager row and the job check, once each
    manager, check = sorted(p[1] for p in posts)
    assert "manager alert: calculate failed\nSince 00:06 UTC (1 h 40 min)." in manager
    assert "It did not heal by itself within 1 h 40 min." in manager
    assert "manager job calculate: check failed: the last run failed" in check


def test_a_login_refused_during_a_failed_calculation_still_pages_at_once(world) -> None:
    world.now = MIDNIGHT + 6 * MIN + 36
    login = opened(LOGIN, kind="network_pause_ask", text="proxyempire refused our login (407)")
    [(kind, text, _)] = world.run(login, opened(CALC, kind="job_failed", text="calculate failed"))
    assert kind == "page" and "refused our login (407)" in text
