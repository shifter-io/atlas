"""What a node's heartbeat reports besides its metrics (MINI-DISK-1; docs/browser.html, Disk
budget).

A browser host that dropped undelivered bundles to stay within its disk budget
(browser/spool.py) sends `outbox_dropped` ({bundles, bytes, oldest_slot, newest_slot}) once,
with its network's next heartbeat. The orchestrator opens, or bumps, one minor alert per node,
`browser_outbox_dropped`: those runs' measurements are lost (the reaper already failed their
runs). A node without the field changes nothing, and an older orchestrator ignores the field;
a malformed report is ignored, never a failed heartbeat.
"""

from __future__ import annotations

from typing import Any

import psycopg

from .events import raise_alert

KIND = "browser_outbox_dropped"
SLOT_CHARS = 40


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
