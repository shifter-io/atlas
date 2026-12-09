"""scripts/server-setup.sh and a schema migration (SETUP-MIGRATE-1, #1553): migrate first.

The server holds a full install of the commit C (its checkout and a venv whose fake python
answers db-schema.py from the FAKE_DB file); C's src/atlas/storage.py says SCHEMA_VERSION = 7.
A full run compares that with the database's version before the checkout moves or uv sync runs;
--migrate-only migrates with C's own code in a temporary venv while the orchestrator is stopped.
The fakes are test_server_setup's (uv, its venv's python and atlas, go, caddy, psql).
"""

import hashlib
import subprocess
import types
from pathlib import Path

import pytest
import test_server_setup as setup

# systemctl is-active: FAKE_ACTIVE names the unit that runs, and every unit runs once the file
# FAKE_ACTIVE_FILE exists; every other unit is inactive.
SYSTEMCTL = r"""
case "$*" in
*is-active*)
	if [ -e "${FAKE_ACTIVE_FILE:-/nonexistent}" ]; then echo active; exit 0; fi
	case "$*" in *"${FAKE_ACTIVE:-none}"*) echo active ;; *) echo inactive ;; esac ;;
esac
"""
DOWN = "scripts/db/down-v8-to-v7.sql"


def server(tmp_path: Path, db: str, env: str = "staging") -> str:
    """A full install of a one-commit main (with a v8 → v7 down step) whose database records
    `db`; returns the commit."""
    commit, _ = setup.one_commit_repo(tmp_path, {DOWN: "SELECT 1;\n"})
    root = tmp_path / "home" / "atlas" / env
    clone = ["git", "clone", "-q", str(tmp_path / "repo.git"), str(root / "src")]
    subprocess.run(clone, check=True)
    venv = root / "venv"
    setup.venv_python(venv)
    (venv / "pkg").mkdir()
    (venv / "pkg" / "__init__.py").write_text("VERSION = 1\n")  # the release before C
    setup.private_files(tmp_path, env, "k" * 64)
    (tmp_path / "db").write_text(db + "\n")
    return commit


def run(tmp_path: Path, commit: str, *flags: str, env: str = "staging", **extra: str):
    return setup.dry_run(
        tmp_path,
        env,
        "--ref",
        commit,
        *flags,
        systemctl=SYSTEMCTL,
        ATLAS_REPO_URL=str(tmp_path / "repo.git"),
        FAKE_DB=str(tmp_path / "db"),
        FAKE_LOG=str(tmp_path / "log"),
        FAKE_EXPECTED="7 sum",
        ATLAS_MIGRATE_RETRY_SECONDS="0",
        **extra,
    )


def snapshot(tmp_path: Path, env: str = "staging") -> dict[str, str]:
    """What the gate and --migrate-only never change: the checkout's HEAD, every venv file, the
    droplets' wheel folder, the API folder and the units."""
    home = tmp_path / "home"
    root = home / "atlas" / env
    files = sorted(p for p in (root / "venv").rglob("*") if p.is_file())
    venv = hashlib.sha256(b"".join(p.as_posix().encode() + p.read_bytes() for p in files))
    units = home / ".config" / "systemd" / "user"
    return {
        "head": subprocess.run(
            ["git", "-C", str(root / "src"), "rev-parse", "HEAD"], capture_output=True, text=True
        ).stdout,
        "venv": venv.hexdigest(),
        "wheels": str(sorted((root / "wheels").rglob("*"))),
        "api": str(sorted((root / "api").rglob("*"))),
        "units": str(sorted(units.rglob("*"))),
    }


def no_install(tmp_path: Path) -> bool:
    """Neither a wheel build nor a uv sync ran (tool checks such as `uv --version` may)."""
    calls = setup.uv_calls(tmp_path)
    return "build" not in calls and "sync" not in calls


def migrations(tmp_path: Path) -> list[str]:
    log = tmp_path / "log.migrate"
    return log.read_text().splitlines() if log.exists() else []


