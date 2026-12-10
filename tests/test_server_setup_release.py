"""scripts/server-setup.sh --release vN (RELEASE-V24-1): a commit of the branch release/vN.

The server holds a full install (a checkout cloned from the bare repository and a venv whose fake
python answers db-schema.py from FAKE_DB and the inline calculated-layer read from FAKE_CALC). The
repository's main is C0 then M; release/v7 is C0 then R (off main), release/v8 is C0 then R8, and
the branch other is C0 then X. Every tree's src/atlas/storage.py says SCHEMA_VERSION = 7 and its
calculated/store_steps.py SCHEMA_VERSION = 3. The other fakes are test_server_setup's.
"""

import hashlib
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest
import test_server_setup as setup
from test_server_setup_migrate import SYSTEMCTL, migrations, no_install, snapshot

SCHEMA, CALCULATED = "CREATE TABLE s();\n", "CREATE TABLE c();\n"
S, C = (hashlib.sha256(t.encode()).hexdigest() for t in (SCHEMA, CALCULATED))
TREE = {
    "api/go.mod": "module example\n\ngo 1.0\n",
    "src/atlas/__init__.py": "VERSION = 2\n",
    "src/atlas/storage.py": "SCHEMA_VERSION = 7\n",
    "src/atlas/schema.sql": SCHEMA,
    "src/atlas/calculated/store_steps.py": "SCHEMA_VERSION = 3\n",
    "src/atlas/calculated/schema.sql": CALCULATED,
}
# The live venv's python: the calculated-layer read (its inline code names calculation_schema)
# from FAKE_CALC (FAKE_CALC_FAIL: it fails), db-schema.py as test_server_setup's VENV_PYTHON.
PYTHON = r"""
case "$*" in
*installed-check.py*) exec "@PYTHON@" "$@" ;;
*calculation_schema*) [ -z "$FAKE_CALC_FAIL" ] || exit 1; cat "$FAKE_CALC" ;;
*db-schema.py*--expected*) echo "${FAKE_EXPECTED:-7 sum}" ;;
*db-schema.py*) cat "$FAKE_DB" ;;
*) echo "@PKG@" ;;
esac
"""


def git(cwd: Path, *args: str) -> str:
    command = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(cwd)]
    return subprocess.run([*command, *args], check=True, capture_output=True, text=True).stdout


def commit_on(work: Path, branch: str, base: str, version: str) -> str:
    git(work, "checkout", "-q", "-B", branch, base)
    (work / "src/atlas/__init__.py").write_text(f"VERSION = {version}\n")
    git(work, "commit", "-qam", branch)
    return git(work, "rev-parse", "HEAD").strip()


def server(tmp_path: Path, db: str = f"7 {S}", calc: str = f"3 {C}") -> dict[str, str]:
    """The repository, its tools stubbed, and staging installed at main; the checkout has no
    remote-tracking release/v7 (the script must fetch it). Returns the commits by name."""
    _, bare = setup.one_commit_repo(tmp_path, TREE)
    work = tmp_path / "work"
    commits = {"C0": git(work, "rev-parse", "HEAD").strip()}
    commits["M"] = commit_on(work, "main", commits["C0"], "4")
    commits["R"] = commit_on(work, "release/v7", commits["C0"], "3")
    commits["R8"] = commit_on(work, "release/v8", commits["C0"], "5")
    commits["X"] = commit_on(work, "other", commits["C0"], "6")
    git(work, "push", "-q", "--force", str(bare), "main", "release/v7", "release/v8", "other")
    root = tmp_path / "home" / "atlas" / "staging"
    subprocess.run(["git", "clone", "-q", str(bare), str(root / "src")], check=True)
    git(root / "src", "update-ref", "-d", "refs/remotes/origin/release/v7")
    venv = root / "venv"
    body = PYTHON.replace("@PYTHON@", sys.executable).replace("@PKG@", f"{venv}/pkg")
    setup.stub(venv / "bin" / "python", body)
    (venv / "pkg").mkdir()
    (venv / "pkg" / "__init__.py").write_text("VERSION = 1\n")
    setup.private_files(tmp_path, "staging", "k" * 64)
    (tmp_path / "db").write_text(db + "\n")
    (tmp_path / "calc").write_text(calc + "\n" if calc else "")
    return commits


