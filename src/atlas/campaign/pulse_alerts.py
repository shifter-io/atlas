"""PULSE-STATE-1: the pulse hour's manager alerts, one short line per real problem.

Each is a major row of the orchestrator's `alerts` table, one per kind and hour, which the server
alerts post to Slack as one line (scripts/server-alerts.sh check_alerts). `daily pulse-hour`
exits 3 only for an hour that opened one of them, so its unit's own failure needs no message
(the pulse unit counts exit 3 as a success: SuccessExitStatus=3). An hour whose results only wait
for the manager to store them is done and opens none.

- pulse_hour_failed: no droplet created (every create failed, `fleet.json` or the cap refused
  the hour), or the orchestrator opened no pulse (`pulse.on_demand` off);
- pulse_cells_lost: cells with no droplet of their network left to run their countries;
- pulse_runs_open: one per network and region with pulses still not run or not uploaded at the
  run limit (a node lost mid-run), in the wording the orchestrator accepted (RUNS_OPEN); with
  more than SHOWN of them one line for all (RUNS_WIDE), so a wide loss pages once, not up to
  144 times;
- pulse_teardown_failed and pulse_leftover: droplets not verified gone, or a finished hour's
  droplets still up (pulse_ondemand);
- PULSE-TEARDOWN-3: pulse_teardown_refused (digest), the hour's droplets the ownership guard
  refused, each with the project it is in; the next leftover sweep tries again through the full
  guard and only a second refusal pages (pulse_teardown_failed, subject `sweep`).
  pulse_assign_recovered (digest): droplets the guard moved back from our project Atlas into
  Dev Resources and removed.
"""

from __future__ import annotations

from datetime import datetime

from ..orchestrator.events import raise_alert
from ..regions import REGION_CITIES

SHOWN = 10  # the nodes or cells one message names; the rest are counted
RUNS_WIDE = (
    "{title}: {runs} of {count} networks and regions were not measured this hour (a gap in "
    "their data, not counted as down): {nodes}. Once: nothing to do. Every hour: tell the operator."
)
RUNS_OPEN = (
    "{title}: {runs} of {network} in {place} {verb} not measured this hour (a gap in its data, "
    "not counted as down). Once: nothing to do. Every hour: tell the operator."
)


async def alert(db, hour: datetime, kind: str, message: str, data: dict, severity="major"):
    """An alert, major unless told, one per kind and hour (Slack takes the major rows); a
    `subject` in `data` makes it one per kind, hour and subject."""
    subject = f":{data['subject']}" if "subject" in data else ""
    async with db.transaction() as conn:
        await raise_alert(
            conn,
            kind,
            message,
            severity=severity,
            dedupe_key=f"{kind}:{hour:%Y%m%dT%H}{subject}",
            data={"hour": hour.isoformat()} | data,
        )


def title(hour: datetime) -> str:
    return f"pulse hour {hour:%Y-%m-%d %H}:00 UTC"


def plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def names(items: list[str], sep: str = ", ") -> str:
    """At most SHOWN names, then how many more."""
    shown = sep.join(items[:SHOWN])
    return shown + (f" and {len(items) - SHOWN} more" if len(items) > SHOWN else "")


async def hour_failed(db, hour: datetime, cause: str, data: dict) -> None:
    await alert(db, hour, "pulse_hour_failed", f"{title(hour)}: {cause}", data)


async def hour_alerts(db, hour: datetime, cells: int, outcome: dict) -> None:
    """The alerts of an hour that ran: none created, none opened, cells lost, runs still open."""
    if cells and not outcome["created"]:
        causes = ", ".join(f"{k} ({n})" for k, n in outcome["create_failed"].items())
        cause = f"0 of {cells} droplets created: {causes or 'not_created'}"
        await hour_failed(db, hour, cause, {"create_failed": outcome["create_failed"]})
        return
    if "skipped" in outcome["opened"]:
        await hour_failed(db, hour, f"no pulse opened: {outcome['opened']['skipped']}", {})
    if outcome["lost"]:
        lost = outcome["lost"]
        message = f"{title(hour)}: {plural(len(lost), 'cell')} lost: {names(lost)}"
        await alert(db, hour, "pulse_cells_lost", message, {"cells": lost})
    nodes = outcome["open_nodes"]  # none unless runs are still open
    if len(nodes) > SHOWN:  # a wide loss is one line, not a page per network and region
        await runs_open_wide(db, hour, nodes)
        return
    for node, count in nodes.items():
        await runs_open(db, hour, node, count)


