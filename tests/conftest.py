"""Longest-first test order for xdist workers, and the opt-in test timeline (CI_TIMELINE=1).

Order: each xdist worker reorders its collection the same way, so that worksteal's (CI's
`--dist`) first even split (`spread`) hands every worker its share of the slow tests in
`tests/durations.json` (seconds per node id), each worker's longest first. The tests
themselves do not change; a test missing from the file counts as fast and a stale entry is
ignored. Without the file the collection order stays. Refresh the file after splitting a
slow test or adding one, from the latest green full-testing round (each tier1 shard's
`ci-timing-<shard>` artifact keeps its junit), and commit it:
    python3 scripts/ci/durations.py --from-run <run id>

Timeline: each xdist worker (or a run without xdist) appends to
`$EV/timeline-<worker>.jsonl` (the current directory without EV): the setup, call and
teardown of every test with its start and end, the spans that create or drop a scratch
database (`helpers.scratch_database`, `helpers.drop_databases`) or initialise a schema
(`storage.initialize`, `calculated.store.initialize`), and its collection (from loading this
file to the last collected test, with when its process started), and the cluster's database
count before each drop of its scratch databases. The xdist controller records
only when it started and loaded this file, combining the workers' coverage and each coverage
report (`timeline-main.jsonl`); a pytest a test starts records nothing.
`scripts/ci/timeline.py` sums it per worker. Without CI_TIMELINE nothing is recorded or wrapped.

Shared templates: the process that runs the session names the run (helpers.SHARED_RUN, which
its xdist workers inherit) and drops the templates the workers share at its end
(tests/sweep_prefix.py builds them).

Untraced collection: every xdist worker collects every test, so runs the same imports and
module-level code; only gw0 records their coverage, the others collect without a tracer (an
untraced collection takes about 60% of a traced one), and the combined coverage is the same.

Scratch databases: `helpers.drop_databases` only queues its drops, for one dropper process per
test process (tests/dropper.py), so a test's teardown never waits for a drop; each process waits
for the rest in the teardown of `wait_for_drops`, after its other session fixtures, so a failed
drop fails the run.

Wall clock: `--wall-clock-at=boundary` starts every test just before a full hour
(tests/wall_clock_at.py, docs/testing-time.md); without it nothing changes.

No coverage: a test marked `no_cover` runs without a tracer. pytest-cov's marker alone only
stops its own coverage, and in an xdist worker that hands tracing back to the coverage it
started before it, so the test stayed traced (and slower) there. Only for a test whose every
covered line and branch other tests also cover.
"""

from __future__ import annotations

import functools
import json
import os
import signal
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path

import helpers
import pytest
from wall_clock_at import pytest_addoption, wall_clock_at  # noqa: F401  (opt-in, its docstring)

from atlas.browser import asset_cache
from atlas.providers.credentials import read_credentials

# Shared test modules whose assertions report like the tests' own (pytest's introspection).
pytest.register_assert_rewrite("admin_cases", "calculated_browser_cases", "orchestrator_cases")

DURATIONS = Path(__file__).with_name("durations.json")
# The estimate for a test missing from DURATIONS.
FAST = 0.1