def run(tmp_path: Path, commit: str, *flags: str, **extra: str):
    return setup.dry_run(
        tmp_path,
        "staging",
        "--ref",
        commit,
        *flags,
        systemctl=SYSTEMCTL,
        ATLAS_REPO_URL=str(tmp_path / "repo.git"),
        FAKE_DB=str(tmp_path / "db"),
        FAKE_CALC=str(tmp_path / "calc"),
        FAKE_LOG=str(tmp_path / "log"),
        **extra,
    )


def untouched(tmp_path: Path, before: dict[str, str]) -> bool:
    """Nothing installed, migrated or switched."""
    return snapshot(tmp_path) == before and no_install(tmp_path) and migrations(tmp_path) == []


@pytest.mark.parametrize("name", ["R", "C0"])
def test_migrate_only_on_a_release_commit_with_equal_layers_changes_nothing(tmp_path, name):
    """R (only on release/v7) and C0 (on both lines): both layers equal, so exit 0, no
    db-migrate, no temporary venv, nothing changed; the release branch was fetched."""
    commits = server(tmp_path)
    before = snapshot(tmp_path)
    out = run(tmp_path, commits[name], "--migrate-only", "--release", "v7")
    assert out.returncode == 0, out.stderr
    assert out.stdout.splitlines()[-1] == "server-setup: nothing to migrate (schema 7)"
    assert setup.uv_calls(tmp_path) == []
    assert untouched(tmp_path, before)
    src = tmp_path / "home" / "atlas" / "staging" / "src"
    assert git(src, "rev-parse", "refs/remotes/origin/release/v7").strip() == commits["R"]


def test_a_full_run_installs_a_release_commit(tmp_path):
    commits = server(tmp_path)
    out = run(tmp_path, commits["R"], "--release", "v7")
    assert f"server-setup: the database's schema v7 is {commits['R']}'s" in out.stdout
    assert "sync" in setup.uv_calls(tmp_path)
    assert "api/go.mod names Go 1.0" in out.stderr  # the run went on past the install


@pytest.mark.parametrize(
    ("name", "flags", "line"),
    [
        ("X", (), "main"),
        ("X", ("--release", "v7"), "release/v7"),
        ("R", (), "main"),
        ("M", ("--release", "v7"), "release/v7"),
    ],
)
@pytest.mark.parametrize("mode", [(), ("--migrate-only",)])
def test_a_commit_off_the_line_is_refused(tmp_path, name, flags, line, mode):
    """Off both lines, with and without the flag; a release commit without it; a main commit
    under it (not on release/v7). A full run and --migrate-only both stop, nothing changed."""
    commits = server(tmp_path)
    before = snapshot(tmp_path)
    out = run(tmp_path, commits[name], *mode, *flags)
    assert out.returncode == 1
    assert f"server-setup: commit {commits[name]} is not on {line}\n" in out.stderr
    assert untouched(tmp_path, before)


def test_api_only_takes_the_release_line_too(tmp_path):
    commits = server(tmp_path)
    out = run(tmp_path, commits["M"], "--api-only", "--release", "v7")
    assert out.returncode == 1
    assert f"commit {commits['M']} is not on release/v7" in out.stderr


@pytest.mark.parametrize(
    "args",
    [
        ("--release", "v7"),
        ("--ref", "0" * 40, "--release", "7"),
        ("--ref", "0" * 40, "--release", "v7x"),
        ("--ref", "0" * 40, "--release", "release/v7"),
        ("--ref", "0" * 40, "--release"),
    ],
)
def test_release_needs_a_ref_and_a_vn_name(tmp_path, args):
    out = setup.dry_run(tmp_path, "staging", *args, "--dry-run")
    assert out.returncode == 2
    assert "[--release vN]" in out.stderr


@pytest.mark.parametrize("mode", [(), ("--migrate-only",)])
def test_a_name_that_is_not_the_commit_s_schema_stops(tmp_path, mode):
    commits = server(tmp_path)
    before = snapshot(tmp_path)
    out = run(tmp_path, commits["R8"], *mode, "--release", "v8")
    assert out.returncode == 1
    assert f"--release v8: {commits['R8']} has schema v7, not v8; nothing was changed" in out.stderr
    assert untouched(tmp_path, before)


