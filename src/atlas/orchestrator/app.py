"""The orchestrator process: node API, scheduler and the admin JSON API in one app.

The admin routes (admin/routes.py, /admin/api) bring their own Basic-auth middleware for their
path prefix, as node_auth only guards /v1/. ADMIN_USER / ADMIN_PASSWORD come from the
environment; without a password the admin answers only over loopback in --dev, and `serve`
refuses to start outside --dev. With a certificate and key, `serve` answers HTTPS only (the
manager's one node API port, MANAGER-ORCH-1). With a browser port and a client CA as well,
the same app also listens there for the browser hosts (BROWSER-MTLS-1): HTTPS that requires a
client certificate of that CA, the node API only (api.node_auth), and with a revocation list
(SEC-MINI-KEYS-1, --client-crl) it refuses a certificate the list revokes. The admin API has a
listener of its own (SEC-MANAGER-1): `Listeners.admin` (host, port), loopback and the node port
+ 3 by default, with the node port's TLS; the node and browser ports answer 404 for it.

UPLOAD-PEAK-2: with ATLAS_INGEST_THREADS set (staging measures 48 before production), the
uploads' imports run on an executor of their own with that many threads, fewer when the import
login's role has a connection limit that they and the pool would pass; unset, they stay on
asyncio's default executor, as before. Every port listens with a queue of ATLAS_LISTEN_BACKLOG
connections (unset: 128, aiohttp's default, as before; staging measures 1024); the kernel's
net.core.somaxconn caps it, and both are logged at start. Both are read at start from the
environment, so turning them on is a systemd drop-in and a restart, never a unit re-render.

HOURSTART-QUIET-1: a client's hang-up is one log line (hangups.py), not a traceback, and the
default and import executors' threads carry OS names, `aio-N` and `ingest-N` (threadnames.py).

LOOP-WATCH-1: while serving, a watchdog thread reports event-loop stalls (loopwatch.py).

SWITCH-INTERVAL-1: ATLAS_SWITCH_INTERVAL (seconds, 0.0002 to 0.005) sets Python's GIL switch
interval at start, an experiment against the event-loop convoy: a CPU-bound pool thread holds
the GIL for up to the interval (5 ms by default) each time the loop thread gives it up on a
socket call. A value outside the range is refused in the log and the default kept; unset, the
default as before. It is a systemd drop-in and a restart, like the settings above.

PROC-OFFLOAD-1: while serving with a DB-IP file, the pulse uploads re-enrich in a process pool of
ATLAS_UPLOAD_CPU_WORKERS workers (cpu_pool.py), read at start like the import threads; 0 turns
the pool off and they re-enrich on a thread as before (CPU-POOL-OFF-1). LOOP-IO-1: with the pool
and ATLAS_UPLOAD_PREP_POOL=1 (default 0, off), each census and pulse upload is prepared
(extracted, checked, re-enriched) in one of its tasks; one that runs out of the worker's memory
is prepared on threads instead (PREP-POOL-OOM-1). POOL-DATA-MAX-1: each worker's memory
cap is ATLAS_UPLOAD_CPU_DATA_MAX MiB (512 to 2048, default 1024), and the start keeps N x cap +
3.5 GiB within the unit's MemoryMax (its cgroup's, else 12 GiB), lowering N with a warning.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import ssl
import sys
from dataclasses import dataclass
from pathlib import Path

import psycopg
from aiohttp import web

from ..enrichment import SharedEnricher
from ..node_tls import CRL_BEGIN
from ..providers.dbconnect import connect_options
from . import cpu_pool, hangups, pulse_enrich, results_watch
from .admin import routes as admin
from .admission import Admission
from .api import (
    ADMIN_PORT_KEY,
    ADMISSION_KEY,
    BROWSER_TLS_KEY,
    CREDENTIALS_KEY,
    DB_KEY,
    INGEST_CREDENTIALS_KEY,
    INGEST_EXECUTOR_KEY,
    add_routes,
    node_auth,
)
from .api import sizes as upload_sizes
from .db import Database
from .job_table import QUIET_JOBS
from .jobs import register_jobs
from .loopwatch import LoopWatch
from .memory import GAUGE_KEY, MemoryGauge
from .scheduler import Scheduler
from .threadnames import ingest_executor, name_default_executor

log = logging.getLogger(__name__)

SCHEDULER_KEY: web.AppKey[Scheduler] = web.AppKey("scheduler", Scheduler)
LOOPBACK = ("127.0.0.1", "localhost", "::1")
ADMIN_PORT_OFFSET = 3  # the admin port when none is given: 8443 gives 8446, 9443 gives 9446
THREADS_ENV = "ATLAS_INGEST_THREADS"  # unset: imports on asyncio's default executor
LISTEN_BACKLOG, BACKLOG_ENV = 128, "ATLAS_LISTEN_BACKLOG"  # aiohttp's own default
SWITCH_ENV, SWITCH_RANGE = "ATLAS_SWITCH_INTERVAL", (0.0002, 0.005)  # seconds; unset: Python's
SOMAXCONN = Path("/proc/sys/net/core/somaxconn")
ROLE_LIMIT = "SELECT rolconnlimit FROM pg_roles WHERE rolname=current_user"


def build_app(
    credentials_file: str,
    *,
    dev: bool = False,
    with_scheduler: bool = True,
    methodology: str | Path | None = None,
    db: Database | None = None,
    admin_credential: str | None | bool = True,
) -> web.Application:
    """Wire the process. With `with_scheduler`, the jobs start when the app starts.

    `admin_credential` is the admin's `user:password`; True (the default) reads ADMIN_USER and
    ADMIN_PASSWORD from the environment, None means no password.
    """
    app = web.Application(middlewares=[node_auth])
    database = db or Database(credentials_file)
    app[DB_KEY] = database
    app[CREDENTIALS_KEY] = str(credentials_file)
    app[ADMISSION_KEY] = Admission()
    enricher = pulse_enrich.configured()  # $DBIP_MMDB, for the pulse uploads
    if enricher is not None:
        app[pulse_enrich.ENRICHER_KEY] = enricher
    scheduler = Scheduler(database)
    register_jobs(
        scheduler, database, str(credentials_file), Path(methodology) if methodology else None
    )
    app[SCHEDULER_KEY] = scheduler
    app[GAUGE_KEY] = _gauge(database, scheduler, enricher)
    scheduler.quiet(*QUIET_JOBS)
    add_routes(app)
    hangups.setup(app)
    admin.setup(
        app,
        dev=dev,
        credential=admin.credentials_from_env()
        if admin_credential is True
        else admin_credential or None,
        scheduler=scheduler,
    )

    async def startup(_: web.Application) -> None:
        if with_scheduler:
            await scheduler.fail_leftovers()
            scheduler.start()
        log.info("orchestrator ready%s", " (dev)" if dev else "")

    async def cleanup(_: web.Application) -> None:
        await scheduler.stop()
        if INGEST_EXECUTOR_KEY in app:
            app[INGEST_EXECUTOR_KEY].shutdown(wait=False, cancel_futures=True)
        if enricher is not None:
            enricher.close()
        if db is None:
            await database.close()

    app.on_startup.append(startup)
    app.on_cleanup.append(cleanup)
    return app


def _gauge(
    database: Database, scheduler: Scheduler, enricher: SharedEnricher | None
) -> MemoryGauge:
    """The process's memory gauge and its job `memory`, every 5 minutes (ORCH-MEM-1)."""
    gauge = MemoryGauge([database.sizes, scheduler.sizes, upload_sizes])
    if enricher is not None:
        gauge.sources.append(lambda: {"dbip_lookups_cached": enricher.cached()})

    async def memory_job() -> dict:
        return await gauge.check(database)

    scheduler.add("memory", memory_job, every_s=300)
    return gauge