async def runs_open(db, hour: datetime, node: str, count: int) -> None:
    """One line for a network and region whose pulses were not measured by the run limit."""
    network, region = node.split("/", 1)
    city = REGION_CITIES.get(region)
    place = f"{city} ({region})" if city else region
    runs = plural(count, "country pulse")
    verb = "was" if count == 1 else "were"
    message = RUNS_OPEN.format(
        title=title(hour), runs=runs, network=network, place=place, verb=verb
    )
    await alert(db, hour, "pulse_runs_open", message, {"subject": node, "runs": count})


async def runs_open_wide(db, hour: datetime, nodes: dict[str, int]) -> None:
    """One line for more than SHOWN networks and regions not measured by the run limit."""
    runs = plural(sum(nodes.values()), "country pulse")
    listed = names(list(nodes))
    message = RUNS_WIDE.format(title=title(hour), runs=runs, count=len(nodes), nodes=listed)
    await alert(db, hour, "pulse_runs_open", message, {"subject": "wide", "nodes": nodes})


REFUSED = "OwnershipError"  # pulse_fleet.retire_recorded's reason for a guard's refusal


def refused(items: list[dict]) -> list[dict]:
    """The removal entries the ownership guard refused (their reason names the project)."""
    return [item for item in items if (item.get("reason") or "").startswith(REFUSED)]


def _where(items: list[dict]) -> str:
    """Each refused droplet with where it is: `atlas-pulse-nyc3-x (in Atlas, not in Dev
    Resources)`, or `in none of ours`."""
    found = [item["reason"].removeprefix(REFUSED).strip() for item in items]
    where = [w.removeprefix("(").removesuffix(")") or "refused" for w in found]
    return names([f"{item['name']} ({w})" for item, w in zip(items, where, strict=True)])


async def teardown_alerts(db, hour: datetime, left: list[dict], recovered: list[dict]) -> None:
    """The hour's removal (PULSE-TEARDOWN-3): droplets not verified gone page
    (pulse_teardown_failed); those the ownership guard refused are a digest record first
    (pulse_teardown_refused): the next leftover sweep retries them through the full guard and
    pages only when it refuses them again (`sweep_alerts`). A droplet the guard recovered from
    our project Atlas is a digest record (pulse_assign_recovered)."""
    denied = refused(left)
    failed = [item for item in left if item not in denied]
    if failed:
        message = f"{len(failed)} pulse droplets of {hour:%Y-%m-%d %H}:00 UTC are not verified gone"
        await alert(db, hour, "pulse_teardown_failed", message, {"nodes": failed})
    if denied:
        message = (
            f"{title(hour)}: {plural(len(denied), 'pulse droplet')} refused by the ownership "
            f"guard: {_where(denied)}. The next leftover sweep tries again; a second refusal pages."
        )
        await alert(db, hour, "pulse_teardown_refused", message, {"nodes": denied})
    await assign_recovered(db, hour, recovered, {})


async def sweep_alerts(db, hour: datetime, swept: list[dict]) -> None:
    """The leftover sweep's retry through the full guard: a droplet refused again pages
    (pulse_teardown_failed); one recovered from Atlas is a digest record."""
    denied = refused(swept)
    if denied:
        message = (
            f"{title(hour)}: {plural(len(denied), 'pulse droplet')} of an earlier hour refused "
            f"again by the ownership guard: {_where(denied)}. They stay up until the operator "
            "checks them."
        )
        data = {"subject": "sweep", "nodes": denied}
        await alert(db, hour, "pulse_teardown_failed", message, data)
    recovered = [
        {"name": i["name"], "id": i["id"], "from": i["recovered_from"]}
        for i in swept
        if i.get("recovered_from")
    ]
    await assign_recovered(db, hour, recovered, {"subject": "sweep"})


async def assign_recovered(db, hour: datetime, recovered: list[dict], data: dict) -> None:
    """One digest record for the droplets the guard recovered from our project Atlas into Dev
    Resources and removed (scope._recover); none: no record."""
    if not recovered:
        return
    shown = names([f"{item['name']} (from {item['from']})" for item in recovered])
    message = (
        f"{title(hour)}: {plural(len(recovered), 'pulse droplet')} found outside Dev Resources, "
        f"moved back and removed: {shown}"
    )
    await alert(db, hour, "pulse_assign_recovered", message, data | {"nodes": recovered})