@pytest.mark.parametrize(
    ("db", "calc", "stop"),
    [
        ("8 newer", f"3 {C}", "--release v7: database 8 against 7 ("),
        ("6 old", f"3 {C}", "--release v7: database 6 against 7 ("),
        ("7 other", f"3 {C}", "the database's schema layer records [7 other], "),
        (f"7 {S}\n7 {S}", f"3 {C}", f"the database's schema layer records [7 {S}; 7 {S}], "),
        (f"7 {S}", "3 other", "the database's calculated layer records [3 other], "),
        (f"7 {S}", f"2 {C}", f"the database's calculated layer records [2 {C}], "),
        (f"7 {S}", f"2 {C}\n3 {C}", f"the database's calculated layer records [2 {C}; 3 {C}], "),
        (f"7 {S}", "", "the database's calculated layer records [], "),  # no calculation_schema
    ],
)
def test_migrate_only_under_release_stops_on_any_difference(tmp_path, db, calc, stop):
    commits = server(tmp_path, db, calc)
    before = snapshot(tmp_path)
    out = run(tmp_path, commits["R"], "--migrate-only", "--release", "v7")
    assert out.returncode == 1
    assert stop in out.stderr
    assert "a release never migrates; nothing was changed" in out.stderr
    assert "nothing to migrate" not in out.stdout
    assert setup.uv_calls(tmp_path) == []
    assert untouched(tmp_path, before)


@pytest.mark.parametrize(("db", "code"), [("8 newer", 1), (f"7 {S}", 0)])
def test_the_release_checks_come_before_quiet(tmp_path, db, code):
    """An active calculate scope: a schema mismatch is named as one (not as the scope), and an
    equal database needs no quiet orchestrator (nothing migrates)."""
    commits = server(tmp_path, db)
    out = run(
        tmp_path,
        commits["R"],
        "--migrate-only",
        "--release",
        "v7",
        FAKE_ACTIVE="atlas-staging-calculate.scope",
    )
    assert out.returncode == code
    assert "is active" not in out.stderr
    if code:
        assert "--release v7: database 8 against 7 (" in out.stderr
    else:
        assert "nothing to migrate (schema 7)" in out.stdout


@pytest.mark.parametrize("db", ["6 old", "8 newer"])
def test_a_full_run_under_release_stops_on_a_schema_difference(tmp_path, db):
    commits = server(tmp_path, db)
    before = snapshot(tmp_path)
    out = run(tmp_path, commits["R"], "--release", "v7")
    assert out.returncode == 1
    have = db.split()[0]
    stop = f"--release v7: database {have} against 7 ({commits['R']}); a release never migrates"
    assert stop in out.stderr
    assert "migrate it first" not in out.stderr and "down step" not in out.stderr
    assert untouched(tmp_path, before)


def test_an_unreadable_calculated_layer_stops(tmp_path):
    commits = server(tmp_path)
    out = run(tmp_path, commits["R"], "--migrate-only", "--release", "v7", FAKE_CALC_FAIL="1")
    assert out.returncode == 1
    assert "could not read the database's calculated layer" in out.stderr
    assert "nothing was changed" in out.stderr


@pytest.mark.parametrize("mode", [(), ("--migrate-only",)])
def test_no_live_venv_stops(tmp_path, mode):
    """A release must prove the schema equal: with no venv to read it with, the full run and
    --migrate-only stop, nothing changed (without the flag a full run only notes it)."""
    commits = server(tmp_path)
    (tmp_path / "home" / "atlas" / "staging" / "venv" / "bin" / "python").unlink()
    before = snapshot(tmp_path)
    out = run(tmp_path, commits["R"], *mode, "--release", "v7")
    assert out.returncode == 1
    stop = "--release v7: no installed venv to read the database's schema with; nothing was"
    assert stop in out.stderr
    assert "NOTICE" not in out.stdout
    assert untouched(tmp_path, before)