def test_an_equal_schema_goes_on_to_the_sync(tmp_path):
    commit = server(tmp_path, "7 sum")
    out = run(tmp_path, commit)
    assert f"server-setup: the database's schema v7 is {commit}'s" in out.stdout
    assert "sync" in setup.uv_calls(tmp_path)
    assert "api/go.mod names Go 1.0" in out.stderr  # the run went on past the install
    assert migrations(tmp_path) == []


def test_an_older_database_stops_with_the_migrate_first_order(tmp_path):
    commit = server(tmp_path, "6 old")
    before = snapshot(tmp_path)
    out = run(tmp_path, commit, env="staging")
    assert out.returncode == 1
    assert f"the database is at schema v6 and {commit} needs v7: migrate it first" in out.stderr
    assert "nothing was changed" in out.stderr
    order = [
        "systemctl --user stop atlas-staging-orchestrator.service",
        "systemctl --user is-active atlas-staging-calculate.scope",
        f"bash scripts/server-setup.sh staging --ref {commit} --migrate-only",
        f"bash scripts/server-setup.sh staging --ref {commit}\n",
        "systemctl --user start atlas-staging-orchestrator.service",
    ]
    at = [out.stderr.index(step) for step in order]
    assert at == sorted(at)
    assert "staging first" in out.stderr
    assert snapshot(tmp_path) == before
    assert no_install(tmp_path)
    assert migrations(tmp_path) == []


def test_a_newer_database_stops_naming_the_down_step(tmp_path):
    commit = server(tmp_path, "7 sum\n8 newer", env="production")
    before = snapshot(tmp_path, "production")
    out = run(tmp_path, commit, env="production")
    assert out.returncode == 1
    assert f"the database is ahead of this code (schema v8, {commit} has v7)" in out.stderr
    assert f"a rollback needs the down step first: {DOWN}" in out.stderr
    assert snapshot(tmp_path, "production") == before
    assert no_install(tmp_path)


def test_an_unreadable_database_version_stops_with_nothing_changed(tmp_path):
    commit = server(tmp_path, "")
    out = run(tmp_path, commit)
    assert out.returncode == 1
    assert "the database records no schema version; nothing was changed" in out.stderr
    assert no_install(tmp_path)


def test_the_dry_run_prints_the_ahead_stop(tmp_path):
    commit = server(tmp_path, "8 newer")
    out = run(tmp_path, commit, "--dry-run")
    assert "+ STOP: the database is ahead of this code (schema v8" in out.stdout
    assert "+ a real run stops here" in out.stdout


def test_the_dry_run_prints_the_stop(tmp_path):
    commit = server(tmp_path, "6 old")
    out = run(tmp_path, commit, "--dry-run")
    assert "api/go.mod names Go 1.0" in out.stderr  # the plan went on to the build
    assert f"+ STOP: the database is at schema v6 and {commit} needs v7" in out.stdout
    assert "+ a real run stops here" in out.stdout


def test_a_first_install_is_not_compared(tmp_path):
    out = setup.first_install(tmp_path)
    assert "NOTICE: no installed venv to read the database's schema version with" in out.stdout


@pytest.mark.parametrize(
    "unit", ["atlas-staging-orchestrator.service", "atlas-staging-calculate.scope"]
)
def test_migrate_only_refuses_while_the_orchestrator_or_a_calculation_runs(tmp_path, unit):
    commit = server(tmp_path, "6 old")
    before = snapshot(tmp_path)
    out = run(tmp_path, commit, "--migrate-only", FAKE_ACTIVE=unit)
    assert out.returncode == 1
    assert f"--migrate-only: {unit} is active: stop the orchestrator" in out.stderr
    assert "nothing was migrated" in out.stderr
    assert setup.uv_calls(tmp_path) == []
    assert migrations(tmp_path) == []
    assert snapshot(tmp_path) == before


