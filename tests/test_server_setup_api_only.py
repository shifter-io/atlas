"""scripts/server-setup.sh --api-only (API-ONLY-DEPLOY-1, #1535): the API alone goes to a commit.

The server holds the orchestrator's checkout ($SRC at O) and a venv with O's atlas; the target T
is one commit later. --api-only builds the API from its own worktree (api-src) at T and leaves
$SRC, the venv and the droplets' wheel as they were, unless the skew gate finds a path between O
and T that changes what the API reads or how it is served. The fakes are those of
test_server_setup (uv, go, caddy, psql, systemctl) and test_server_setup_switch (curl, jq, sleep).
"""

import fnmatch
import hashlib
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import test_server_setup as setup
import test_server_setup_switch as switch

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
API_CHANGE = {"api/cmd/siteapi/answer.go": "package main\n", "docs/api.md": "held rank\n"}


def git(*args: str) -> str:
    return subprocess.run([*GIT, *args], capture_output=True, text=True, check=True).stdout.strip()


def server(tmp_path: Path, change: dict[str, str], env: str = "staging") -> tuple[str, str]:
    """main = O then T (O plus `change`); the server's $SRC is detached at O and its venv holds
    O's atlas, as a full deploy of O leaves them. Returns (O, T)."""
    orch, bare = setup.one_commit_repo(tmp_path, {"api/go.mod": f"module x\n\ngo {setup.GO}\n"})
    work = tmp_path / "work"
    for name, text in change.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(text)
    git("-C", str(work), "add", "-A")
    git("-C", str(work), "commit", "-qm", "t")
    git("-C", str(work), "push", "-q", str(bare), "main")
    target = git("-C", str(work), "rev-parse", "HEAD")
    src = tmp_path / "home" / "atlas" / env / "src"
    git("clone", "-q", str(bare), str(src))
    git("-C", str(src), "checkout", "-q", "--detach", orch)
    venv = tmp_path / "home" / "atlas" / env / "venv"
    check = f'*installed-check.py*) exec "{sys.executable}" "$@" ;;'
    setup.stub(venv / "bin" / "python", f'case "$*" in {check} *) echo "{venv}/pkg" ;; esac')
    (venv / "pkg").mkdir(exist_ok=True)
    subprocess.run(["cp", "-R", f"{src}/src/atlas/.", f"{venv}/pkg/"], check=True)
    return orch, target


def api_only(tmp_path: Path, target: str, *flags: str, env: str = "staging", **extra: str):
    return setup.dry_run(
        tmp_path,
        env,
        "--ref",
        target,
        "--api-only",
        *flags,
        systemctl=switch.FAKE_SYSTEMCTL,
        FAKE_API=str(tmp_path / "home" / "atlas" / env / "api"),
        FAKE_LOG=str(tmp_path / "log"),
        **extra,
    )


def snapshot(tmp_path: Path, env: str = "staging") -> dict[str, str]:
    """What --api-only must never change: $SRC's HEAD, every venv file, the droplets' wheel."""
    root = tmp_path / "home" / "atlas" / env
    files = sorted(p for p in (root / "venv").rglob("*") if p.is_file())
    venv = hashlib.sha256(b"".join(p.as_posix().encode() + p.read_bytes() for p in files))
    current = root / "wheels" / "current.json"
    return {
        "head": git("-C", str(root / "src"), "rev-parse", "HEAD"),
        "venv": venv.hexdigest(),
        "current": current.read_text() if current.exists() else "",
    }


def test_dry_run_plans_only_the_api(tmp_path):
    orch, target = server(tmp_path, API_CHANGE, env="production")
    unit = tmp_path / "home" / ".config" / "systemd" / "user" / "atlas-orchestrator.service"
    setup.stub(unit, "")
    before = snapshot(tmp_path, "production")
    out = api_only(tmp_path, target, "--dry-run", env="production")
    assert out.returncode == 0, out.stderr
    home = tmp_path / "home"
    src, api_src = home / "atlas/production/src", home / "atlas/production/api-src"
    assert f"+ git -C {src} worktree add -q --detach {api_src} {target}" in out.stdout
    assert f"+ build {home}/atlas/production/api/{target}/siteapi" in out.stdout
    assert f"check the venv's atlas package matches {src}/src/atlas" in out.stdout
    assert "+ systemctl --user restart atlas-api@blue" in out.stdout
    assert f"/healthz names {target}" in out.stdout
    plan = out.stdout.replace(str(tmp_path), "<tmp>")
    for never in ("uv", "Python", "psql", "wheel", "db-seed", "orchestrator.service",
                  "server-alerts", "cdn-edges", "git clone", "/src checkout"):  # fmt: skip
        assert never not in plan, never
    assert out.stdout.splitlines()[-1] == (
        f"server-setup: production serves API {target}; the orchestrator stays on {orch}"
    )
    assert snapshot(tmp_path, "production") == before
    assert setup.uv_calls(tmp_path) == []