def test_the_dry_run_plans_the_comparison(tmp_path):
    commits = server(tmp_path)
    src = tmp_path / "home" / "atlas" / "staging" / "src"
    git(src, "fetch", "-q", "origin", "+refs/heads/release/v7:refs/remotes/origin/release/v7")
    before = snapshot(tmp_path)
    out = run(tmp_path, commits["R"], "--migrate-only", "--release", "v7", "--dry-run")
    assert out.returncode == 0, out.stderr
    assert "+ git -C" in out.stdout and "+refs/heads/release/v7:" in out.stdout
    assert f"with {commits['R']}'s, read from git; never db-migrate" in out.stdout
    assert setup.uv_calls(tmp_path) == []
    assert snapshot(tmp_path) == before


def test_the_release_path_never_migrates_or_asks_quiet():
    text = setup.SCRIPT.read_text()
    body = setup.block(text, "release_compare()")
    assert "db-migrate --database-file" not in body and "migrate_db" not in body
    assert "\tquiet\n" not in body and "uv sync" not in body
    main = setup.block(text, "migrate_main()")
    assert main.index("release_compare") < main.index("\tquiet\n")
    assert "\tdown_steps" not in body
    assert "ls-tree --name-only origin/main scripts/db/" in setup.block(text, "down_steps()")


class Rows:
    """A read-only connection's fake: to_regclass names the table (or None), then its rows."""

    def __init__(self, table, rows):
        self.table, self.rows, self.sql = table, rows, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        self.sql.append((query, params))
        return self

    def fetchone(self):
        return (self.table,)

    def __iter__(self):
        return iter(self.rows)


def calculated_read() -> str:
    found = re.search(r"^CALCULATED_READ='(.*?)'$", setup.SCRIPT.read_text(), re.M | re.S)
    return found.group(1)


@pytest.mark.parametrize(("table", "out"), [("calculation_schema", "3 c\n"), (None, "")])
def test_the_inline_reader_is_read_only(monkeypatch, capsys, table, out):
    import atlas.storage_read

    conn, seen = Rows(table, [(3, "c")]), []
    monkeypatch.setattr(atlas.storage_read, "connect", lambda *a: seen.append(a) or conn)
    monkeypatch.setattr(sys, "argv", ["-c", "/x/database.toml"])
    exec(compile(calculated_read(), "CALCULATED_READ", "exec"), types.ModuleType("r").__dict__)
    assert capsys.readouterr().out == out
    settings = ("default_transaction_read_only=on", "statement_timeout=10000")
    assert seen == [("/x/database.toml", *settings)]
    assert conn.sql[0] == ("SELECT to_regclass(%s)", ("calculation_schema",))
    assert "from atlas.storage_read import connect" in calculated_read()
    assert 'bin/python" -I -c "$CALCULATED_READ"' in setup.SCRIPT.read_text()


def blob(path: str) -> bytes:
    """The file at the repository's HEAD, as git holds it."""
    command = ["git", "-C", str(setup.ROOT), "cat-file", "blob", f"HEAD:{path}"]
    return subprocess.run(command, check=True, capture_output=True).stdout


def test_the_git_read_checksums_and_versions_are_the_code_s():
    """The guard against formula drift: release_compare reads the target's (version, checksum)
    from git (sha256 of each schema.sql blob, SCHEMA_VERSION by the script's sed pattern); they
    must be what storage._schema() and store_steps.schema() record for this tree."""
    from atlas import storage
    from atlas.calculated import store_steps

    sed = "s/^SCHEMA_VERSION = \\([0-9][0-9]*\\)$/\\1/p"
    assert sed in setup.SCRIPT.read_text()
    version = re.compile(r"^SCHEMA_VERSION = ([0-9][0-9]*)$", re.M)
    for folder, module, checksum in (
        ("src/atlas/", storage, storage._schema()[1]),
        ("src/atlas/calculated/", store_steps, store_steps.schema()[1]),
    ):
        assert hashlib.sha256(blob(folder + "schema.sql")).hexdigest() == checksum, folder
        declared = blob(folder + Path(module.__file__).name).decode()
        assert [int(v) for v in version.findall(declared)] == [module.SCHEMA_VERSION], folder
