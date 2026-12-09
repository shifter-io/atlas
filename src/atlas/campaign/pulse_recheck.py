"""PULSE-TEARDOWN-3 (1): a pulse fleet pass checks Dev Resources again once its droplets are up.

On 2026-12-09 one droplet of the 11:00 hour (1 of 128 proxy-cheap droplets since the evening
before) was assigned to Dev Resources and verified there while still `new`; once active it was
in the default project Atlas, and its removal was refused. So after a pass has armed its nodes,
one fresh read of Dev Resources covers every droplet of the pass that reached SSH-ready (so
active): one read per pass, nothing waits on the arming. A droplet missing is read again after
scope.RECHECK_SECONDS, then assigned again through the create's own client
(scope.reassign_own); one still not confirmed carries the ledger mark, so its removal takes the
own-unassigned path. One line per repair. A failed check costs nothing but its lines: the
removal can still recover such a droplet from Atlas (scope._recover).
"""

from __future__ import annotations

import logging

from . import scope

LOG = logging.getLogger(__name__)


def _up(fleet, records) -> dict:
    """The pass's droplets of this client's create that reached SSH-ready, by id."""
    created = fleet.cloud.created_ids
    return {
        r.droplet_id: r
        for r in records
        if r.droplet_id in created and r.ssh_ready_at and r.assign_failed_at is None
    }


async def _missing(fleet, ids: set[str]) -> set[str]:
    """The ids Dev Resources does not list, read again RECHECK_SECONDS after a miss."""
    project_id = fleet.scope.project_id
    missing = ids - await fleet.cloud.project_droplet_ids(project_id)
    if missing:
        await fleet.clock.sleep(scope.RECHECK_SECONDS)
        missing -= await fleet.cloud.project_droplet_ids(project_id)
    return missing


async def check(fleet, records) -> None:
    """Check the pass's armed-or-tried `records` (pulse_fleet.Fleet) once, repair, save."""
    up = _up(fleet, records)
    if not up:
        return
    try:
        missing = await _missing(fleet, set(up))
    except Exception as error:  # boundary: the removal's recovery still covers these droplets
        LOG.warning("pulse project check after active not done: %s", type(error).__name__)
        return
    for rid in sorted(missing):  # one at a time: a droplet refused never holds up another
        how = await _repair(fleet, rid)
        LOG.warning("pulse droplet %s %s not in Dev Resources once active: %s",
                    rid, up[rid].name, how)  # fmt: skip
    if missing:
        fleet.save()


async def _repair(fleet, rid: str) -> str:
    """scope.reassign_own for one droplet; what came of it, for its line."""
    by_id = {r.droplet_id: r for r in fleet.records.values() if r.droplet_id}
    retry = scope.Retry(sleep=fleet.clock.sleep, save=fleet.save)
    audit = fleet.root / "audit.jsonl"
    try:
        failed = await scope.reassign_own(fleet.cloud, fleet.scope, [rid], by_id, audit, retry)
    except Exception as error:  # boundary: the removal's recovery still covers this droplet
        return f"not repaired ({type(error).__name__})"
    return "not confirmed, marked for removal" if failed else "assigned again"
