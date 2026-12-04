"""RESET-EVENTS-1: a node's silence caused by our own server is not the network's incident.

When our server resets (the orchestrator restarts, its host reboots) or cannot be reached, every
node goes silent at once. Before this, the offline job then wrote a `node_offline` event (signal
-1, major, category incident) for each node that had not come back a minute later, and the next
build published them as incidents of their networks: 6 for proxy-cheap on 4 Dec 10:24-10:25Z.

Two things tell our side from a node's own outage:
- `Hearing`: when the server last began to hear nodes, kept by the offline job in memory: the
  process's start, moved to the current tick when the job's ticks stop for over `TICK_GAP` (the
  process or its event loop stood still, so no heartbeat was received). Until it has heard for
  `node.offline_seconds`, no node goes offline: the nodes get that long to come back.
- `our_side`: a node whose silence began before that moment (it fell silent while we were
  deaf), or while no other node was heard either (every node that beat around its last
  heartbeat fell silent with it: the nodes could not reach us), goes offline with its alert,
  but no tape event is written. One node silent while the others report keeps its event.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

# The offline job fires every 15 s (job_table.py): a tick over twice that late means the
# process or its loop stood still, so heartbeats were not received.
TICK_GAP = timedelta(seconds=30)


@dataclass(slots=True)
class Hearing:
    """When the server last began to hear nodes (its start, or the end of a gap in the ticks)."""

    since: datetime
    last_tick: datetime | None = None

    def tick(self, now: datetime) -> datetime:
        """Record the offline job's tick at `now`; returns `since`, moved to `now` after a gap."""
        if self.last_tick is not None and now - self.last_tick > TICK_GAP:
            self.since = now
        self.last_tick = now
        return self.since


def our_side(
    node: dict, beats: Iterable[tuple[int, datetime]], limit: timedelta, since: datetime | None
) -> bool:
    """Whether a stale node's silence is ours: it began before the server heard again
    (`since`), or no peer was heard after it. Peers are the other nodes that beat within
    `limit` before the node's last heartbeat; a peer heard over half the limit after that
    heartbeat proves the server was hearing (nodes beat every 10 s). A node with no
    heartbeat, or with no peer, is judged alone, as before."""
    beat = node["last_heartbeat"]
    if beat is None:
        return False
    if since is not None and beat < since:
        return True
    peers = [b for node_id, b in beats if node_id != node["node_id"] and b >= beat - limit]
    return bool(peers) and max(peers) <= beat + limit / 2