def use_ingest_login(app: web.Application, ingest_file: str | None) -> None:
    """Uploads ingest with `ingest_file`'s login, one that may only add run data
    (SEC-INGEST-ROLE-1); the jobs and everything else keep the app's database file, as do the
    uploads when it is None. A file that cannot be read stops the start, not the first upload."""
    if ingest_file:
        connect_options(ingest_file)
        app[INGEST_CREDENTIALS_KEY] = str(ingest_file)


def use_ingest_threads(app: web.Application, threads: int) -> None:
    """The uploads' imports run on `threads` threads of their own (replacing any executor set
    before, which has started none yet)."""
    previous = app.get(INGEST_EXECUTOR_KEY)
    app[INGEST_EXECUTOR_KEY] = ingest_executor(threads)
    if previous is not None:
        previous.shutdown(wait=False)


def use_upload_cpu_pool(app: web.Application) -> None:
    """With a DB-IP file, the pulse uploads re-enrich in ATLAS_UPLOAD_CPU_WORKERS processes
    (unset: cpu_pool.default_workers()) from the app's start to its cleanup (PROC-OFFLOAD-1);
    0 starts no pool, so they re-enrich on a thread as before it (CPU-POOL-OFF-1). The memory
    rule (POOL-DATA-MAX-1) lowers N, with a warning, to what fits the unit's MemoryMax; when
    not one worker fits, no pool starts, as with 0."""
    enricher = app.get(pulse_enrich.ENRICHER_KEY)
    if enricher is None:
        return
    value = os.environ.get(cpu_pool.WORKERS_ENV, "").strip()
    if value.isdigit() and int(value) == 0:
        log.info("upload CPU pool off (%s=0)", cpu_pool.WORKERS_ENV)
        return
    wanted = env_number(cpu_pool.WORKERS_ENV, None) or cpu_pool.default_workers()
    cap = cpu_pool.data_max()
    workers = cpu_pool.allowed_workers(wanted, cap)
    if not workers:
        log.warning("upload CPU pool off: not one worker fits the memory rule")
        return
    cpu_pool.use_cpu_pool(app, workers, enricher.path, prep_pool(), cap)


