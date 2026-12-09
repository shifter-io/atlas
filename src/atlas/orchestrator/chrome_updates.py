"""The browser minis' automatic Chrome update, on the manager (CHROME-AUTO-UPDATE-1;
browser/chrome_auto.py, docs/browser.html, Keeping Chrome current).

Two node API routes, behind node_auth like every /v1/ route (a host's network token). No table
of their own: a host's reports are its alerts rows.

- POST /v1/chrome-update: one report of the host's job, one alert:
  - `updated`: browser_chrome_updated (info), which the daily digest lists (server-alerts.sh,
    DIGEST_INFO_KINDS; db_restart acknowledges it after an hour);
  - `failed`: browser_chrome_update_failed (major), which pages at once. It names the step: a
    failed `check` after a swap, or `update` (3 failed tries in a row that changed nothing).
    It also gives the restore's result and, once the mini stopped, the marker to remove;
  - `restored`: browser_chrome_restored (major), which pages at once.
  Each key carries the version, so no report overwrites another of the same host.
- GET /v1/chrome-canary?host=<h>: the canary's Chrome, as its own reports left it: the version
  of its newest `updated` or `restored` report, since that report, and whether a run of a
  CURRENT_CHROME target ended done on that host since (`counted`). A canary with no report
  (updated by hand) gives no version, so no other host follows it;
  browser_chrome_outdated stays the backstop.
"""

from __future__ import annotations

from typing import Any

import psycopg
from aiohttp import web

from ..browser.chrome_current import FULL_VERSION
from ..targets import registry
from .api import DB_KEY, NODE_KEY, _body, _error
from .events import raise_alert
from .sqlrows import _row

UPDATED = "browser_chrome_updated"
FAILED = "browser_chrome_update_failed"
RESTORED = "browser_chrome_restored"
STEPS = ("check", "update")
TEXT_CHARS = 400

LATEST = (
    "SELECT data->>'to' AS version,last_at FROM alerts WHERE kind=ANY(%s) AND data->>'host'=%s "
    "ORDER BY last_at DESC,alert_id DESC LIMIT 1"
)
COUNTED = (
    "SELECT EXISTS(SELECT 1 FROM batch_runs br JOIN test_batches b USING(batch_id) "
    "JOIN nodes n USING(node_id) WHERE n.host=%s AND b.kind='browser' AND b.target_id=ANY(%s) "
    "AND br.status='done' AND br.started_at>%s) AS counted"
)


def current_chrome_targets() -> list[str]:
    """The targets that run only on the current Stable major (CURRENT_CHROME, amazon_pdp)."""
    return [t.id for t in registry.all() if getattr(t, "CURRENT_CHROME", False)]


def _version(value: Any, name: str) -> str:
    if not isinstance(value, str) or not FULL_VERSION.fullmatch(value):
        raise ValueError(f"{name} must be a full Chrome version")
    return value


def _text(body: dict[str, Any], name: str) -> str:
    value = body.get(name, "")
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value[:TEXT_CHARS]


def checked(body: dict[str, Any]) -> dict[str, Any]:
    """The report's fields (ValueError for a malformed one); `from` may be unknown (None)."""
    event = body.get("event")
    if event not in ("updated", "failed", "restored"):
        raise ValueError("event must be updated, failed or restored")
    old = None if body.get("from") is None else _version(body["from"], "from")
    report = {"event": event, "from": old, "to": _version(body.get("to"), "to")}
    if event == "restored":
        return report | {"check": _text(body, "check")}
    if event == "updated":
        return report
    failures, stopped = body.get("failures"), body.get("stopped")
    if body.get("step") not in STEPS or type(failures) is not int or failures < 1:
        raise ValueError("a failure needs its step and a failures count")
    if type(stopped) is not bool:
        raise ValueError("stopped must be true or false")
    texts = {name: _text(body, name) for name in ("reason", "restore", "marker")}
    return report | texts | {"step": body["step"], "failures": failures, "stopped": stopped}


def alert(host: str, report: dict[str, Any]) -> tuple[str, str, str, str]:
    """(kind, severity, dedupe key, message) of a checked report."""
    old, new = report["from"] or "none", report["to"]
    if report["event"] == "updated":
        text = f"{host}: Chrome {old} updated to {new}; its launch check passed"
        return UPDATED, "info", f"{UPDATED}:{host}:{new}", text
    if report["event"] == "restored":
        text = f"{host}: Chrome {old} failed its launch check; Chrome {new} restored"
        text += f" ({report['check']})"
        return RESTORED, "major", f"{RESTORED}:{host}:{new}", text
    step, count = report["step"], report["failures"]
    text = f"{host}: the automatic Chrome update from {old} to {new} failed at its {step}"
    text += f" ({report['reason']}); restore: {report['restore']}"
    if step == "update":
        text += f"; nothing changed, {count} tries in a row"
    if report["stopped"]:
        text += (
            f"; {count} failed launch checks in a row: this mini updates Chrome no more until "
            f"a person removes {report['marker']}"
        )
    return FAILED, "major", f"{FAILED}:{host}:{new}:{step}:{count}", text


async def canary_state(conn: psycopg.AsyncConnection, host: str) -> dict[str, Any]:
    """The canary's version, since when, and whether a CURRENT_CHROME run was done on it."""
    latest = await _row(conn, LATEST, ([UPDATED, RESTORED], host))
    if latest is None or latest["version"] is None:
        return {"version": None, "since": None, "counted": False}
    since = latest["last_at"]
    found = await _row(conn, COUNTED, (host, current_chrome_targets(), since))
    counted = bool(found and found["counted"])
    return {"version": latest["version"], "since": since.isoformat(), "counted": counted}


async def report(request: web.Request) -> web.Response:
    node = request[NODE_KEY]
    if not node.get("host"):
        raise _error(web.HTTPBadRequest, "only a browser host reports Chrome updates")
    try:
        fields = checked(await _body(request))
    except ValueError as exc:
        raise _error(web.HTTPBadRequest, str(exc)) from None
    kind, severity, key, message = alert(node["host"], fields)
    data = fields | {"host": node["host"]}
    async with request.app[DB_KEY].transaction() as conn:
        await raise_alert(conn, kind, message, severity=severity, dedupe_key=key, data=data)
    return web.json_response({"ok": True})


async def canary(request: web.Request) -> web.Response:
    host = request.query.get("host", "")
    if not host or len(host) > 64:
        raise _error(web.HTTPBadRequest, "host is required")
    async with request.app[DB_KEY].connection() as conn:
        return web.json_response(await canary_state(conn, host))


def add_routes(app: web.Application) -> None:
    app.router.add_post("/v1/chrome-update", report)
    app.router.add_get("/v1/chrome-canary", canary)
