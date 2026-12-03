"""NODE-FAULT-2: a browser host run whose every try failed to launch or import its browser is
the node's fault: reported failed (`node_fault: browser launch ...`), never uploaded, so it is
never judged or counted for the network; any other try still counts as before."""

from __future__ import annotations

import pytest
from aiohttp.test_utils import TestServer
from browser_node_cases import (
    SHIFTER,
    TOKENS,
    Fleet,
    Orchestrator,
    browser_work,
    host_view,
    log_lines,
    make_state,
    serve_until,
)

from atlas.browser import run as run_module
from atlas.browser.driver import UserAgentRefused
from atlas.browser.node import BrowserHost, RunTiming
from atlas.browser.transport import LaunchFailed, NullRecorder

ALL_FAILED = "node_fault: browser launch failed on all 3 tries (importerror 3)"


async def serve(tmp_path, monkeypatch, launch, done):
    """Serve one amazon_pdp run (3 tries) of SHIFTER on `launch` until done(fake)."""
    monkeypatch.setattr(run_module, "DEADLINE_MARGIN_S", -600)  # always time for the run
    state = make_state(tmp_path)
    fake = Orchestrator({TOKENS[SHIFTER]: [browser_work(1, "amazon_pdp")]})
    server = TestServer(fake.app)
    await server.start_server()
    host = BrowserHost(
        host_view(state),
        state,
        str(server.make_url("")),
        launch=launch,
        poll_interval=0.02,
        heartbeat_interval=0.05,
    )
    try:
        await serve_until(host, fake, lambda: done(fake))
    finally:
        await server.close()
    return state, host, fake


def no_upload(state, host, fake) -> None:
    assert fake.results == {} and host.outbox.pending() == []
    assert not any((state / "runs").glob("*/*"))  # the run's directory went too
    assert all(agent.node_faults == {} for agent in host.agents)


async def test_a_browser_that_never_imports_fails_the_run_on_our_side(tmp_path, monkeypatch):
    async def launch():
        raise ImportError("cannot import name 'IndexedZstdFile'")

    state, host, fake = await serve(tmp_path, monkeypatch, launch, lambda f: f.failed)
    assert fake.failed == {1: (TOKENS[SHIFTER], ALL_FAILED)}
    no_upload(state, host, fake)
    # The host's own run line still shows the tries, all failed.
    (line,) = [line for line in log_lines(state) if line["kind"] == "run"]
    assert line["tries_done"] == 3 and line["ok"] == 0


async def test_an_import_error_inside_every_try_is_the_nodes_fault(tmp_path, monkeypatch):
    fleet = Fleet()
    fleet.script.error = ImportError("cannot import name 'x'")
    state, host, fake = await serve(tmp_path, monkeypatch, fleet.launch, lambda f: f.failed)
    assert fake.failed == {1: (TOKENS[SHIFTER], ALL_FAILED)}
    no_upload(state, host, fake)


async def test_a_blocked_run_still_counts_against_the_network(tmp_path, monkeypatch):
    fleet = Fleet()
    fleet.script.status = 403
    _, _, fake = await serve(tmp_path, monkeypatch, fleet.launch, lambda f: f.results)
    assert fake.failed == {}
    summary = fake.results[1][1]
    assert summary["completed"] == 3 and summary["successes"] == 0
    assert "browser_error" not in summary["errors"]


async def test_one_launch_that_got_through_keeps_the_run(tmp_path, monkeypatch):
    fleet, launches = Fleet(), []

    async def launch():
        launches.append(1)
        if len(launches) == 1:
            raise OSError("the browser did not start")
        return await fleet.launch()

    _, _, fake = await serve(tmp_path, monkeypatch, launch, lambda f: f.results)
    assert fake.failed == {}
    # The failed launch is the network's browser_error as before; only a run of them all is not.
    assert fake.results[1][1]["errors"]["browser_error"] == 1


async def test_a_refused_user_agent_at_launch_is_not_wrapped(tmp_path):
    state = make_state(tmp_path)

    async def refuse():
        raise UserAgentRefused("the user agent does not match the engine")

    async def broken():
        raise RuntimeError("playwright driver exited")

    host = BrowserHost(host_view(state), state, "http://orchestrator.invalid", launch=refuse)
    with pytest.raises(UserAgentRefused):
        await host._launch_one("camoufox")
    host._launch = {"camoufox": broken}
    with pytest.raises(LaunchFailed) as caught:
        await host._launch_one("camoufox")
    assert isinstance(caught.value.__cause__, RuntimeError)
    host.log.close()


def record(error: str | None) -> dict:
    timings = {"navigate": None, "settle": None, "queue": None, "total": 1}
    return {"timings_ms": timings, "error": error}


def test_run_timing_names_a_node_fault_only_when_every_try_was_one(monkeypatch):
    timing = RunTiming(NullRecorder())
    assert timing.node_fault() is None  # no try at all: a deadline, not a fault
    for _ in range(2):
        timing.try_done(record("browser_error"), None)
    timing.node_faults["importerror"] += 1
    assert timing.node_fault() is None  # one try ended another way
    timing.node_faults["launchfailed"] += 1
    expected = "node_fault: browser launch failed on all 2 tries (importerror 1, launchfailed 1)"
    assert timing.node_fault() == expected
    monkeypatch.setattr(run_module, "ERROR_CHARS", 30)
    assert timing.node_fault() == expected[:30]