def prep_pool() -> bool:
    """ATLAS_UPLOAD_PREP_POOL: 1 prepares each upload in the CPU pool (LOOP-IO-1), 0 (the
    default, unset) keeps the re-enrichment alone there; anything else is refused at start."""
    value = os.environ.get(cpu_pool.PREP_ENV, "").strip() or "0"
    if value not in ("0", "1"):
        raise ValueError(f"{cpu_pool.PREP_ENV} must be 0 or 1")
    return value == "1"


def ingest_threads(wanted: int, role_limit: int | None, pool: int) -> int:
    """wanted, or fewer so the import threads and the pool's connections stay within the import
    login's role connection limit (None or -1: none); at least 1."""
    if role_limit is None or role_limit < 0:
        return wanted
    return max(1, min(wanted, role_limit - pool))


def capped_ingest_threads(app: web.Application, wanted: int) -> int:
    """ingest_threads for the import login's role, read now; wanted when the database cannot
    be reached (the uploads answer 503 until it can)."""
    from ..storage import connect

    login = app.get(INGEST_CREDENTIALS_KEY, app[CREDENTIALS_KEY])
    try:
        with connect(login) as conn:
            (role_limit,) = conn.execute(ROLE_LIMIT).fetchone()
    except psycopg.Error as exc:
        log.warning("import threads: the role's connection limit is unknown (%s)", exc)
        return wanted
    threads = ingest_threads(wanted, role_limit, app[DB_KEY].size)
    if threads < wanted:
        log.warning(
            "import threads: %d, not %d: the role's connection limit is %d, the pool's %d",
            threads,
            wanted,
            role_limit,
            app[DB_KEY].size,
        )
    log.info("import threads: %d", threads)
    return threads


def env_number(name: str, default: int | None) -> int | None:
    """A whole number of at least 1 from the environment, else default."""
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    if not value.isdigit() or int(value) < 1:
        raise ValueError(f"{name} must be a whole number of at least 1")
    return int(value)