@pytest.mark.parametrize(
    "path",
    [
        "src/atlas/calculated/answers.py",
        "scripts/server-setup/site.caddy",
        "scripts/server-setup.sh",
        "src/atlas/migrate_v23_v24.sql",
        "src/atlas/names.py",
        "configs/targets.toml",
        "configs/prix-\u00e9t\u00e9.toml",  # git would quote it without -z
    ],
)
def test_skew_gate_refuses_a_range_that_changes_what_the_api_reads(tmp_path, path):
    orch, target = server(tmp_path, {**API_CHANGE, path: "changed\n"})
    out = api_only(tmp_path, target, "--dry-run")
    assert out.returncode == 1
    assert f"{orch}..{target} changes what the API reads or how it is served" in out.stderr
    assert "deploy fully instead" in out.stderr
    assert out.stderr.splitlines()[-1] == path  # only the blocked path, never api/ or docs/
    assert not (tmp_path / "home" / "atlas" / "staging" / "api-src").exists()


def test_skew_gate_refuses_a_target_behind_the_orchestrator(tmp_path):
    orch, target = server(tmp_path, API_CHANGE)
    src = tmp_path / "home" / "atlas" / "staging" / "src"
    git("-C", str(src), "checkout", "-q", "--detach", target)  # the orchestrator runs T
    out = api_only(tmp_path, orch, "--dry-run")
    assert out.returncode == 1
    assert f"{orch} does not descend from the orchestrator's {target}" in out.stderr


@pytest.mark.parametrize(
    ("args", "message"),
    [((), "usage: server-setup.sh"), (("--ref", "0" * 40), "no orchestrator checkout")],
)
def test_api_only_needs_a_ref_and_the_orchestrator_checkout(tmp_path, args, message):
    out = setup.dry_run(tmp_path, "staging", "--api-only", "--dry-run", *args)
    assert out.returncode in (1, 2)
    assert message in out.stderr


def test_a_venv_that_is_not_the_orchestrator_commit_stops_before_anything(tmp_path):
    orch, target = server(tmp_path, API_CHANGE)
    pkg = tmp_path / "home" / "atlas" / "staging" / "venv" / "pkg"
    (pkg / "__init__.py").write_text("VERSION = 1\n")
    out = api_only(tmp_path, target)
    assert out.returncode == 1
    assert f"the installed atlas in {pkg} is not {orch}'s src/atlas; nothing was switched" in (
        out.stderr
    )
    root = tmp_path / "home" / "atlas" / "staging"
    assert not (root / "api-src").exists()
    assert not (root / "api" / target).exists()
    assert switch.unit_steps(tmp_path) == []
    assert setup.uv_calls(tmp_path) == []


def test_api_only_switches_the_api_and_leaves_the_orchestrator(tmp_path):
    """A real run: T's siteapi is built already; blue serves OLD. Green starts on T, the
    self-check passes, and $SRC's HEAD, the venv and current.json are byte-for-byte unchanged."""
    orch, target = server(tmp_path, API_CHANGE)
    api = switch.live(tmp_path, target)
    current = api.parent / "wheels" / "current.json"
    current.write_text(f'{{"commit": "{orch}"}}\n')
    before = snapshot(tmp_path)
    out = api_only(tmp_path, target)
    assert out.returncode == 0, out.stderr
    assert snapshot(tmp_path) == before
    assert setup.uv_calls(tmp_path) == []
    api_src = api.parent / "api-src"
    assert git("-C", str(api_src), "rev-parse", "HEAD") == target
    assert (api / "serving").read_text() == "green\n"
    assert (api / "green").readlink() == Path(target)
    assert f"-e --arg c {target} .revision == $c" in switch.logged(tmp_path, "jq")
    assert out.stdout.splitlines()[-1] == (
        f"server-setup: staging serves API {target}; the orchestrator stays on {orch}"
    )
    units = tmp_path / "home" / ".config" / "systemd" / "user"
    names = sorted(p.name for p in units.iterdir())
    assert names == ["atlas-caddy.service", "atlas-staging-api@.service"]

    # A second --api-only run to T finds the API serving it: no colour starts.
    steps = len(switch.unit_steps(tmp_path))
    out = api_only(tmp_path, target)
    assert out.returncode == 0, out.stderr
    assert not [s for s in switch.unit_steps(tmp_path)[steps:] if "start" in s]
    assert snapshot(tmp_path) == before

    # A later full deploy to T moves the orchestrator; the API already serves T, and its
    # siteapi is reused: no colour starts (the fake systemctl calls every colour active, so the
    # idle one is stopped again).
    steps = len(switch.unit_steps(tmp_path))
    out = setup.dry_run(
        tmp_path,
        "staging",
        "--ref",
        target,
        systemctl=switch.FAKE_SYSTEMCTL,
        ATLAS_REPO_URL=str(tmp_path / "repo.git"),
        FAKE_API=str(api),
        FAKE_LOG=str(tmp_path / "log"),
    )
    assert out.returncode == 0, out.stderr
    assert git("-C", str(api.parent / "src"), "rev-parse", "HEAD") == target
    assert "sync" in setup.uv_calls(tmp_path)
    assert not [s for s in switch.unit_steps(tmp_path)[steps:] if "start" in s]
    assert (api / "serving").read_text() == "green\n"
    assert out.stdout.splitlines()[-1] == f"server-setup: staging serves {target}"


