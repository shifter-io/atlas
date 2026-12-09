"""scripts/mini-watch.sh (MONITOR-1, #1094), the browser mini's own watchdog, against fake
launchctl, sysctl, df, du, id, osascript, mdutil and curl on PATH, a fake clock and a fake home.
It runs under the Linux bash of CI; the script keeps to bash 3.2 (macOS) and tries GNU date
before BSD date."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "mini-watch.sh"
TOKEN = "T0KEN-not-a-real-hook-mini-51c2"
WEBHOOK = f"https://hooks.example.invalid/services/{TOKEN}"
T0 = 1_800_000_000  # 2027-01-15 08:00 UTC
LABEL = "atlas.browser-node"
HEAD = "<!everyone> Atlas mini browser-2: "
BASH = os.environ.get("MINI_WATCH_BASH", "bash")  # a bash 3.2 build checks the macOS shell

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="GNU date and tools")

FAKE = r"""
import json, os, sys
from pathlib import Path
fake = Path(os.environ["FAKE"])
tool, args = Path(sys.argv[0]).name, sys.argv[1:]
with open(fake / "argv.jsonl", "a") as log:
    log.write(json.dumps([tool, *args]) + "\n")

def text(name, default=""):
    p = fake / name
    return p.read_text() if p.exists() else default

if tool == "launchctl":
    state, domain = text("service", "running"), text("domain", "gui")
    if state == "missing" or not args[1].startswith(domain + "/"):
        print(f"Could not find service in domain for port", file=sys.stderr)
        sys.exit(113)
    print(f"{args[1]} = {{\n\tactive count = 1\n\tstate = {state}\n}}")
elif tool == "sysctl":
    if args[-1] == "vm.swapusage":
        print(text("swap"), end="")
    else:
        print(text("loadavg", "{ 1.00 1.00 1.00 }") if args[-1] == "vm.loadavg" else 4)
elif tool == "df":
    print("Filesystem 1024-blocks Used Available Capacity Mounted")
    print(f"/dev/disk1 100 {text('used', '50')} {text('free', '50')} {text('disk', '40')}% /")
elif tool == "osascript":  # the important-usage read: "<capacity KB> <free KB>", else it fails
    if not (fake / "important").exists():
        print("execution error: Error: no volume (-2700)", file=sys.stderr)
        sys.exit(1)
    print(text("important"))
elif tool == "mdutil":
    print(text("mdutil", "/System/Volumes/Data:\n\tIndexing disabled.\n"), end="")
elif tool == "id":
    print(501)
elif tool == "du":
    print(text("du"), end="")
elif tool == "curl":
    (fake / "curl-config").write_text(sys.stdin.read())
    if (fake / "slack-down").exists():
        sys.exit(22)
    with open(fake / "posts.jsonl", "a") as posts:
        posts.write(args[args.index("--data-binary") + 1] + "\n")