def use_switch_interval() -> float:
    """Python's GIL switch interval from SWITCH_ENV when set and within SWITCH_RANGE; a value
    outside it, or not a number, is refused with an error line and the interval kept. Logs and
    returns the interval in effect, read back from Python."""
    value = os.environ.get(SWITCH_ENV, "").strip()
    source = "Python's default"
    if value:
        low, high = SWITCH_RANGE
        try:
            seconds = float(value)
        except ValueError:
            seconds = float("nan")
        if low <= seconds <= high:  # nan and inf fail here too
            sys.setswitchinterval(seconds)
            source = SWITCH_ENV
        else:
            log.error(
                "%s=%s refused: must be %s to %s seconds; keeping %s s",
                SWITCH_ENV,
                value,
                low,
                high,
                sys.getswitchinterval(),
            )
    log.info("GIL switch interval: %s s (%s)", sys.getswitchinterval(), source)
    return sys.getswitchinterval()


def somaxconn() -> int | None:
    """The kernel's cap on a listen queue (Linux); None where it cannot be read."""
    try:
        return int(SOMAXCONN.read_text())
    except (OSError, ValueError):
        return None


def server_tls(
    cert: str | None, key: str | None, client_ca: str | None = None, client_crl: str | None = None
) -> ssl.SSLContext | None:
    """The HTTPS context for a certificate and its key (TLS 1.2 or later); None for neither.
    With `client_ca`, the handshake requires a client certificate signed by that CA alone; with
    `client_crl` as well, one its CA's list does not revoke."""
    if not cert and not key:
        return None
    if not (cert and key):
        raise ValueError("--tls-cert and --tls-key go together")
    if client_crl and not client_ca:
        raise ValueError("--client-crl needs --client-ca")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)  # no public CA can vouch for a client
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    if client_ca:
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(cafile=client_ca)
    if client_crl and _has_crl(client_crl):
        context.load_verify_locations(cafile=client_crl)  # loads the PEM's lists too
        context.verify_flags |= ssl.VERIFY_CRL_CHECK_LEAF
    return context


def _has_crl(path: str) -> bool:
    """Whether the PEM file `path` holds a revocation list. It must exist; it is empty only
    while hosts of a retired CA without one are still switching (then nothing is checked), and
    with a list, a client CA without a list of its own there is refused. Anything else in it
    (another file given by mistake) is refused, never taken as "no list"."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        raise ValueError("--client-crl cannot be read") from None
    if data.strip() and CRL_BEGIN not in data:
        raise ValueError("--client-crl holds no revocation list (an empty file checks nothing)")
    return CRL_BEGIN in data


Site = tuple[str, int, ssl.SSLContext | None]


async def start_sites(
    app: web.Application, sites: list[Site], backlog: int = LISTEN_BACKLOG
) -> web.AppRunner:
    """Start serving `app` on every (host, port, TLS context), each with a listen queue of
    `backlog` connections; the caller cleans the runner up."""
    kernel = somaxconn()
    effective = backlog if kernel is None else min(backlog, kernel)
    log.info("listen backlog %d (net.core.somaxconn %s): %d", backlog, kernel, effective)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        for host, port, context in sites:
            site = web.TCPSite(runner, host, port, ssl_context=context, backlog=backlog)
            await site.start()
    except BaseException:
        await runner.cleanup()
        raise
    return runner


async def until_signal(
    app: web.Application, sites: list[Site], backlog: int = LISTEN_BACKLOG
) -> None:
    """Serve until SIGINT or SIGTERM, then stop the sites and run the app's cleanup. The loop's
    default executor is set first, before anything ran on it (threadnames.py); the loop watch
    runs from then until the cleanup is done."""
    name_default_executor()
    running = getattr(app.get(SCHEDULER_KEY), "running", ())
    watch = LoopWatch(running, lambda: results_watch.WATCH.open)
    watch.start()
    stop, loop = asyncio.Event(), asyncio.get_running_loop()
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        runner = await start_sites(app, sites, backlog)
        try:
            await stop.wait()
        finally:
            await runner.cleanup()
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(sig)
    finally:
        watch.stop()


Browser = tuple[int | None, str | None]
Admin = tuple[str, int | None]


@dataclass(frozen=True)
class Listeners:
    """Where `serve` listens: the node API's host and port, the browser port (port, client CA)
    if any, and the admin API's (host, port), port None being the node port + 3. `client_crl`
    is the browser port's revocation list file."""

    host: str = "127.0.0.1"
    port: int = 8080
    browser: Browser | None = None
    admin: Admin = ("127.0.0.1", None)
    client_crl: str | None = None


