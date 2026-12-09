"""What a node's heartbeat reports besides its metrics (MINI-DISK-1; docs/browser.html, Disk
budget).

A browser host that dropped undelivered bundles to stay within its disk budget
(browser/spool.py) sends `outbox_dropped` ({bundles, bytes, oldest_slot, newest_slot}) once,
with its network's next heartbeat. The orchestrator opens, or bumps, one minor alert per node,
`browser_outbox_dropped`: those runs' measurements are lost (the reaper already failed their
runs). A node without the field changes nothing, and an older orchestrator ignores the field;
a malformed report is ignored, never a failed heartbeat.

A browser host whose Chrome updater has ticked (browser/chrome_auto.py, CHROME-AUTO-UPDATE-2)
sends that tick's UTC time as `chrome_update_tick` with every heartbeat. A tick more than
STALE_AFTER old opens browser_chrome_updater_stale (info, one per host, shared by its networks'
nodes; the daily digest lists it, never a page); the first heartbeat with a fresh tick
acknowledges it. A host without the field (the job not installed, an older node) gets none.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from .events import raise_alert

KIND = "browser_outbox_dropped"
SLOT_CHARS = 40
STALE = "browser_chrome_updater_stale"
STALE_AFTER = timedelta(hours=24)
ACK_SQL = "UPDATE alerts SET acknowledged_at=now() WHERE dedupe_key=%s AND acknowledged_at IS NULL"


def outbox_dropped(body: dict[str, Any]) -> dict[str, Any] | None:
    """The heartbeat's well-formed `outbox_dropped` report, else None."""
    report = body.get("outbox_dropped")
    if not isinstance(report, dict):
        return None
    bundles, size = report.get("bundles"), report.get("bytes")
    slots = (report.get("oldest_slot"), report.get("newest_slot"))
    if type(bundles) is not int or bundles < 1 or type(size) is not int or size < 0:
        return None
    if not all(isinstance(slot, str) and len(slot) <= SLOT_CHARS for slot in slots):
        return None
    return {"bundles": bundles, "bytes": size, "oldest_slot": slots[0], "newest_slot": slots[1]}


async def alert_dropped(conn: psycopg.AsyncConnection, node: dict, report: dict) -> None:
    """One minor alert per node, its message and data the latest report's."""
    who = node.get("host") or f"node {node['node_id']}"
    message = (
        f"{who} ({node['provider']}/{node['product']}) dropped {report['bundles']} undelivered "
        f"run bundles ({report['bytes'] / 1e6:.1f} MB, slots {report['oldest_slot']} to "
        f"{report['newest_slot']}) to stay within its disk budget: their measurements are lost"
    )
    data = report | {"node_id": node["node_id"]}
    await raise_alert(conn, KIND, message, dedupe_key=f"{KIND}:{node['node_id']}", data=data)


def chrome_update_tick(body: dict[str, Any]) -> datetime | None:
    """The heartbeat's `chrome_update_tick` as an aware time, else None (absent or malformed)."""
    value = body.get("chrome_update_tick")
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        tick = datetime.fromisoformat(value)
    except ValueError:
        return None
    return tick if tick.tzinfo is not None else None


async def updater_tick(
    conn: psycopg.AsyncConnection, node: dict, tick: datetime, now: datetime | None = None
) -> None:
    """The host's Chrome updater stale alert opened (once per stale tick, not per heartbeat) or,
    at a fresh tick, acknowledged."""
    now = now or datetime.now(UTC)
    host = node.get("host") or f"node {node['node_id']}"
    key, seen = f"{STALE}:{host}", tick.isoformat()
    if now - tick <= STALE_AFTER:
        await conn.execute(ACK_SQL, (key,))
        return
    already = await conn.execute(
        "SELECT 1 FROM alerts WHERE dedupe_key=%s AND acknowledged_at IS NULL "
        "AND data->>'last_tick'=%s",
        (key, seen),
    )
    if await already.fetchone() is not None:
        return
    hours = int((now - tick).total_seconds() // 3600)
    message = (
        f"{host}: the Chrome updater has not ticked for {hours} h (last tick {seen}); check it "
        "with sudo launchctl kickstart -k system/io.atlas.chrome-update and its log "
        "(docs/browser.html, Keeping Chrome current)"
    )
    data = {"host": host, "last_tick": seen, "node_id": node["node_id"]}
    await raise_alert(conn, STALE, message, severity="info", dedupe_key=key, data=data)