def chunks(count, workers):
    """The sizes of worksteal's first split of `count` tests over `workers` idle workers."""
    sizes = []
    for index in range(workers):
        sizes.append(count // (workers - index))
        count -= sizes[-1]
    return sizes


def spread(items, durations, workers):
    """`items` reordered so each of worksteal's first chunks gets an even share of the slow
    ones (the longest first, each to the least loaded chunk with room), longest first in
    its chunk, then fast tests in their collection order."""
    sizes = chunks(len(items), workers)
    load = [FAST * size for size in sizes]
    slow = [[] for _ in sizes]
    known = sorted(
        (item for item in items if item.nodeid in durations),
        key=lambda item: -durations[item.nodeid],
    )
    for item in known:
        room = [i for i, size in enumerate(sizes) if len(slow[i]) < size]
        target = min(room, key=lambda i: load[i])
        slow[target].append(item)
        load[target] += durations[item.nodeid] - FAST
    taken = {id(item) for item in known}
    fast = iter(item for item in items if id(item) not in taken)
    ordered = []
    for size, mine in zip(sizes, slow, strict=True):
        ordered += mine + [next(fast) for _ in range(size - len(mine))]
    return ordered


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    # In a worker xdist sets the dist option to "no"; the controller does not collect.
    workers = getattr(config, "workerinput", {}).get("workercount")
    if not workers or not DURATIONS.exists():
        return
    items[:] = spread(items, json.loads(DURATIONS.read_text()), workers)


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtest_call(item):
    # trylast: inside pytest-cov's own no_cover wrapper, so after its pause, before its resume.
    if not item.get_closest_marker("no_cover"):
        return (yield)
    with helpers.untraced():
        return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_collection(session):
    # Every xdist worker collects the same tests, so runs the same imports and module code: gw0
    # (the first to start) records their coverage, the others collect untraced, which is faster.
    # So a test must never patch a module's __file__: coverage names a file by it the first time
    # it traces the file's code, which in those workers can be inside that test.
    if helpers.WORKER in ("main", "gw0"):
        return (yield)
    with helpers.untraced():
        return (yield)


# The process that runs the session (the xdist controller, or pytest without xdist) names the
# run for the templates its workers share (helpers.shared_template) and drops them at its end;
# a pytest a test starts inherits the name and drops nothing. Every process waits for its own
# scratch databases' drops at its end (helpers.drop_databases queues them).
SHARED_OWNER = helpers.SHARED_RUN not in os.environ
if SHARED_OWNER:
    os.environ[helpers.SHARED_RUN] = uuid.uuid4().hex[:8]


@pytest.fixture(scope="session", autouse=True)
def wait_for_drops():
    """Wait for this process's queued drops after its last test: autouse, so set up first and
    torn down after every other session fixture (their drops are queued by then). A failed drop
    is the last test's teardown error, which an xdist worker reports; raised later, in its
    pytest_sessionfinish, xdist would lose it and the run would pass."""
    yield
    helpers.drop_queued()


@pytest.fixture(autouse=True)
def sigterm_restored():
    """This process's SIGTERM handler as before the test: a script's main() run in the test's
    process (scripts/scale/simulate.py, replay.py: a SIGTERM as Ctrl-C) left it to every later
    test, and calculate's forked workers took it (PUBLIC-CI-FORK-HANG-1)."""
    handler = signal.getsignal(signal.SIGTERM)
    yield
    if handler is not None:  # None: not set from Python
        signal.signal(signal.SIGTERM, handler)


@pytest.fixture
def run_has_time(monkeypatch):
    """A browser run's deadline 10 minutes after its slot ends, so a run started now has time
    even in a slot's last 2 minutes (docs/testing-time.md, rule 5)."""
    from atlas.browser import run as run_module

    monkeypatch.setattr(run_module, "DEADLINE_MARGIN_S", -600)


@pytest.fixture(autouse=True)
def asset_cache_reset():
    """The browser hosts' warm asset cache back to memory only after the test: a test that
    builds a BrowserHost points it at that test's state directory (asset_cache.configure)."""
    yield
    asset_cache.configure(None, asset_cache.DEFAULT_AGE_S / 3600)


@pytest.fixture(autouse=True)
def browser_disk(monkeypatch):
    """A browser host's disk below its start level (browser/spool.py, MINI-DISK-1) unless the
    test sets one, and this process's temporary folder as before the test: browser-node's
    dispatch points it at the host's state (spool.own_temp)."""
    from atlas.browser import spool

    monkeypatch.setattr(spool, "disk_usage", lambda path: (40, 100))
    for name in ("TMPDIR", spool.SYSTEM_TEMP_ENV):
        # Recorded (setenv), so undone even when the test sets one that was unset before.
        value = os.environ.get(name)
        monkeypatch.setenv(name, value or "")
        if value is None:
            monkeypatch.delenv(name)
    monkeypatch.setattr(tempfile, "tempdir", tempfile.tempdir)


@pytest.fixture(autouse=True)
def no_chrome_stable_fetch(monkeypatch):
    """No test asks Google for the current Chrome Stable (browser/chrome_current.py): a host's
    Watch reads none, so it refuses nothing unless the test sets the majors."""
    from atlas.browser import chrome_current

    monkeypatch.setattr(chrome_current, "fetch_stable_major", lambda os_name: None)
    monkeypatch.setattr(chrome_current, "fetch_answer", lambda os_name: None)


@pytest.fixture(autouse=True)
def no_upload_spread(monkeypatch):
    """No node upload waits its random hour-boundary spread (node_upload.spread_delay, up to
    20 s) unless the test sets it: a test run near an hour boundary takes no longer."""
    from atlas import node_upload

    monkeypatch.setattr(node_upload, "SPREAD_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def no_project_recheck_wait(monkeypatch):
    """The guard reads Dev Resources again for a pulse droplet it misses (scope.RECHECK_SECONDS,
    PULSE-TEARDOWN-3) at once, not 10 real seconds later; a test may record the waits."""
    from atlas.campaign import scope

    async def instant(_seconds):
        return None

    monkeypatch.setattr(scope, "sleep", instant)


@pytest.fixture(autouse=True)
def fake_cloud_clock(monkeypatch):
    """The ownership guard and the pulse ledgers read the moment the fake DigitalOcean creates
    its droplets at (campaign_fakes.CREATE_TIME, a fixed date), never the real date: a droplet
    just created there is always fresh and never older than its request (CI-DATE-1). A test about an
    old one sets `scope.utcnow` itself. Returns the two real clocks."""
    from campaign_fakes import CREATE_TIME

    from atlas.campaign import pulse_fleet, scope

    real, created = (scope.utcnow, pulse_fleet._now), datetime.fromisoformat(CREATE_TIME)
    monkeypatch.setattr(scope, "utcnow", lambda: created)
    monkeypatch.setattr(pulse_fleet, "_now", created.isoformat)
    return real


@pytest.fixture(autouse=True)
def store_in_threads(monkeypatch):
    """The parallel store's connections are threads of the test's own process (P = 1) unless a
    test asks for processes (storage_parallel's tests do): a test's monkeypatched storage
    applies, and no test waits for worker processes to start. The limits sized to the machine
    (atlas/sizing.py) are a small machine's, whatever the test server's size."""
    from atlas import sizing

    monkeypatch.setattr(sizing, "machine", lambda: sizing.Machine(cpus=2, memory=0))


@pytest.fixture(autouse=True)
def own_host_key_store(tmp_path_factory):
    """Each test pins droplet host keys (hostkeys.pin_store, SEC-SSH-PIN-1) in its own empty
    store, never in the home folder: made only when a test pins. Its own MonkeyPatch, as
    above, so a test's monkeypatch.undo() leaves it in place."""
    store = tmp_path_factory.getbasetemp() / "host-keys" / uuid.uuid4().hex
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ATLAS_HOST_KEYS", str(store))
        yield


@pytest.fixture(autouse=True)
def no_server_calculation_lock():
    """No calculation takes the server's lock file (calculated/run_lock.py): the parallel test
    workers' calculations, each of its own database, never refuse each other."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ATLAS_CALCULATE_LOCK", "")
        yield


@pytest.fixture(autouse=True)
def countries_without_verdicts_count(request):
    """The production methodology counts a network's country only while its latest daily test
    found its country_min_ips unique IPs (country_verdicts, COUNTRY-MIN-IPS-1). A test's
    fixtures store no daily test verdicts, so every country counts unless the test is marked
    `country_verdicts`, as the methodology's other minimums are relaxed for the build tests
    (lenient_policy). Its own MonkeyPatch: a test's monkeypatch.undo() leaves it in place."""
    if request.node.get_closest_marker("country_verdicts") is not None:
        yield
        return
    from atlas.calculated import policy

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(policy, "country_verdicts", lambda config: None)
        yield


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session):
    # The controller's own queue (the shared templates), or anything a run without xdist
    # queued after its last test; trylast: after pytest's own sessionfinish.
    admin = os.environ.get("PG_TEST_ADMIN_FILE")
    if SHARED_OWNER and admin:
        credentials = read_credentials(admin, "postgres")
        helpers.drop_shared_templates(credentials, os.environ[helpers.SHARED_RUN])
    helpers.drop_queued()


if helpers.TIMELINE:
    from atlas import storage
    from atlas.calculated import store

    def _timed(kind, function):
        @functools.wraps(function)
        def wrapper(*args, **kwargs):
            with helpers.timed(kind):
                return function(*args, **kwargs)

        return wrapper

    # Test modules import these names after this file runs, so they get the timed ones;
    # calculated.store bound storage.initialize on import, so its nested call is not counted.
    storage.initialize = _timed("initialize", storage.initialize)
    store.initialize = _timed("initialize", store.initialize)

    def _started():
        """When this process started (Linux: its start in clock ticks since boot), or None."""
        try:
            ticks = int(Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19])
            uptime = float(Path("/proc/uptime").read_text().split()[0])
        except (OSError, ValueError, IndexError):
            return None
        return time.time() - uptime + ticks / os.sysconf("SC_CLK_TCK")

    # When this process loaded this file: the start of its collection span; and when it started.
    LOADED = time.time()
    STARTED = _started()
    # Whether this process records its tests (the controller only its coverage spans).
    RECORDS_TESTS = False

    def pytest_configure(config):
        # The process that runs the tests records them: an xdist worker or a run without
        # xdist. The xdist controller records only combining the workers' coverage and each
        # report; a pytest started by a test (it inherits the owner) records nothing.
        global RECORDS_TESTS
        owner = os.environ.get("CI_TIMELINE_OWNER")
        if owner and owner != str(os.getpid()):
            helpers.TIMELINE = False
            return
        if hasattr(config, "workerinput") or config.getoption("dist", "no") == "no":
            RECORDS_TESTS = True
            os.environ["CI_TIMELINE_OWNER"] = str(os.getpid())
            return
        helpers.timeline_record({"kind": "controller", "start": STARTED, "stop": LOADED})
        import coverage

        for method in ("combine", "report", "xml_report", "json_report"):
            setattr(coverage.Coverage, method, _timed(method, getattr(coverage.Coverage, method)))

    def pytest_collection_finish(session):
        if RECORDS_TESTS:
            record = {"kind": "collect", "start": LOADED, "stop": time.time()}
            helpers.timeline_record(record | {"process": STARTED})

    def pytest_runtest_logreport(report):
        if not RECORDS_TESTS:
            return
        helpers.timeline_record(
            {
                "kind": report.when,
                "nodeid": report.nodeid,
                "start": report.start,
                "stop": report.stop,
                "outcome": report.outcome,
            }
        )