def test_migrate_only_migrates_in_a_temporary_venv(tmp_path):
    commit = server(tmp_path, "6 old")
    before = snapshot(tmp_path)
    out = run(tmp_path, commit, "--migrate-only")
    assert out.returncode == 0, out.stderr
    assert migrations(tmp_path) == ["PGOPTIONS=-c lock_timeout=3s"]
    assert (tmp_path / "db").read_text() == "7 sum\n"
    assert snapshot(tmp_path) == before  # the live venv, src, wheels, API and units
    assert setup.uv_calls(tmp_path)[-1] == "sync"
    assert "build" not in setup.uv_calls(tmp_path)
    assert out.stdout.splitlines()[-1] == (
        f"server-setup: the database is on {commit}'s schema; next: bash scripts/server-setup.sh"
        f" staging --ref {commit}, then start the orchestrator"
    )


def test_migrate_only_retries_a_lock_timeout(tmp_path):
    commit = server(tmp_path, "6 old")
    out = run(tmp_path, commit, "--migrate-only", FAKE_LOCKED="2")
    assert out.returncode == 0, out.stderr
    assert len(migrations(tmp_path)) == 3
    assert "waited too long for a lock (try 2 of 3)" in out.stdout


def test_migrate_only_checks_the_orchestrator_again_before_a_retry(tmp_path):
    commit = server(tmp_path, "6 old")
    active = tmp_path / "log.migrate"  # written by the first try
    out = run(tmp_path, commit, "--migrate-only", FAKE_LOCKED="1", FAKE_ACTIVE_FILE=str(active))
    assert out.returncode == 1
    assert "atlas-staging-orchestrator.service is active" in out.stderr
    assert len(migrations(tmp_path)) == 1


def test_migrate_only_runs_db_migrate_on_an_equal_schema(tmp_path):
    """The base versions match: db-migrate still runs (it changes nothing on a current database
    and brings a stale calculated layer up), and the check passes."""
    commit = server(tmp_path, "7 sum")
    out = run(tmp_path, commit, "--migrate-only")
    assert out.returncode == 0, out.stderr
    assert migrations(tmp_path) == ["PGOPTIONS=-c lock_timeout=3s"]


def test_migrate_only_stops_after_three_lock_timeouts(tmp_path):
    commit = server(tmp_path, "6 old")
    out = run(tmp_path, commit, "--migrate-only", FAKE_LOCKED="3")
    assert out.returncode == 1
    assert len(migrations(tmp_path)) == 3
    assert "db-migrate failed (above) on try 3 of 3; the database stays on v6" in out.stderr
    assert "never force it" in out.stderr
    assert (tmp_path / "db").read_text() == "6 old\n"


def test_a_committed_migration_whose_compaction_waited_is_not_retried(tmp_path):
    commit = server(tmp_path, "6 old")
    out = run(tmp_path, commit, "--migrate-only", FAKE_COMPACT_LOCKED="1")
    assert out.returncode == 0, out.stderr
    assert len(migrations(tmp_path)) == 1
    assert "db-migrate recorded v7 and stopped after it (above)" in out.stdout
    assert "waited too long for a lock" not in out.stdout
    assert out.stdout.splitlines()[-1].startswith(
        f"server-setup: the database is on {commit}'s schema; next: bash scripts/server-setup.sh"
    )


def test_migrate_only_stops_at_once_on_another_failure(tmp_path):
    commit = server(tmp_path, "6 old")
    out = run(tmp_path, commit, "--migrate-only", FAKE_MIGRATE_FAIL="1")
    assert out.returncode == 1
    assert len(migrations(tmp_path)) == 1
    assert "Command failed (ValueError)" in out.stderr


def test_migrate_only_checks_the_recorded_checksum(tmp_path):
    commit = server(tmp_path, "6 old")
    out = run(tmp_path, commit, "--migrate-only", FAKE_MIGRATED="7 other")
    assert out.returncode == 1
    assert f"the database records [7 other], not {commit}'s [7 sum]" in out.stderr