"""


def iso(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()


class Mini:
    def __init__(self, tmp: Path) -> None:
        self.home, self.fake, self.bin = tmp / "home", tmp / "fake", tmp / "bin"
        self.node = tmp / "node-state"
        for d in (self.home, self.fake, self.bin, self.node / "logs"):
            d.mkdir(parents=True)
        for tool in ("launchctl", "sysctl", "df", "id", "curl", "du", "osascript", "mdutil"):
            path = self.bin / tool
            path.write_text(f"#!{sys.executable}\n{FAKE}")
            path.chmod(0o755)
        webhook = self.home / ".config" / "atlas" / "slack-webhook"
        webhook.parent.mkdir(parents=True)
        webhook.write_text(WEBHOOK + "\n")
        webhook.chmod(0o600)
        self.now = T0
        self.heartbeat_hour = "off"
        self.gap = "600"  # once() moves the clock by hours: the queue test sets the real gap
        self.log(run_at=T0 - 600, pending=0)

    def log(
        self, run_at: int | None, pending: int, rotated: bool = False, start_at: int | None = None
    ) -> None:
        """The node's log: a run line finished at run_at, a run started at start_at and an hour
        line with pending bundles."""
        lines = [{"at": iso(T0 - 3600), "kind": "run", "deadline": iso(T0)}]
        if run_at is not None:
            lines.append(
                {"at": iso(run_at), "batch": 7, "deadline": iso(run_at + 60), "kind": "run"}
            )
        if start_at is not None:
            lines.append({"at": iso(start_at), "batch": 8, "kind": "start", "target": "x"})
        lines.append({"at": iso(T0 - 300), "kind": "hour", "outbox_pending": pending})
        path = self.node / "logs" / "browser-node.jsonl"
        body = "".join(json.dumps(line, sort_keys=True) + "\n" for line in lines)
        if rotated:
            path.with_name("browser-node.jsonl.1").write_text(body)
            body = ""
        path.write_text(body)

    def set(self, name: str, value: str | None) -> None:
        path = self.fake / name
        if value is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(value)

    def run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "FAKE": str(self.fake),
            "ATLAS_ALERTS_NOW": str(self.now),
            "ATLAS_ALERTS_HEARTBEAT_HOUR": self.heartbeat_hour,
        }
        result = subprocess.run(
            [BASH, str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60
        )
        if check:
            assert result.returncode == 0, result.stderr
        return result

    def check(self, *extra: str) -> list[str]:
        before = len(self.posts())
        self.run(
            "check",
            "--host",
            "browser-2",
            "--state",
            str(self.node),
            "--label",
            LABEL,
            "--gap-minutes",
            self.gap,
            *extra,
        )
        return self.posts()[before:]

    def posts(self) -> list[str]:
        path = self.fake / "posts.jsonl"
        if not path.exists():
            return []
        return [json.loads(line)["text"] for line in path.read_text().splitlines()]


@pytest.fixture
def mini(tmp_path: Path) -> Mini:
    return Mini(tmp_path)


# The disk alert's breakdown when du and the swap read nothing (df's 50 KB in use).
NOTHING_READ = (
    "the node 0.0K (none readable); swap used unknown; the rest 50.0K, not the node's "
    "(biggest readable: none readable)"
)


def once(mini: Mini, service: str, detail: str, heal) -> None:
    assert mini.check() == [f"{HEAD}{service}: check failed: {detail}"]
    mini.now += 3600
    assert mini.check() == []
    heal()
    assert mini.check() == [f"{HEAD}{service}: recovered: ok again"]


def launchctl_calls(mini: Mini) -> list[list[str]]:
    calls = [json.loads(a) for a in (mini.fake / "argv.jsonl").read_text().splitlines()]
    return [call[1:] for call in calls if call[0] == "launchctl"]


def test_a_healthy_mini_posts_nothing(mini: Mini) -> None:
    assert mini.check() == []
    assert launchctl_calls(mini) == [["print", f"gui/501/{LABEL}"]]


def test_the_node_as_a_system_daemon(mini: Mini) -> None:
    """The minis run the node from /Library/LaunchDaemons: the system domain is read too (#1107)."""
    mini.set("domain", "system")
    assert mini.check() == []
    assert launchctl_calls(mini) == [["print", f"gui/501/{LABEL}"], ["print", f"system/{LABEL}"]]
    mini.set("domain", "nowhere")
    once(mini, "browser service", f"{LABEL} is not loaded", lambda: mini.set("domain", "system"))


@pytest.mark.parametrize(
    ("state", "detail"),
    [("missing", f"{LABEL} is not loaded"), ("waiting", f"{LABEL} is loaded but not running")],
)
def test_browser_service_not_running(mini: Mini, state: str, detail: str) -> None:
    mini.set("service", state)
    once(mini, "browser service", detail, lambda: mini.set("service", None))


def test_queue_late_after_two_gaps_with_no_start_and_no_finish(mini: Mini) -> None:
    mini.gap = "27"
    mini.log(run_at=T0 - 54 * 60, pending=0)
    assert mini.check() == []  # 2 x 27 minutes: not yet late
    mini.log(run_at=T0 - 70 * 60, pending=0, start_at=T0 - 55 * 60)
    once(
        mini,
        "queue",
        "late: no run started or finished for 55 min (2 gaps: 54 min)",
        lambda: mini.log(run_at=mini.now - 60, pending=0),
    )


def test_a_long_run_with_starts_on_rhythm_is_not_late(mini: Mini) -> None:
    """A linkedin run takes about 50 minutes: no run finishes for 55 minutes while runs still
    start every gap (QUEUE-LATE-1, #1257). Only no finish for 90 minutes is late then."""
    mini.gap = "27"
    mini.log(run_at=T0 - 55 * 60, pending=0, start_at=T0 - 60)
    assert mini.check() == []
    mini.log(run_at=T0 - 90 * 60, pending=0, start_at=T0 - 26 * 60)
    assert mini.check() == []
    mini.log(run_at=T0 - 91 * 60, pending=0, start_at=T0 - 60)
    once(
        mini,
        "queue",
        "late: the last run finished 91 min ago (limit: 90 min)",
        lambda: mini.log(run_at=mini.now - 60, pending=0),
    )


def test_a_long_gap_raises_the_finish_limit(mini: Mini) -> None:
    mini.gap = "60"
    mini.log(run_at=T0 - 119 * 60, pending=0, start_at=T0 - 60)
    assert mini.check() == []
    mini.log(run_at=T0 - 121 * 60, pending=0, start_at=T0 - 60)
    assert mini.check() == [
        f"{HEAD}queue: check failed: late: the last run finished 121 min ago (limit: 120 min)"
    ]


def test_a_dead_node_alerts_its_service_and_its_queue(mini: Mini) -> None:
    """A node that stopped: no heartbeat in its log, no start, no finish."""
    mini.gap = "27"
    mini.set("service", "waiting")
    mini.log(run_at=T0 - 60 * 60, pending=0, start_at=T0 - 60 * 60)
    assert mini.check() == [
        f"{HEAD}browser service: check failed: {LABEL} is loaded but not running",
        f"{HEAD}queue: check failed: late: no run started or finished for 60 min (2 gaps: 54 min)",
    ]


def test_an_unreadable_start_time_is_a_failure(mini: Mini) -> None:
    path = mini.node / "logs" / "browser-node.jsonl"
    with path.open("a") as log:
        log.write('{"at": "soon", "kind": "start"}\n')
    assert mini.check() == [f"{HEAD}queue: check failed: the last start line has no readable time"]


def test_the_rotated_log_is_read_and_no_run_is_a_failure(mini: Mini) -> None:
    mini.log(run_at=T0 - 60, pending=0, rotated=True)
    assert mini.check() == []
    (mini.node / "logs" / "browser-node.jsonl.1").unlink()
    assert mini.check() == [f"{HEAD}queue: check failed: no finished run in the node's log"]


# The disk alert's breakdown when the node holds 10 of df's 100 KB: the node fills the disk.
NODE_FILLS = (
    "the node 10.0K (state/outbox 10.0K); swap used unknown; the rest 40.0K, not the node's "
    "(biggest readable: none readable)"
)


def test_uploads_disk_and_load(mini: Mini) -> None:
    mini.log(run_at=T0 - 60, pending=4)
    once(
        mini,
        "uploads",
        "4 run bundles are waiting to upload",
        lambda: mini.log(run_at=mini.now - 60, pending=3),
    )
    mini.now += 86400  # the daily cap: 2 posts a test here
    mini.log(run_at=mini.now - 60, pending=0)
    mini.set("du", f"10\t{mini.node}/outbox\n")
    mini.set("disk", "86")
    full = f"the disk is 86% full (clears at 80%); {NODE_FILLS}"
    once(mini, "disk", full, lambda: mini.set("disk", "80"))
    mini.now += 86400
    mini.log(run_at=mini.now - 60, pending=0)
    mini.set("loadavg", "{ 9.00 9.00 8.50 }")
    once(mini, "load", "the 15-minute load is 8.50 on 4 CPUs", lambda: mini.set("loadavg", None))


def test_a_failed_post_is_tried_again(mini: Mini) -> None:
    mini.set("service", "missing")
    mini.set("slack-down", "")
    result = mini.run(
        "check", "--host", "browser-2", "--state", str(mini.node), "--label", LABEL, check=False
    )
    assert result.returncode == 1 and "posting to Slack failed" in result.stderr
    mini.set("slack-down", None)
    assert len(mini.check()) == 1


def test_heartbeat_silence_and_test_post(mini: Mini) -> None:
    mini.heartbeat_hour = "8"
    assert mini.check() == ["Atlas mini browser-2: all good"]
    assert mini.check() == []
    mini.run("silence", "08")  # a leading zero is not octal
    mini.set("disk", "99")
    assert mini.check() == []
    mini.now += 8 * 60
    mini.set("disk", None)
    mini.run("silence", "30")
    mini.set("disk", "99")
    assert mini.check() == []
    mini.now += 1800
    full = f"the disk is 99% full (clears at 80%); {NOTHING_READ}"
    assert mini.check() == [f"{HEAD}disk: check failed: {full}"]
    mini.run("test", "--host", "browser-2")
    assert mini.posts()[-1] == "Atlas mini browser-2: watchdog installed"


def test_the_webhook_stays_secret_and_private(mini: Mini) -> None:
    mini.set("service", "missing")
    result = mini.run("check", "--host", "browser-2", "--state", str(mini.node), "--label", LABEL)
    argv = (mini.fake / "argv.jsonl").read_text()
    assert TOKEN not in argv + result.stdout + result.stderr + "".join(mini.posts())
    assert (mini.fake / "curl-config").read_text() == f'url = "{WEBHOOK}"\n'
    (mini.home / ".config" / "atlas" / "slack-webhook").chmod(0o644)
    result = mini.run("test", "--host", "browser-2", check=False)
    assert result.returncode == 1 and "must be mode 600" in result.stderr


@pytest.mark.parametrize(
    "args",
    [
        ("check", "--host", "mini", "--state", "x", "--label", LABEL),
        ("check", "--host", "browser-2"),
        ("check", "--host", "browser-2", "--state", "x", "--label", LABEL, "--gap-minutes", "0"),
        ("check", "--host", "browser-2", "--state", "x", "--label", LABEL, "--repeat-hours", "0"),
        ("check", "--host", "browser-2", "--state", "x", "--label", LABEL, "--recover-minutes", ""),
        ("silence", "soon"),
        ("nothing",),
    ],
)
def test_bad_arguments(mini: Mini, args: tuple[str, ...]) -> None:
    result = mini.run(*args, check=False)
    assert result.returncode == 1 and result.stderr.startswith("mini-watch: ")


def test_live_router_a_late_queue_that_recovers_within_the_hour_posts_nothing(mini) -> None:
    (mini.home / ".config" / "atlas" / "alert-router").write_text("live\n")
    mini.gap = "27"
    mini.log(run_at=T0 - 55 * 60, pending=0)  # late: 2 gaps of 27 min
    assert mini.check() == []
    mini.now += 30 * 60
    mini.log(run_at=mini.now - 60, pending=0)
    assert mini.check() == []
    mini.log(run_at=mini.now - 61 * 60 - 55 * 60, pending=0)
    mini.check()
    mini.now += 61 * 60
    [text] = mini.check()
    assert text.startswith(HEAD + "queue: check failed: late: ")


def gb(size: float) -> int:
    return int(size * 1024 * 1024)  # in du's and df's KB


def test_a_disk_at_the_limit_pages_once_and_shows_what_fills_it(mini: Mini) -> None:
    """MINI-DISK-1: above 85% it pages once; it clears only at 80%, so a disk that hovers at
    85-86% no longer pages, recovers and pages again. MINI-DISK-2: its message splits the disk
    into the node, the swap and the rest, here with the numbers of a real mini's survey."""
    caches, node = mini.home / "Library" / "Caches", mini.node
    sizes = [
        (2.4, f"{node}/camoufox"),
        (1.2, f"{node}/asset-cache"),
        (0.6, f"{node}/app"),
        (0.3, f"{caches}/Homebrew"),
        (0.29, f"{node}/uv-cache"),
        (0.2, "/private/var/folders"),
        (0.11, f"{node}/logs"),
    ]
    mini.set("du", "".join(f"{gb(size)}\t{path}\n" for size, path in sizes))
    mini.set("used", str(gb(142.4)))
    mini.set("swap", "total = 28672.00M  used = 27648.00M  free = 1024.00M  (encrypted)\n")
    mini.set("disk", "86")
    detail = (
        "the node 4.6G (state/camoufox 2.4G, state/asset-cache 1.2G, state/app 614.4M); "
        "swap used 27.0G; the rest 137.8G, not the node's "
        "(biggest readable: ~/Library/Caches/Homebrew 307.2M, /private/var/folders 204.8M)"
    )
    assert mini.check() == [
        f"{HEAD}disk: check failed: the disk is 86% full (clears at 80%); {detail}"
    ]
    for percent in ("85", "86", "81", "84"):
        mini.now += 600
        mini.set("disk", percent)
        assert mini.check() == []
    mini.now += 600
    mini.set("disk", "80")
    assert mini.check() == [f"{HEAD}disk: recovered: ok again"]
    mini.set("disk", "85")
    assert mini.check() == []  # at the limit, not above it


# MINI-ALERT-1: never a stream. Each check below is a new process, as under launchd: the gate's
# state is in files, so it survives a watchdog restart.
DISK_HEAD = f"{HEAD}disk: check failed: the disk is 86% full (clears at 80%); "


def held(mini: Mini) -> dict:
    return json.loads((mini.node / "logs" / "mini-watch.json").read_text())


def test_a_disk_flapping_for_six_hours_pages_once_and_never_recovers(mini: Mini) -> None:
    mini.set("du", f"10\t{mini.node}/outbox\n")  # the node fills it: a page, not information
    posts = []
    for step in range(36):  # 6 hours, every 10 minutes: 86%, then 80%, ...
        mini.set("disk", "80" if step % 2 else "86")
        posts += mini.check()
        mini.now += 600
    assert posts == [DISK_HEAD + NODE_FILLS]
    assert held(mini)["held"] == 35  # 17 failures and 18 short recoveries, all to the log
    assert held(mini)["last_held"] == "disk: recovered after 10 min"
    mini.set("disk", "86")
    assert mini.check() == [DISK_HEAD + NODE_FILLS]  # 6 quiet hours since its post: it posts


def test_a_failure_of_two_hours_posts_once_and_recovers_once(mini: Mini) -> None:
    mini.log(run_at=T0 - 60, pending=4)
    posts = []
    for _ in range(12):
        posts += mini.check()
        mini.now += 600
    mini.log(run_at=mini.now - 60, pending=0)
    posts += mini.check()
    assert posts == [
        f"{HEAD}uploads: check failed: 4 run bundles are waiting to upload",
        f"{HEAD}uploads: recovered: ok again",
    ]


def test_settings_shorten_the_recovery_and_repeat_times(mini: Mini) -> None:
    mini.log(run_at=T0 - 60, pending=4)
    short = ("--repeat-hours", "1", "--recover-minutes", "5")
    assert len(mini.check(*short)) == 1
    mini.now += 300
    mini.log(run_at=mini.now - 60, pending=0)
    assert mini.check(*short) == [f"{HEAD}uploads: recovered: ok again"]
    mini.log(run_at=mini.now - 60, pending=4)
    assert mini.check(*short) == []  # within the hour
    mini.log(run_at=mini.now - 60, pending=0)
    mini.check(*short)
    mini.now += 3600
    mini.log(run_at=mini.now - 60, pending=4)
    assert len(mini.check(*short)) == 1


def test_the_daily_cap_holds_the_rest_of_the_day(mini: Mini) -> None:
    mini.set("service", "missing")
    mini.gap = "27"
    mini.log(run_at=None, pending=4)  # its last run finished an hour ago: late
    mini.set("du", f"10\t{mini.node}/outbox\n")
    mini.set("disk", "86")
    mini.set("loadavg", "{ 9.00 9.00 8.50 }")
    posts = mini.check()
    assert len(posts) == 4  # service, queue, uploads, disk; the load is held
    assert posts[-1] == (
        f"{DISK_HEAD}{NODE_FILLS} (post 4 of 4 today: further events go to the mini's log "
        "until 00:00 UTC)"
    )
    assert held(mini) == {
        "day": "2027-01-15",
        "posts": 4,
        "held": 1,
        "last_held": f"{HEAD}load: check failed: the 15-minute load is 8.50 on 4 CPUs",
    }
    mini.now += 16 * 3600  # the next day (UTC): posts again
    mini.set("service", None)
    assert mini.check() == [f"{HEAD}browser service: recovered: ok again"]


def test_a_disk_the_machine_fills_is_information_until_it_is_critical(mini: Mini) -> None:
    info = (
        f"Atlas mini browser-2: disk, for information (the machine fills it, not the node): "
        f"the disk is 86% full (clears at 80%); {NOTHING_READ}"
    )
    mini.set("disk", "86")  # du reads nothing of the node's: the machine fills the disk
    assert mini.check() == [info]
    mini.now += 3600
    mini.set("disk", "80")
    assert mini.check() == []  # no "recovered" for information
    mini.set("disk", "86")
    assert mini.check() == []  # once a day
    mini.set("disk", "93")
    assert mini.check() == [
        f"{HEAD}disk: check failed: the disk is 93% full (clears at 80%); {NOTHING_READ}"
    ]
    mini.now += 3600
    mini.set("disk", "80")
    assert mini.check() == [f"{HEAD}disk: recovered: ok again"]
    mini.now += 86400
    mini.log(run_at=mini.now - 60, pending=0)
    mini.set("disk", "86")
    assert mini.check() == [info]  # the next day


# MINI-DISK-3: the important-usage figure (purgeable space counts as free) and the Spotlight guard.
SPOTLIGHT = "Atlas mini browser-2: Spotlight, for information: "
FIX = ". The fix: sudo mdutil -i off /System/Volumes/Data, then sudo mdutil -X /System/Volumes/Data"


def osascript_calls(mini: Mini) -> list[list[str]]:
    calls = [json.loads(a) for a in (mini.fake / "argv.jsonl").read_text().splitlines()]
    return [call[1:] for call in calls if call[0] == "osascript"]


def test_the_important_figure_decides_the_page(mini: Mini) -> None:
    mini.set("du", f"10\t{mini.node}/outbox\n")  # the node fills it: a page
    mini.set("disk", "95")  # df counts the purgeable space as used: no page on it
    mini.set("important", "1000 150")  # 85% in important usage: at the limit
    assert mini.check() == []
    [call] = osascript_calls(mini)
    assert call[:3] == ["-l", "JavaScript", "-e"] and call[-1] == "/System/Volumes/Data"
    assert "NSURLVolumeAvailableCapacityForImportantUsageKey" in call[3]
    mini.set("disk", "60")
    mini.set("important", "1000 149")  # 85.1%, rounded up as df does
    assert mini.check() == [
        f"{HEAD}disk: check failed: the disk is 86% full (important usage; clears at 80%); "
        f"df 60%, purgeable 99.0K; {NODE_FILLS}"
    ]
    mini.now += 3600
    mini.set("important", "1000 200")  # 80%: it clears on the important figure too
    assert mini.check() == [f"{HEAD}disk: recovered: ok again"]


@pytest.mark.parametrize("answer", [None, "NaN NaN", "0 0", "100 200"])
def test_df_decides_when_the_important_read_fails(mini: Mini, answer: str | None) -> None:
    mini.set("important", answer)
    mini.set("disk", "86")

    def run() -> str:
        args = ("check", "--host", "browser-2", "--state", str(mini.node), "--label", LABEL)
        return mini.run(*args, "--gap-minutes", mini.gap).stdout

    out = run()
    assert mini.posts() == [
        "Atlas mini browser-2: disk, for information (the machine fills it, not the node): "
        f"the disk is 86% full (clears at 80%); {NOTHING_READ}"
    ]
    assert (
        "Atlas mini browser-2: the important usage of /System/Volumes/Data is unreadable: "
        "df decides today" in out
    )
    assert "unreadable" not in run()  # one log line a day
    mini.now += 86400
    mini.log(run_at=mini.now - 60, pending=0)
    assert "unreadable" in run()


def test_spotlight_enabled_is_one_message_a_day(mini: Mini) -> None:
    mini.set("important", f"{gb(460)} {gb(130)}")
    mini.set("free", str(gb(127)))  # a 3G gap: fine
    mini.set("mdutil", "/System/Volumes/Data:\n\tIndexing enabled. \n")
    message = f"{SPOTLIGHT}indexing is enabled on /System/Volumes/Data{FIX}"
    assert mini.check() == [message]
    assert held(mini)["posts"] == 1  # it counts in the daily cap
    mini.now += 3600
    assert mini.check() == []
    mini.now += 86400
    mini.log(run_at=mini.now - 60, pending=0)
    assert mini.check() == [message]
    mini.now += 86400
    mini.log(run_at=mini.now - 60, pending=0)
    mini.set("mdutil", None)  # indexing off and a small gap: nothing
    assert mini.check() == []


def test_a_purgeable_gap_over_20g_is_one_message_a_day(mini: Mini) -> None:
    mini.set("important", f"{gb(460)} {gb(130)}")
    mini.set("free", str(gb(100)))
    mini.run("silence", "30")
    assert mini.check() == []  # silenced: it waits, it is not marked done
    mini.now += 1800
    gap = "the purgeable gap (important free minus df's free) is 30.0G, over 20G"
    assert mini.check() == [f"{SPOTLIGHT}{gap}{FIX}"]
    assert mini.check() == []
    mini.now += 86400
    mini.log(run_at=mini.now - 60, pending=0)
    mini.set("mdutil", "/System/Volumes/Data:\n\tIndexing enabled. \n")
    assert mini.check() == [f"{SPOTLIGHT}indexing is enabled on /System/Volumes/Data; {gap}{FIX}"]
    mini.now += 86400
    mini.log(run_at=mini.now - 60, pending=0)
    mini.set("mdutil", None)
    mini.set("free", str(gb(110)))  # exactly 20G: not over
    assert mini.check() == []
