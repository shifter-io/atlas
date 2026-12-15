"""PULSE-REFUSED-SKIP-1: a pulse or census upload mostly refused for our account is not imported.

On 9 Dec 2026 a network's account ran out of traffic and its gateway refused every pulse (407)
for hours; each refused hour was stored as a measurement at about 0% success, so the network
counted against itself until a hand correction. Our account's refusal is ours, not the
network's (owner, 8 Dec 2026: no network is paused, keep trying), so, as the daily import does
(daily/ingest.py), an upload whose summary was mostly refused at login or for the account
(proxy_login.summary_refused: 401, 402, 407, the 403 forbidden host) is:

- not imported (no test_runs row, buckets, geography buckets, enrichment or IP counters), and
  takes no import slot (api._upload); its raw file is still spooled (ARCHIVE-1);
- its run failed with "account refused: <refused> of <requests> (<reason>)" (the reason
  proxy_login.FORBIDDEN_TAG when refused for the IP-check host, ECHO-REFUSED-1), its counters and
  refusal counts on batch_runs (refused_count, payment_count), and its start hour recorded as
  not measured (nodework_finish.refuse_run), so the pulse evaluator (pulse.window_stats)
  still sees the refusal and raises proxy_login_refused and the pause ask, and a window held
  through the refusal (STANDING-FREEZE-1) lifts once the network is measured again;
- answered 200 {"ok": true, "ingested": false, "status": "failed", "reason": "account_refused"},
  also on a retry, so the node does not retry it.

A run refused below proxy_login.MOSTLY is imported as before.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from aiohttp import web

from .. import proxy_login
from . import nodework
from .db import Database
from .login_pause import PAYMENT_REASON
from .login_pause import REASON as LOGIN_REASON

log = logging.getLogger(__name__)

ERROR = "account refused"  # the failed run's error starts so
REASON = "account_refused"  # the node's answer
KINDS = ("census", "pulse")


def refused(run: dict[str, Any], summary: dict) -> bool:
    """Whether a census or pulse run's upload (its checked summary) is not imported."""
    return run["kind"] in KINDS and proxy_login.summary_refused(summary)


def _answer(status: str | None) -> web.Response:
    body = {"ok": True, "ingested": False, "status": status or "missing", "reason": REASON}
    return web.json_response(body)


def answered(run: dict[str, Any]) -> web.Response | None:
    """The reply to an upload for a run that takes no data now; None when it does."""
    if run["status"] in ("killed", "skipped"):
        # An operator stopped it: the node discards the data.
        return web.json_response({"ok": True, "ingested": False, "status": run["status"]})
    if run["status"] in ("done", "failed") and run["run_key"] is not None:
        # A retry after a lost response.
        return web.json_response(
            {"ok": True, "ingested": True, "status": run["status"], "run_key": run["run_key"]}
        )
    if run["status"] == "failed" and (run.get("error") or "").startswith(ERROR):
        return _answer(run["status"])  # a refused upload's retry after a lost response
    if run["status"] not in ("running", "uploading"):
        body = json.dumps({"error": f"run is {run['status']}"})
        raise web.HTTPConflict(text=body, content_type="application/json")
    return None


def failure(summary: dict) -> str:
    """The refused run's error: "account refused: <refused> of <requests> (<reason>)", the
    reason proxy_login.FORBIDDEN_TAG when refused for the IP-check host (the pulse evaluator
    names the host by it, pulse.WINDOW_STATS_SQL), else payment required or login refused."""
    count = int((summary.get("errors") or {}).get(proxy_login.ERROR) or 0)
    statuses = summary.get("status_codes")
    reason = PAYMENT_REASON if proxy_login.payment(proxy_login.payments(statuses), count) else None
    if proxy_login.forbidden(proxy_login.forbiddens(statuses), count, proxy_login.logins(statuses)):
        reason = proxy_login.FORBIDDEN_TAG
    return f"{ERROR}: {count} of {summary.get('completed')} ({reason or LOGIN_REASON})"


async def finish(db: Database, node: dict, run: dict[str, Any], summary: dict) -> web.Response:
    """Fail the refused upload's run (nodework_finish.refuse_run), log it and answer the node."""
    error = failure(summary)
    log.info(
        "%s upload of batch %s (%s) not imported: %s",
        run["kind"],
        run["batch_id"],
        node["provider"],
        error,
    )
    return _answer(await nodework.refuse_run(db, node, run["batch_id"], summary, error))