def test_migrate_only_refuses_a_database_ahead(tmp_path):
    commit = server(tmp_path, "8 newer")
    out = run(tmp_path, commit, "--migrate-only")
    assert out.returncode == 1
    assert f"a rollback needs the down step first: {DOWN}" in out.stderr
    assert migrations(tmp_path) == []


def test_migrate_only_dry_run_plans_and_builds_nothing(tmp_path):
    commit = server(tmp_path, "6 old")
    before = snapshot(tmp_path)
    out = run(tmp_path, commit, "--migrate-only", "--dry-run")
    assert out.returncode == 0, out.stderr
    assert "PGOPTIONS='-c lock_timeout=3s' <temporary venv>/bin/atlas db-migrate" in out.stdout
    assert f"next: bash scripts/server-setup.sh staging --ref {commit}" in out.stdout
    assert setup.uv_calls(tmp_path) == []
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize(
    "args", [("--migrate-only",), ("--ref", "0" * 40, "--migrate-only", "--api-only")]
)
def test_migrate_only_needs_a_ref_and_no_api_only(tmp_path, args):
    out = setup.dry_run(tmp_path, "staging", *args, "--dry-run")
    assert out.returncode == 2
    assert "--migrate-only" in out.stderr  # the usage line names it


def load_reader():
    """db-schema.py as a module, compiled in memory: no __pycache__ beside the templates."""
    path = setup.TEMPLATES / "db-schema.py"
    module = types.ModuleType("db_schema")
    exec(compile(path.read_text(), str(path), "exec"), module.__dict__)
    return module


class FakeConn:
    def __init__(self, rows):
        self.rows, self.sql = rows, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query):
        self.sql.append(query)
        return self

    def fetchall(self):
        return self.rows


def test_reader_reads_read_only_and_prints_each_row(monkeypatch, capsys):
    import atlas.storage_read

    reader = load_reader()
    conn = FakeConn([(23, "a"), (24, "b")])
    seen = []
    monkeypatch.setattr(atlas.storage_read, "connect", lambda *a: seen.append(a) or conn)
    assert reader.main(["db-schema.py", "/x/database.toml"]) == 0
    assert capsys.readouterr().out == "23 a\n24 b\n"
    assert seen == [("/x/database.toml", *reader.SETTINGS)]
    assert reader.SETTINGS == ("default_transaction_read_only=on", "statement_timeout=10000")
    assert conn.sql == ["SELECT version, checksum FROM schema_versions ORDER BY version"]


def test_reader_expected_is_the_package_own_row(capsys):
    from atlas import storage

    assert load_reader().main(["db-schema.py", "--expected"]) == 0
    assert capsys.readouterr().out == f"{storage.SCHEMA_VERSION} {storage._schema()[1]}\n"


def test_reader_failure_is_one_line_and_exit_1(monkeypatch, capsys):
    import atlas.storage_read

    def refuse(*_):
        raise OSError("no route")

    monkeypatch.setattr(atlas.storage_read, "connect", refuse)
    assert load_reader().main(["db-schema.py", "/x/database.toml"]) == 1
    assert capsys.readouterr().err == "db-schema.py: OSError: no route\n"
    assert load_reader().main(["db-schema.py"]) == 2


def test_only_migrate_only_runs_db_migrate():
    """A full run never migrates: db-migrate is called once, in migrate_db, which only
    migrate_main calls."""
    text = setup.SCRIPT.read_text()
    assert text.count('bin/atlas" db-migrate') == 1
    body = setup.block(text, "migrate_db()")
    assert 'bin/atlas" db-migrate' in body
    callers = [line for line in text.splitlines() if line.strip() == "migrate_db"]
    assert callers == ["\tmigrate_db"]
    assert "\tmigrate_db\n" in setup.block(text, "migrate_main()")