def listen(app: web.Application, node: Site, browser: Site | None, admin: Site) -> list[Site]:
    """The sites to serve: the node port, the browser port if any, and the admin port, each
    marked on the app so node_auth knows which listener a request came in on."""
    ports = [node[1], admin[1]] + ([browser[1]] if browser else [])
    if len(set(ports)) != len(ports):
        raise ValueError("the node, browser and admin ports must differ")
    app[ADMIN_PORT_KEY] = admin[1]
    if browser is None:
        return [node, admin]
    if browser[2] is not None:
        app[BROWSER_TLS_KEY] = browser[2]
    return [node, browser, admin]


def browser_tls(
    tls: tuple[str | None, str | None], browser: Browser | None, client_crl: str | None = None
) -> ssl.SSLContext | None:
    """The browser port's context (the server's certificate, client certificates of the CA not
    in `client_crl`); None without a browser port (port, client CA), refused with half of one."""
    port, client_ca = browser or (None, None)
    if port is None and not client_ca:
        if client_crl:
            raise ValueError("--client-crl needs --browser-port and --client-ca")
        return None
    if port is None or not client_ca:
        raise ValueError("--browser-port and --client-ca go together")
    if not (tls[0] and tls[1]):
        raise ValueError("--browser-port needs --tls-cert and --tls-key")
    return server_tls(*tls, client_ca=client_ca, client_crl=client_crl)


def serve(
    credentials_file: str,
    at: Listeners | None = None,
    *,
    dev: bool = False,
    methodology: str | Path | None = None,
    tls: tuple[str | None, str | None] = (None, None),
    ingest_file: str | None = None,
) -> None:
    """Run until SIGINT or SIGTERM on the listeners `at`. --dev logs verbosely and refuses to
    bind beyond loopback; `tls` (certificate, key) serves HTTPS on every port; `ingest_file`
    is use_ingest_login's."""
    at = at or Listeners()
    host, port, browser = at.host, at.port, at.browser
    context, browser_context = server_tls(*tls), browser_tls(tls, browser, at.client_crl)
    admin_host, admin_port = at.admin
    admin_site = (admin_host, admin_port or port + ADMIN_PORT_OFFSET, context)
    for bound in (host, admin_site[0]):
        if dev and bound not in LOOPBACK:
            raise ValueError(f"--dev refuses to bind {bound}")
    if not dev and admin.credentials_from_env() is None:
        raise ValueError(
            "ADMIN_PASSWORD is required outside --dev: an unprotected admin is the easiest "
            "hole to open by accident"
        )
    logging.basicConfig(
        level=logging.DEBUG if dev else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # psycopg logs every statement at DEBUG; keep it quiet even in dev.
    logging.getLogger("psycopg").setLevel(logging.INFO)
    use_switch_interval()
    threads = env_number(THREADS_ENV, None)
    backlog = env_number(BACKLOG_ENV, LISTEN_BACKLOG)
    app = build_app(credentials_file, dev=dev, methodology=methodology)
    use_ingest_login(app, ingest_file)
    if threads is not None:
        use_ingest_threads(app, capped_ingest_threads(app, threads))
    else:
        log.info("import threads: asyncio's default executor (%s unset)", THREADS_ENV)
    use_upload_cpu_pool(app)
    browser_site = None
    if browser and browser[0] is not None and browser_context:
        browser_site = (host, browser[0], browser_context)
    sites = listen(app, (host, port, context), browser_site, admin_site)
    asyncio.run(until_signal(app, sites, backlog=backlog))
