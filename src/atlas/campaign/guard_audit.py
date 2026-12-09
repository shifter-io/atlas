"""The scope guard's audit file and the facts it records (moved from scope.py, which holds the
guard itself; PULSE-TEARDOWN-3 added `where` and `assign_lines`).

Nothing here deletes or assigns: these helpers write the guard's audit lines, scrub a stored
message of tokens and addresses, and read which of our projects lists a pulse droplet.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Collection, Mapping
from pathlib import Path

from ..onboarding.files import private_dir
from .contracts import PROJECT_NAME, PULSE_PROJECT_NAME

# Removed from a stored error message: tokens, IPv4 and IPv6 addresses, long opaque strings.
SECRETS = re.compile(
    r"(?i)bearer\s+\S+|\b(?:\d{1,3}\.){3}\d{1,3}\b"
    r"|\b(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4}\b|[\w-]{32,}"
)
MESSAGE_LIMIT = 300
LOG = logging.getLogger("atlas.campaign.scope")


def scrub(message: str) -> str:
    return SECRETS.sub("[removed]", message)[:MESSAGE_LIMIT]


def write(path: Path, entry: dict) -> None:
    """One audit line, appended and synced to disk, owner-only."""
    private_dir(path.parent)
    line = (json.dumps(entry, sort_keys=True, allow_nan=False) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)


async def where(cloud, droplet_id: str) -> tuple[str, str | None]:
    """Where a pulse droplet missing from Dev Resources is, on fresh reads: ("in Atlas, not in
    Dev Resources", "Atlas") when our project Atlas lists it, else ("in none of ours", None)."""
    try:
        atlas = await cloud.project_id(PROJECT_NAME)  # also by its pre-rename name
        members = await cloud.project_droplet_ids(atlas)
    except Exception as error:  # boundary: no proof it is in ours, so never recovered
        return f"its project not read ({type(error).__name__})", None
    if droplet_id not in members:
        return "in none of ours", None
    return f"in {PROJECT_NAME}, not in {PULSE_PROJECT_NAME}", PROJECT_NAME


def assign_lines(
    audit_path: Path, base: dict, ids: Collection[str], members, seen: Mapping[str, str]
) -> None:
    """One INFO line and one audit line per droplet of a pulse assignment attempt (`base`: its
    path, the POST's status and error): whether the re-read lists it (None: not read) and its
    status on the latest fresh GET (`new` or `active`). A line the disk refuses is only logged:
    the assignment it describes has already been sent."""
    for rid in ids:
        verified = None if members is None else rid in members
        status = seen.get(rid)
        LOG.info("pulse assign %s %s: POST %s, verified %s, droplet %s", base["path"], rid,
                 base["post"], verified, status)  # fmt: skip
        try:
            write(audit_path, base | {"id": rid, "verified": verified, "droplet_status": status})
        except OSError as error:  # boundary: the INFO line above still holds it
            LOG.warning("pulse assign audit line not written: %s", type(error).__name__)
