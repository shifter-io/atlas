"""VERIFY-HOUR-1 (2/2): the hour's read-only cloud checks, after daily.verify's database ones.

- droplets: the daily test's workers (WORKER_TAG) and the pulse nodes (PULSE_TAG) up now, listed
  by tag (DigitalOcean.list_tag, a GET); a pulse node created more than ORPHAN ago (an hour plus
  30 minutes) outlived its hour, a worker more than WORKER_ORPHAN ago (a country test runs until
  it is finished: its hour's safety stop and grace, daily.overtime, plus 30 minutes; the net for
  a live run that overruns) or of a run whose process is dead DEAD_AFTER past its hour's end
  (daily.dead_runs.dead_sids, DEAD-RUN-SWEEP-1): an orphan. The orphans' estimated cost per hour
  (the sizes' list prices, GET /v2/sizes) is in the check's text. Nothing is ever deleted.
- archive: with archive.enabled and raw.spool_dir set (the raw_upload job's switches), every
  network that stored a non-browser run in the hour needs its raw files in Spaces under the
  hour or the next one (archive.rawhours: a run is spooled when it is imported, which can be in
  the next hour). A network without them is not due yet until ARCHIVE_DUE after the hour's end,
  when the next hour has been uploaded too. archive.spaces_file resolves under MANAGER_ROOT, the
  orchestrator's working directory, as the DigitalOcean token does.

A cloud that cannot be read fails its check with the error's type, never the report.

MONITOR-1 (#1094): `watch` gives the Slack alerts (`atlas daily droplets`) the same orphan checks
now, plus the count of both tags' droplets against CAP, near the account's droplet limit.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from datetime import datetime, timedelta
from pathlib import Path

from ..archive.rawhours import PART, listing
from ..archive.spaces import Spaces
from ..campaign.collector import MANAGER_ROOT
from ..campaign.contracts import PULSE_TAG, WORKER_TAG, with_legacy
from ..legacy_names import current
from ..orchestrator.control import read_setting
from ..storage import connect
from . import overtime
from .verify import HOUR, SETTLE, Check, Hour, Report, listed, total

ORPHAN = HOUR + SETTLE
WORKER_ORPHAN = overtime.SAFETY + overtime.STOP_GRACE + SETTLE  # a live run's longest life
DEAD_AFTER = timedelta(minutes=15)  # a dead run's workers page this long after its hour's end
ARCHIVE_DUE = HOUR + timedelta(minutes=15)  # the next hour's end, its settle and one upload run
TAGS = (WORKER_TAG, PULSE_TAG)
CAP = 250  # more droplets up than this is near the account's droplet limit (MONITOR-1)
NETWORKS_SQL = (
    "SELECT DISTINCT p.provider FROM test_runs t JOIN scope_stats s USING(scope_id) "
    "JOIN products p USING(product_id) LEFT JOIN test_batches b USING(batch_id) "
    "WHERE t.started_at>=%s AND t.started_at<%s AND b.kind IS DISTINCT FROM 'browser' ORDER BY 1"
)


async def _list_tags(cloud) -> tuple[list, dict[str, float]]:
    """Both tags' droplets and the sizes' hourly prices."""
    try:
        # A droplet tagged before the rename (legacy_names) counts under its current tag.
        tags = with_legacy(list(TAGS))
        return [d for tag in tags for d in await cloud.list_tag(tag)], await _prices(cloud)
    finally:
        await cloud.close()


async def _prices(cloud) -> dict[str, float]:
    """Each size's hourly list price; {} when they cannot be read (the text then has no cost)."""
    try:
        sizes = (await cloud.request("GET", "/v2/sizes", params={"per_page": 200}))["sizes"]
        return {size["slug"]: float(size["price_hourly"]) for size in sizes}
    except Exception:  # boundary: the check still runs, only without the cost
        return {}


def _orphan(droplet, tag: str, now: datetime, dead: Collection[str]) -> bool:
    """Older than its tag's limit, or a worker of a dead run (its name's short id)."""
    if now - droplet.created_at > (WORKER_ORPHAN if tag == WORKER_TAG else ORPHAN):
        return True
    parts = current(droplet.name).split("-")
    return tag == WORKER_TAG and len(parts) > 2 and parts[1] in dead


