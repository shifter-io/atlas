"""WEBSHARE-502-AUTH-1: the pulse evaluator's digest line for a network whose gateway's own
authentication service fails.

A gateway may answer a 502 saying its authentication service failed (outcome.GATEWAY_AUTH:
webshare's X-Webshare-Reason internal_error_auth_queue_full, _circuit_breaker_open, ...; its
grammar's [testing] gateway_auth). That is the network failing for its customers: counted
against it as a proxy error, judged by detect and the evaluator like any failure (never a "no
exit" answer), and published through its outages. This module only names it: a window in which
such answers are at least SHARE of a network's pulse requests, and at least MIN of them, raises
one info alert gateway_auth_failures per network and hour (a new row each hour), which the alert
router sends to the daily digest (scripts/server-alerts.sh DIGEST_INFO_KINDS,
scripts/server-alerts/policy.txt): never a page, never a pause (PAUSE-ASK-1), never a change to
the window's judgement. The network's first window with requests under the threshold
acknowledges its open ones.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import psycopg

from ..outcome import GATEWAY_AUTH
from .events import raise_alert
from .pulse_login import CLEAR_SQL

KIND = "gateway_auth_failures"
SHARE = 0.1  # of the network's pulse requests in the window
MIN = 20  # such answers at least: a stray one in a thin window says nothing
# The network's name and the first window of its open alerts.
FACTS_SQL = (
    "SELECT p.provider||'/'||p.name AS network,"
    "(SELECT min(a.data->>'since') FROM alerts a WHERE a.kind=%(kind)s "
    "AND a.acknowledged_at IS NULL AND a.data->>'product_id'=%(key)s) AS since "
    "FROM products p WHERE p.product_id=%(product)s"
)
MESSAGE = (
    "{network}: {share:.0%} of its pulse requests ({count} of {requests}) in the window from "
    "{start:%Y-%m-%d %H:%M} UTC were its gateway's own authentication service failing (HTTP "
    "502), since {since:%Y-%m-%d %H:%M} UTC. The network's failure, counted against it like any "
    "gateway failure (its outages show it). Information only: nothing is paused."
)


def failing(stats: dict[str, Any]) -> bool:
    """Whether a network's window (pulse.window_stats) had at least MIN answers of its gateway's
    failing authentication service, and at least SHARE of its requests."""
    count = int(stats.get(GATEWAY_AUTH) or 0)
    return count >= MIN and count >= SHARE * stats["requests"]


async def judge(
    conn: psycopg.AsyncConnection, start: datetime, product: int, stats: dict[str, Any]
) -> None:
    """Raise the network's digest line for a failing window; acknowledge its open ones after a
    window with requests that is not. A window without requests changes nothing."""
    if not stats["requests"]:
        return
    if not failing(stats):
        await conn.execute(CLEAR_SQL, (KIND, str(product)))
        return
    params = {"kind": KIND, "key": str(product), "product": product}
    facts = await (await conn.execute(FACTS_SQL, params)).fetchone()
    earlier = facts["since"]
    since = min(datetime.fromisoformat(earlier), start) if earlier else start
    count, requests = int(stats[GATEWAY_AUTH]), stats["requests"]
    message = MESSAGE.format(
        network=facts["network"],
        share=count / requests,
        count=count,
        requests=requests,
        start=start,
        since=since,
    )
    await raise_alert(
        conn,
        KIND,
        message,
        severity="info",
        dedupe_key=f"{KIND}:{product}:{start:%Y%m%dT%H}",
        data={
            "product_id": product,
            "network": facts["network"],
            "share": round(count / requests, 4),
            GATEWAY_AUTH: count,
            "requests": requests,
            "since": since.isoformat(),
            "window_start": start.isoformat(),
        },
    )