def test_a_half_made_api_checkout_stops_naming_the_fix(tmp_path):
    _, target = server(tmp_path, API_CHANGE)
    api_src = tmp_path / "home" / "atlas" / "staging" / "api-src"
    (api_src / "api").mkdir(parents=True)  # a copy left by hand, no git
    out = api_only(tmp_path, target, "--dry-run")
    assert out.returncode == 1
    assert f"{api_src} is not a checkout git knows: remove it and run again" in out.stderr


def blocked_patterns() -> list[str]:
    body = re.search(r"^API_ONLY_BLOCKED=\(\n(.*?)\n\)$", setup.SCRIPT.read_text(), re.M | re.S)
    return shlex.split(body.group(1))


def is_blocked(path: str) -> bool:
    """bash's [[ $path == $pat ]]: `*` matches any run of characters, `/` included."""
    return any(fnmatch.fnmatchcase(path, pat) for pat in blocked_patterns())


API_TABLES = setup.ROOT / "src" / "atlas" / "dbserver" / "api_tables.txt"
WRITE = r"(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|COPY|TRUNCATE(?:\s+TABLE)?|MERGE\s+INTO)"
DDL = r"(?:ALTER\s+TABLE|CREATE\s+(?:OR\s+REPLACE\s+)?(?:TABLE|VIEW)(?:\s+IF\s+NOT\s+EXISTS)?)"
# A write or table change whose table name is filled in at run time (f-string, format,
# sql.Identifier).
CHANGE = rf"(?:{WRITE}|ALTER\s+TABLE|DROP\s+TABLE(?:\s+IF\s+EXISTS)?)"
DYNAMIC = re.compile(CHANGE + r"\s+(?:ONLY\s+)?(?:\{|%s|[\"']\s*\+)", re.I)
# Tables whose writer the grep cannot find: the file that writes them (it must be blocked) and
# the name it uses, with the reason.
UNFOUND_WRITERS = {
    "place_names": ("src/atlas/names.py", '"place_names"', "names.fill: a dynamic INSERT"),
    "asn_label_names": ("src/atlas/names.py", '"asn_labels"', "a view over names.fill's lists"),
    "test_event_buckets": ("src/atlas/schema.sql", "test_event_buckets_add", "a trigger fills it"),
}
# Files with a dynamic write that never changes a row the API reads.
DYNAMIC_ALLOWED = {
    "src/atlas/dbserver/check.py": "db-server check: table owners and grants, never rows",
}


def sources() -> dict[str, str]:
    """Every Python and SQL file of the package, by its repository path."""
    root = setup.ROOT / "src" / "atlas"
    return {
        p.relative_to(setup.ROOT).as_posix(): p.read_text()
        for p in sorted(root.rglob("*"))
        if p.suffix in (".py", ".sql") and p.is_file()
    }


def test_every_writer_of_what_the_api_reads_is_blocked():
    """A file that writes (or defines) a table or view of api_tables.txt, or writes the API's
    catalog (schema site), sends --api-only to a full deploy; a table with no writer found
    names its writer in UNFOUND_WRITERS (a dynamic table name the grep cannot see)."""
    tables = [
        line.removeprefix("public.").strip()
        for line in API_TABLES.read_text().splitlines()
        if line.startswith("public.")
    ]
    names = "|".join(map(re.escape, tables))
    target = rf'\s+(?:ONLY\s+)?(?:public\.)?"?({names})\b'
    writes, defines = re.compile(WRITE + target, re.I), re.compile(DDL + target, re.I)
    site = re.compile(WRITE + r"\s+site\.", re.I)
    written: set[str] = set()
    for path, text in sources().items():
        found = set(writes.findall(text))
        if found or defines.search(text) or site.search(text):
            assert is_blocked(path), f"{path} writes {sorted(found) or 'the schema'}"
        if DYNAMIC.search(text) and path not in DYNAMIC_ALLOWED:
            assert is_blocked(path), f"{path} writes a table it names at run time"
        if not re.search(r"(^|/)(migrate_\w+|schema)\.sql$", path):
            written |= found
    for table in tables:
        if table not in written:
            assert table in UNFOUND_WRITERS, f"{table}: no writer found; name it in UNFOUND_WRITERS"
    for table, (path, name, _reason) in UNFOUND_WRITERS.items():
        assert table in tables and is_blocked(path) and name in sources()[path], table
    for path in DYNAMIC_ALLOWED:
        assert DYNAMIC.search(sources()[path]) and not is_blocked(path), path


@pytest.mark.parametrize(
    "path",
    [
        "api/internal/store/migrations/0009_x.sql",
        "docs/campaign.html",
        "tests/test_x.py",
        "src/atlas/orchestrator/api.py",
        "src/atlas/cli.py",
    ],
)
def test_the_api_docs_tests_and_other_python_are_allowed(path):
    assert not is_blocked(path)
