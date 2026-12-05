"""The orchestrator process (orchestrator/app.py): what `serve` hands to aiohttp, the scheduler an
app starts and stops with itself, the pool it closes when it made it, and the orchestrator
command without a database file."""

import asyncio
import logging
import ssl
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from helpers import client_ca, self_signed

from atlas.cli import main
from atlas.orchestrator import app as app_module
from atlas.orchestrator.api import (
    ADMIN_PORT_KEY,
    BROWSER_TLS_KEY,
    CREDENTIALS_KEY,
    DB_KEY,
    INGEST_CREDENTIALS_KEY,
)
from atlas.orchestrator.app import SCHEDULER_KEY, Listeners, build_app, serve
from atlas.orchestrator.job_table import QUIET_JOBS

pytest_plugins = ["test_storage"]


@pytest.fixture
def credentials(tmp_path):
    """A database file that is read, never connected to: serving (until_signal) is stubbed."""
    path = tmp_path / "database.toml"
    path.write_text(
        '[postgres]\nhost = "127.0.0.1"\nport = "5432"\ndbname = "d"\nuser = "u"\npassword = "p"\n'
    )
    path.chmod(0o600)
    return str(path)


@pytest.fixture
def run_app(monkeypatch):
    calls = []

    async def served(app, sites, backlog=None):
        calls.append((app, sites))

    monkeypatch.setattr(app_module, "until_signal", served)
    # The import threads' cap reads the role's limit; this database file is never connected to.
    monkeypatch.setattr(app_module, "capped_ingest_threads", lambda app, wanted: wanted)
    psycopg_log = logging.getLogger("psycopg")
    level = psycopg_log.level
    psycopg_log.setLevel(logging.DEBUG)
    yield calls
    psycopg_log.setLevel(level)


def test_serve_hands_the_app_address_and_tls_to_aiohttp(
    tmp_path, credentials, run_app, monkeypatch
):
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    cert, key = self_signed(tmp_path, "orchestrator")
    serve(credentials, Listeners("::1", 8443), dev=True, tls=(str(cert), str(key)))
    ((app, sites),) = run_app
    assert isinstance(app, web.Application) and BROWSER_TLS_KEY not in app
    assert app[CREDENTIALS_KEY] == credentials and "census_plan" in app[SCHEDULER_KEY].tasks
    assert INGEST_CREDENTIALS_KEY not in app  # uploads keep the run-time login
    (host, port, context), admin = sites
    assert (host, port) == ("::1", 8443)
    assert admin == ("127.0.0.1", 8446, context) and app[ADMIN_PORT_KEY] == 8446
    assert isinstance(context, ssl.SSLContext) and context.verify_mode == ssl.CERT_NONE
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    # Statement logs stay out even in dev.
    assert logging.getLogger("psycopg").level == logging.INFO