def _cost(orphans: list, prices: dict[str, float]) -> str:
    if not orphans or any(d.size not in prices for d in orphans):
        return ""
    return f" (about {sum(prices[d.size] for d in orphans):.2f} USD per hour)"


def _tag_checks(found: list, now: datetime, dead=frozenset(), prices=None) -> list[Check]:
    """Each tag's droplets up now and its orphans, with their cost per hour when known."""
    checks = []
    for tag in TAGS:
        mine = [d for d in found if tag in map(current, d.tags)]
        orphans = sorted((d for d in mine if _orphan(d, tag, now, dead)), key=lambda d: d.name)
        names = [d.name for d in orphans]
        detail = f"{len(mine)} up, {len(orphans)} orphans" + _cost(orphans, prices or {})
        checks.append(Check("droplets", tag, not orphans, detail + listed(names)))
    return checks


def droplets(cloud, hour: Hour) -> list[Check]:
    """Each tag's droplets up now and its orphans, then the total."""
    try:
        found, prices = asyncio.run(_list_tags(cloud))
    except Exception as error:  # boundary: an unreadable cloud fails the check, not the report
        return total("droplets", [], f"not listed ({type(error).__name__})", False)
    checks = _tag_checks(found, hour.now, prices=prices)
    return total("droplets", checks, f"{len(found)} up now (read only)")


def watch(cloud, now: datetime, cap: int = CAP, dead: Collection[str] = ()) -> list[Check]:
    """MONITOR-1: each tag's orphans (`dead`: the short ids of dead runs), then both tags'
    droplets up against `cap`. A cloud that cannot be read is one failed check, subject `list`."""
    try:
        found, prices = asyncio.run(_list_tags(cloud))
    except Exception as error:  # boundary: the alert says what failed, the script goes on
        return [Check("droplets", "list", False, f"not listed ({type(error).__name__})")]
    detail = f"{len(found)} up" + ("" if len(found) <= cap else f", more than {cap}")
    checks = _tag_checks(found, now, frozenset(dead), prices)
    return checks + [Check("droplets", "count", len(found) <= cap, detail)]


def _archived(spaces: Spaces, hour: Hour) -> set[str]:
    keys = listing(spaces, hour.start) + listing(spaces, hour.end)
    return {PART.fullmatch(key.rsplit("/", 1)[1])["network"] for key in keys}


def archive(database_file: Path, hour: Hour, spaces=Spaces.from_file) -> list[Check]:
    """The hour's raw files in Spaces per network that stored runs; off unless uploaded."""
    with connect(database_file) as conn:
        conn.read_only = True
        if not (read_setting(conn, "archive.enabled") and read_setting(conn, "raw.spool_dir")):
            return total("archive", [], "off (archive.enabled or raw.spool_dir is off)", None)
        spaces_file = read_setting(conn, "archive.spaces_file")
        networks = [row[0] for row in conn.execute(NETWORKS_SQL, (hour.start, hour.end))]
    try:
        found = _archived(spaces(MANAGER_ROOT / spaces_file), hour)
    except Exception as error:  # boundary: an unreadable bucket fails the check, not the report
        return total("archive", [], f"not listed ({type(error).__name__})", False)
    due = hour.now >= hour.end + ARCHIVE_DUE
    checks = [
        Check("archive", n, True, "raw files in Spaces")
        if n in found
        else Check("archive", n, False if due else None, "no raw files in Spaces")
        for n in networks
    ]
    stored = sum(n in found for n in networks)
    return total("archive", checks, f"{stored} of {len(networks)} networks' raw files in Spaces")


def with_cloud(found: Report, database_file: Path, hour: Hour, token_file: Path) -> Report:
    """The report with the droplet and archive checks after the database ones."""
    from ..campaign.do_api import DigitalOcean, file_token

    cloud = DigitalOcean(file_token(token_file))
    extra = droplets(cloud, hour) + archive(database_file, hour)
    return Report(found.hour, found.checks + tuple(extra))
