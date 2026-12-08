"""PAUSE-ASK-1: the login test a network's pause ask shows, for information only.

When login_pause raises a new ask, it runs the network's login test once (netpause.login_test:
netpause.LOGIN_REQUESTS requests through its pulse config and credentials, the test
`atlas daily resume-network` trusts) in a thread (asyncio.to_thread), for at most TIMEOUT
seconds, so it never blocks the orchestrator's event loop (the scheduler never starts the job
again while it runs). The result decides nothing: no network is paused or kept by it. The ask's
data hold it (`login`, with its time) and its message says it: "Login test now: passed, 5 of 5
answered, 0 refused.", or "Login test at HH:MM UTC: ..." once the ask is updated later (the test
is not run again; "5 Dec 09:14 UTC" when not today, moment). An ask reopened after a hand
acknowledgment runs it again, once, and says "Login test now" (ASK-EVIDENCE-2). The network's
pulse fleet entry is found by its provider and product (netpause.fleet_product). A test that
cannot run says why ("could not run: ..."): our own errors (netpause.PauseError, UserError) by
their message, any other by its type only, so no address or credential reaches Slack.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

from .. import netpause, proxy_login
from ..errors import UserError

TIMEOUT = 60  # seconds


async def login_test(root: Path, provider: str, product: str, now: datetime) -> dict:
    """The login test of the network `provider` with `product` (its pulse fleet entry:
    netpause.fleet_product) under the manager `root`, at `now`: its verdict and counts, or
    {"error": why it could not run}, with `at`."""
    return {"at": now.isoformat()} | await _run(root, provider, product)


def _test(places: netpause.Places, provider: str, product: str) -> dict:
    return netpause.login_test(places, netpause.fleet_product(places, provider, product)[0])


async def _run(root: Path, provider: str, product: str) -> dict:
    try:
        summary = await asyncio.wait_for(
            asyncio.to_thread(_test, netpause.Places(root), provider, product), TIMEOUT
        )
    except TimeoutError:
        return {"error": f"no result within {TIMEOUT} s"}
    except UserError as error:
        return {"error": str(error)}
    except Exception as error:  # any other failure: reported in the ask, which posts regardless
        return {"error": type(error).__name__}
    return counts(summary)


def counts(summary: dict) -> dict:
    """A login test's summary as the ask keeps it: verdict (passed, refused or mixed),
    completed, successes, refused (at login) and payment (HTTP 402)."""
    completed = summary.get("completed") or 0
    refused = (summary.get("errors") or {}).get(proxy_login.ERROR) or 0
    if netpause.passed(summary):
        verdict = "passed"
    else:
        verdict = "refused" if proxy_login.refused(refused, completed) else "mixed"
    found = {"verdict": verdict, "completed": completed, "successes": summary.get("successes") or 0}
    return found | {
        "refused": refused,
        "payment": proxy_login.payments(summary.get("status_codes")),
    }


def moment(at: datetime | str, now: datetime) -> str:
    """ASK-EVIDENCE-2: "HH:MM UTC" when `at` is on the UTC day of `now`, else "5 Dec 09:14 UTC",
    so evidence days old never reads as today's."""
    at = (datetime.fromisoformat(at) if isinstance(at, str) else at).astimezone(UTC)
    return (
        f"{at:%H:%M} UTC"
        if at.date() == now.astimezone(UTC).date()
        else f"{at.day} {at:%b %H:%M} UTC"
    )


def words(login: dict | None, now: datetime, new: bool) -> str:
    """The ask's sentence for its login test (empty for an ask raised without one); `new`: the
    test ran now (a new or reopened ask), else it is dated (moment)."""
    if not login:
        return ""
    when = "now" if new else f"at {moment(login['at'], now)}"
    if "error" in login:
        return f" Login test {when}: could not run: {login['error']}."
    text = f"{login['verdict']}, {login['successes']} of {login['completed']} answered"
    text += f", {login['refused']} refused"
    if login.get("payment"):
        text += f" ({login['payment']} for payment, HTTP 402)"
    return f" Login test {when}: {text}."