def test_serve_outside_dev_with_a_password_answers_plain_http(credentials, run_app, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    serve(credentials, Listeners("0.0.0.0", 8080))
    ((_, sites),) = run_app
    assert sites == [("0.0.0.0", 8080, None), ("127.0.0.1", 8083, None)]


def test_the_admin_listener_is_loopback_unless_asked(credentials, run_app, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    serve(credentials, Listeners("0.0.0.0", 9443, admin=("0.0.0.0", 9446)))
    ((app, sites),) = run_app
    assert sites[-1] == ("0.0.0.0", 9446, None) and app[ADMIN_PORT_KEY] == 9446
    with pytest.raises(ValueError, match="--dev refuses to bind 0.0.0.0"):
        serve(credentials, Listeners(admin=("0.0.0.0", None)), dev=True)
    with pytest.raises(ValueError, match="must differ"):
        serve(credentials, Listeners(port=8443, admin=("127.0.0.1", 8443)))
    assert len(run_app) == 1


def test_the_orchestrator_command_passes_the_admin_listener(monkeypatch):
    served = []
    monkeypatch.setattr(app_module, "serve", lambda *args, **kw: served.append(args))
    assert main(["orchestrator", "--database-file", "db.toml", "--admin-port", "9446"]) == 0
    assert main(["orchestrator", "--database-file", "db.toml", "--admin-host", "0.0.0.0"]) == 0
    assert [args[1].admin for args in served] == [("127.0.0.1", 9446), ("0.0.0.0", None)]


def test_serve_gives_the_uploads_the_ingest_login_and_the_jobs_the_run_time_one(
    credentials, run_app, monkeypatch
):
    """SEC-INGEST-ROLE-1: --ingest-database-file, or $ATLAS_INGEST_DATABASE_FILE, reaches serve;
    the uploads ingest with it, the pool and the jobs keep --database-file."""
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    ingest = Path(credentials).with_name("ingest.toml")
    ingest.write_text(Path(credentials).read_text().replace('"u"', '"ingest"'))
    ingest.chmod(0o600)
    serve(credentials, Listeners("0.0.0.0", 8080), ingest_file=str(ingest))
    ((app, _),) = run_app
    assert app[INGEST_CREDENTIALS_KEY] == str(ingest)
    assert app[CREDENTIALS_KEY] == app[DB_KEY].credentials_file == credentials
    served = []
    monkeypatch.setattr(app_module, "serve", lambda *args, **kw: served.append(kw["ingest_file"]))
    assert main(["orchestrator", "--database-file", "db.toml"]) == 0
    monkeypatch.setenv("ATLAS_INGEST_DATABASE_FILE", "env.toml")
    command = ["orchestrator", "--database-file", "db.toml"]
    assert main(command) == 0
    assert main([*command, "--ingest-database-file", "flag.toml"]) == 0
    assert served == [None, "env.toml", "flag.toml"]


def test_serve_refuses_tls_with_half_a_pair_before_aiohttp(credentials, run_app):
    with pytest.raises(ValueError, match="go together"):
        serve(credentials, dev=True, tls=("cert.pem", None))
    with pytest.raises(ValueError, match="--browser-port needs --tls-cert and --tls-key"):
        serve(credentials, Listeners(browser=(8444, "ca.pem")), dev=True)
    assert run_app == []


def test_serve_adds_the_browser_port_with_client_certificates(
    tmp_path, credentials, run_app, monkeypatch
):
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    cert, key = self_signed(tmp_path, "orchestrator")
    ca, _ = client_ca(tmp_path, "browser")
    tls = (str(cert), str(key))
    serve(credentials, Listeners(port=8443, browser=(8444, str(ca))), dev=True, tls=tls)
    ((app, sites),) = run_app
    (_, node_port, node_tls), (host, port, browser), admin = sites
    assert admin == ("127.0.0.1", 8446, node_tls)
    assert (node_port, node_tls.verify_mode) == (8443, ssl.CERT_NONE)
    assert (host, port, browser.verify_mode) == ("127.0.0.1", 8444, ssl.CERT_REQUIRED)
    assert app[BROWSER_TLS_KEY] is browser and browser.minimum_version == ssl.TLSVersion.TLSv1_2
    assert [c["subject"] for c in browser.get_ca_certs()] == [((("commonName", "browser-ca"),),)]


async def test_the_app_starts_its_scheduler_and_closes_the_pool_it_made(database):
    app = build_app(database, admin_credential=None)
    client = TestClient(TestServer(app))
    await client.start_server()
    scheduler = app[SCHEDULER_KEY]
    try:
        for _ in range(50):
            if all(task.next_at for task in scheduler.tasks.values()):
                break
            await asyncio.sleep(0.01)
        assert scheduler._runner is not None and not scheduler._runner.done()
        assert all(task.next_at for task in scheduler.tasks.values())
        async with app[DB_KEY].connection() as conn:
            pass
        assert not conn.closed
    finally:
        await client.close()
    # Cleanup stopped the clock and closed the pool's idle connection.
    assert scheduler._runner is None
    assert conn.closed


def test_the_quiet_jobs_are_kept_out_of_the_hour_start_in_their_order(credentials):
    """HOURSTART-QUIET-1: the background jobs are quiet, raw_upload and reap first; the upload
    path's own jobs and the calculation never are."""
    tasks = build_app(credentials, with_scheduler=False)[SCHEDULER_KEY].tasks
    quiet = sorted((t for t in tasks.values() if t.quiet is not None), key=lambda t: t.quiet)
    assert [t.name for t in quiet] == list(QUIET_JOBS)
    assert QUIET_JOBS[:2] == ("raw_upload", "reap")
    for name in ("calculate", "offline", "pulse_evaluate", "results_watch", "census_plan"):
        assert tasks[name].quiet is None


def test_the_orchestrator_command_needs_a_database_file(monkeypatch, capsys):
    monkeypatch.delenv("ATLAS_DATABASE_FILE", raising=False)
    served = []
    monkeypatch.setattr(app_module, "serve", lambda *args, **kw: served.append(args))
    assert main(["orchestrator", "--dev"]) == 2
    # Refused before serving; the CLI names only the error's type.
    assert served == []
    assert "Command failed (ValueError)" in capsys.readouterr().err
