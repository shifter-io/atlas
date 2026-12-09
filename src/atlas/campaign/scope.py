"""The scope guard: the only delete path and the only project assignment path.

The account also runs production droplets of other projects. A resource is deleted only when a
fresh GET, taken immediately before the `DELETE`, shows every ownership marker of this campaign.
Every attempt is audited; a refusal raises `OwnershipError` and never falls back to another path.
PULSE-TEARDOWN-3: a pulse droplet missing from Dev Resources is read again after RECHECK_SECONDS,
re-assigned once active (`reassign_own`, own creates only) and, at removal, recovered from our
project Atlas on its ledger evidence (`_recover`); a refusal names the project it is in.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import weakref
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from ..legacy_names import current
from ..onboarding.files import private_dir
from .contracts import (
    ALL_ROLE_TAGS,
    PROJECT_NAME,
    PROJECT_NAMES,
    PULSE_PREFIX,
    PULSE_PROJECT_NAME,
    RESOURCE_PREFIX,
    ROLES,
    CampaignSpec,
    Droplet,
    DropletRecord,
    Scope,
    environment_of,
    roles,
    short_id,
)
from .do_api import DigitalOcean, ScopeError, parse_droplet

# Only this module holds the token `DigitalOcean.request` needs for DELETE and assignment.
_GUARD = object()
PROJECT_CACHE_SECONDS = 60.0
OWN_UNASSIGNED_SECONDS = 30 * 60
# A pulse droplet's creation time may lead its record's `requested_at` by the two clocks' skew.
CREATE_SKEW = timedelta(minutes=2)
# The only statuses in which a later process may hand a worker with the ledger mark to the guard.
UNASSIGNED_REMOVABLE = ("assign_failed", "destroy_failed", "destroyed")
# Just after a create, DigitalOcean may answer a GET without the droplet, its tags, its name or
# its creation time. Our own create is read again over about 30 s; nobody else's ever is.
SETTLE_DELAYS = (1.0, 2.0, 4.0, 8.0, 15.0)
SETTLING = frozenset({"readable", "exists", "tags", "name", "created_after"})
# Removed from a stored error message: tokens, IPv4 and IPv6 addresses, long opaque strings.
SECRETS = re.compile(
    r"(?i)bearer\s+\S+|\b(?:\d{1,3}\.){3}\d{1,3}\b"
    r"|\b(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4}\b|[\w-]{32,}"
)
MESSAGE_LIMIT = 300
PATHS = MappingProxyType(
    {
        "droplet": "/v2/droplets/{}",
        "ssh_key": "/v2/account/keys/{}",
        "firewall": "/v2/firewalls/{}",
        "snapshot": "/v2/snapshots/{}",
    }
)
Kind = Literal["droplet", "ssh_key", "firewall", "snapshot"]
Role = Literal["worker", "manager", "builder", "pulse"]
# The scope of the always-on pulse nodes: no campaign's short id (always 8 hex digits) equals it.
PULSE_SID = "pulse"
# Per client: project membership cache, and the (project id, name) pairs whose name was checked.
_projects: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_named: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
monotonic = time.monotonic  # the project cache's clock; tests replace it
RECHECK_SECONDS = 10.0  # a pulse droplet missing from Dev Resources: the same project read again
sleep = asyncio.sleep  # the wait before that read; tests replace it
LOG = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(UTC)


class OwnershipError(Exception):
    """A delete or assignment refused because the resource is not provably ours."""

    def __init__(self, kind: str, resource_id: str, failed: list[str], where: str = ""):
        detail = f" ({where})" if where else ""  # a pulse droplet's project (PULSE-TEARDOWN-3)
        super().__init__(f"refused {kind} {resource_id}: failed {', '.join(failed)}{detail}")
        self.kind, self.resource_id, self.failed, self.where = kind, resource_id, failed, where


@dataclass(frozen=True)
class Ledger:
    """What the campaign recorded: ids per kind, and the droplet records by droplet id."""

    ids: Mapping[str, Collection[str | int]]
    records: Mapping[str, DropletRecord] = field(default_factory=dict)

    def has(self, kind: str, resource_id: str) -> bool:
        return resource_id in {str(i) for i in self.ids.get(kind, ())}


def _unsaved() -> None:
    """The default `save`: a caller that keeps no ledger file."""


@dataclass(frozen=True)
class Retry:
    """The assignment's tries (`attempts`, `delay` apart), the waits between the fresh reads
    of our own new droplets (`settle`) and the caller's ledger `save`, which
    `remove_unassigned` calls between the mark and the delete."""

    attempts: int = 3
    delay: float = 5.0
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    settle: tuple[float, ...] = SETTLE_DELAYS
    save: Callable[[], None] = _unsaved


ASSIGN_RETRY = Retry()  # 3 tries, 5 s apart (plan sections 2 and 9)


def require_guard(token: object) -> None:
    """`DigitalOcean.request` calls this for every DELETE and project assignment."""
    if token is not _GUARD:
        raise ScopeError("only scope.py may delete or assign to a project")


def error_detail(
    cloud: DigitalOcean,
    droplet_ids: Collection[str],
    error: BaseException | None = None,
    failed: Collection[str] = (),
) -> dict:
    """Why droplets failed, for the ledger and the audit: the exception class (`Unconfirmed`
    when nothing was raised), its message without tokens or addresses, the failed checks and
    the HTTP statuses of the latest calls about these droplets."""
    failed = list(getattr(error, "failed", failed))
    message = str(error) if error else f"not confirmed: failed {', '.join(failed)}"
    return {
        "error": type(error).__name__ if error else "Unconfirmed",
        "message": SECRETS.sub("[removed]", message)[:MESSAGE_LIMIT],
        "failed": failed,
        "http": cloud.http_trace(droplet_ids),
    }


def scope_for(spec: CampaignSpec) -> Scope:
    return Scope(
        spec.campaign_id,
        short_id(spec.campaign_id),
        spec.project_id,
        str(spec.manager_droplet_id),
        datetime.fromisoformat(spec.created_at),
        spec.environment,
    )


def pulse_scope(project_id: str) -> Scope:
    """The scope of the pulse nodes in project `project_id` (which must be Dev Resources)."""
    return Scope(PULSE_SID, PULSE_SID, project_id, "", datetime.min.replace(tzinfo=UTC))


def _same_kind(scope: Scope, role: Role) -> None:
    """The pulse role goes only with the pulse scope, and the pulse scope only with it."""
    if (role == "pulse") != (scope.sid == PULSE_SID):
        raise ValueError("the pulse role needs the pulse scope, and only the pulse role may use it")


def role_checks(droplet: Droplet, scope: Scope, role: Role) -> dict[str, bool]:
    """Section 2 checks 2, 3, 5 and 6 on one droplet, by the role the caller intends in the
    scope's environment. A droplet with any other role tag, of any environment, fails. Tags and
    name are read as named now: a pre-rename droplet (legacy_names) is checked like a new one."""
    tags, (role_tag, pattern) = set(map(current, droplet.tags)), roles(scope.environment)[role]
    name = current(droplet.name)
    if role == "pulse":  # its own rule: the pulse tag, only atlas-pulse- tags, its name pattern
        only_pulse = all(tag.startswith(PULSE_PREFIX) for tag in tags)
        named = re.fullmatch(pattern, name) is not None
        return {"tags": role_tag in tags and only_pulse, "name": named}
    worker, is_manager = role == "worker", droplet.id == scope.manager_droplet_id
    required = {role_tag, f"{RESOURCE_PREFIX}{scope.sid}"} if worker else {role_tag}
    others = ALL_ROLE_TAGS - {role_tag}
    named = re.fullmatch(pattern, name) is not None
    return {
        "tags": required <= tags and not tags & others,
        "name": named and (not worker or name.split("-")[1] == scope.sid),
        "not_manager": is_manager if role == "manager" else not is_manager,
        "created_after": droplet.created_at >= scope.created_at,
    }


async def _project_named(cloud: DigitalOcean, project_id: str, name: str = PROJECT_NAME) -> bool:
    """The scope's project id really is project `name` (checked once per client); project Atlas
    may still carry its pre-rename name (legacy_names)."""
    named = _named.setdefault(cloud, set())
    accepted = PROJECT_NAMES if name == PROJECT_NAME else (name,)
    if (project_id, name) not in named and await cloud.project_name(project_id) in accepted:
        named.add((project_id, name))
    return (project_id, name) in named


async def _in_project(cloud: DigitalOcean, project_id: str, droplet_id: str) -> bool:
    """Project membership, cached for at most 60 s and always refreshed on a miss."""
    cached = _projects.setdefault(cloud, {}).get(project_id)
    if cached and monotonic() - cached[0] < PROJECT_CACHE_SECONDS and droplet_id in cached[1]:
        return True
    members = await cloud.project_droplet_ids(project_id)
    _projects[cloud][project_id] = (monotonic(), members)
    return droplet_id in members


@dataclass(frozen=True)
class _Claim:
    """Whose droplet the caller says it is: this client's, of `scope`, in `role`; `audit` gets
    a pulse droplet's assignment lines, `seen` each id's status on its latest fresh GET."""

    cloud: DigitalOcean
    scope: Scope
    role: Role
    audit: Path | None = None
    seen: dict[str, str] = field(default_factory=dict)


async def _pause(seconds: float) -> None:
    await sleep(seconds)  # the module's `sleep` as it is now (tests replace it)


async def _droplet_checks(
    claim: _Claim, droplet: Droplet, ledger: Ledger, entry: dict
) -> dict[str, bool]:
    """Checks 2-6; check 4 may be replaced only by the own-unassigned path (section 2) or, for
    a pulse droplet, by its recovery from our project Atlas (`_recover`, PULSE-TEARDOWN-3)."""
    cloud, scope, role = claim.cloud, claim.scope, claim.role
    checks = role_checks(droplet, scope, role)
    pulse = role == "pulse"
    project_name = PULSE_PROJECT_NAME if pulse else PROJECT_NAME
    checks["project_id"] = await _project_named(cloud, scope.project_id, project_name)
    in_project = await _in_project(cloud, scope.project_id, droplet.id)
    if not in_project and pulse:  # one re-read of the same project, for a listing's lag
        await _pause(RECHECK_SECONDS)
        in_project = await _in_project(cloud, scope.project_id, droplet.id)
    if in_project:
        return checks | {"project": in_project}
    exception = _own_unassigned(cloud, droplet, ledger.records.get(droplet.id), pulse)
    if all(exception.values()):
        entry["path"] = "own_unassigned"
        return checks | exception
    recovered = pulse and await _recover(claim, droplet, ledger, checks, entry)
    return checks | {"project": recovered}


def _own_unassigned(
    cloud: DigitalOcean, droplet: Droplet, record: DropletRecord | None, pulse: bool
) -> dict[str, bool]:
    """The own-unassigned path's checks, which replace check 4 only when all pass."""
    # The ledger mark: only assign_and_verify_project writes it, for an id it had checked
    # against its own client's create. A restarted process has no other proof of that create.
    marked = (
        record is not None
        and record.droplet_id == droplet.id
        and record.assign_failed_at is not None
    )
    exception = {
        "assign_failed": marked,
        "own_create": droplet.id in cloud.created_ids or marked,
        "exact_name": marked and record.name == droplet.name,
    }
    if pulse:  # created by its record's request, however long ago (PULSE-TEARDOWN-1)
        exception["after_request"] = marked and created_after_request(droplet, record)
    else:
        age = (utcnow() - droplet.created_at).total_seconds()
        exception["fresh"] = age <= OWN_UNASSIGNED_SECONDS
    return exception


async def _where(cloud: DigitalOcean, droplet_id: str) -> tuple[str, str | None]:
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


async def _recover(
    claim: _Claim, droplet: Droplet, ledger: Ledger, checks: dict[str, bool], entry: dict
) -> bool:
    """A pulse droplet of our ledger found in our project Atlas, not Dev Resources (9 Dec: an
    assignment made while it was still `new` did not stick): assigned to Dev Resources and
    verified, only when every proof holds: a ledger record of this exact id, the pulse tag and
    name pattern on the same fresh GET, the record's exact name, created no earlier than the
    record's request, the scope's project really Dev Resources and the droplet listed in Atlas.
    Any other droplet is never touched; its refusal names where it is (`entry["where"]`)."""
    where, source = await _where(claim.cloud, droplet.id)
    record = ledger.records.get(droplet.id)
    proof = {
        "recorded": ledger.has("droplet", droplet.id),
        "record": record is not None and record.droplet_id == droplet.id,
        "exact_name": record is not None and record.name == droplet.name,
        "after_request": record is not None and created_after_request(droplet, record),
        "ours": source is not None,
    }
    if not all(proof.values()) or not all(checks.values()):
        entry["where"] = where
        return False
    missing = {droplet.id}
    claim.seen[droplet.id] = droplet.status
    await _assign(claim, missing, Retry(sleep=_pause), "recovered")
    if missing:
        entry["where"] = where
        return False
    now = utcnow().isoformat()
    record.error_detail = (record.error_detail or {}) | {
        "assign_recovered_at": now,
        "assign_recovered_from": source,
    }
    entry["path"], entry["recovered_from"] = "recovered", source
    LOG.warning("pulse droplet %s %s recovered from %s", droplet.id, droplet.name, source)
    return True


def created_after_request(droplet: Droplet, record: DropletRecord) -> bool:
    """Whether `droplet` was created no earlier than its pulse record's request (less
    CREATE_SKEW): a droplet of the same name made before cannot be that request's. A record
    without a readable `requested_at` proves nothing."""
    try:
        requested = datetime.fromisoformat(record.requested_at or "")
    except ValueError:
        return False
    if requested.tzinfo is None:
        requested = requested.replace(tzinfo=UTC)
    return droplet.created_at >= requested - CREATE_SKEW


def _other_checks(kind: str, raw: dict, ledger: Ledger, environment: str) -> dict[str, bool]:
    """A key, firewall or snapshot named, and a firewall targeting only tags, of the scope's
    environment (a staging scope never removes production's, nor production staging's)."""

    def ours(name: object) -> bool:
        return environment_of(str(name)) == environment

    checks = {"name": ours(raw.get("name", ""))}
    if kind == "firewall":
        checks["targets"] = all(ours(tag) for tag in raw.get("tags", [])) and all(
            ledger.has("droplet", str(i)) for i in raw.get("droplet_ids", [])
        )
    return checks


def _audit(path: Path, entry: dict) -> None:
    private_dir(path.parent)
    line = (json.dumps(entry, sort_keys=True, allow_nan=False) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)


def _require_known(kind: str, scope: Scope, role: str) -> None:
    """A known kind and role; the pulse role only for a droplet of the pulse scope."""
    if kind not in PATHS or role not in ROLES:
        raise ValueError("unknown resource kind or role")
    if (role == "pulse") != (scope.sid == PULSE_SID) or (role == "pulse" and kind != "droplet"):
        raise ValueError("a pulse node is removed only by retire_pulse_node")


def _entry(kind: Kind, rid: str, scope: Scope, ledger: Ledger, role: Role) -> dict:
    """The audit fields every line of this delete shares, with the recorded removal cause."""
    entry = {
        "time": utcnow().isoformat(),
        "kind": kind,
        "id": rid,
        "role": role,
        "campaign": scope.sid,
        "path": "normal",
    }
    record = ledger.records.get(rid) if kind == "droplet" else None
    if record is not None and record.error_detail:  # why this removal happens
        entry["cause"] = record.error_detail
    return entry


async def guarded_delete(
    cloud: DigitalOcean,
    kind: Kind,
    resource_id: str | int,
    scope: Scope,
    ledger: Ledger,
    audit_path: Path,
    role: Role = "worker",
) -> str:
    """Delete one recorded resource of this campaign, or raise `OwnershipError`.

    `role` is the droplet the caller means: a worker of `scope`, the recorded manager or a
    builder (for these two, `scope.created_at` is the inventory time). Returns "deleted", or
    "absent" when the fresh GET finds nothing. Any other error is audited and re-raised.
    """
    _require_known(kind, scope, role)
    rid = str(resource_id)
    path = PATHS[kind].format(rid)
    entry = _entry(kind, rid, scope, ledger, role)
    try:
        raw = await cloud.get_resource(path, kind)
        if raw is None:
            _audit(audit_path, entry | {"result": "absent", "http": 404})
            return "absent"
        entry["name"] = raw.get("name")
        claim = _Claim(cloud, scope, role, audit_path)
        checks = {"recorded": ledger.has(kind, rid)} | (
            await _droplet_checks(claim, parse_droplet(raw), ledger, entry)
            if kind == "droplet"
            else _other_checks(kind, raw, ledger, scope.environment)
        )
        entry["checks"] = checks
        failed = _failed(checks)
        if failed:
            _audit(audit_path, entry | {"result": "refused"})
            raise OwnershipError(kind, rid, failed, entry.get("where", ""))
        _audit(audit_path, entry | {"result": "attempt"})
        await cloud.request("DELETE", path, guard=_GUARD)
    except OwnershipError:
        raise
    except Exception as error:
        failure = {"error": type(error).__name__, "http": getattr(error, "status", None)}
        _audit(audit_path, entry | {"result": "failed"} | failure)
        raise
    _audit(audit_path, entry | {"result": "deleted", "http": 204})
    return "deleted"


async def retire_pulse_node(
    cloud: DigitalOcean, droplet_id: str | int, project_id: str, ledger: Ledger, audit_path: Path
) -> str:
    """The only path that deletes an always-on pulse node: `guarded_delete` with role "pulse",
    which needs its recorded id, the atlas-pulse-node tag, its name and project Dev Resources."""
    return await guarded_delete(
        cloud, "droplet", droplet_id, pulse_scope(project_id), ledger, audit_path, "pulse"
    )


async def _fresh_owned(claim: _Claim, rid: str, records: Mapping[str, DropletRecord]) -> list[str]:
    """The failed checks of one id on a fresh GET ([] when it shows every marker).

    An id that is not recorded or not from this client's create raises `OwnershipError` on any
    failure. Our own create may also fail only checks that settle (`SETTLING`: unreadable, not
    shown yet, tags, name, creation time); the caller reads it again. Anything else raises.
    """
    cloud, scope, role = claim.cloud, claim.scope, claim.role
    record = records.get(rid)
    checks = {
        "recorded": record is not None and record.droplet_id == rid,
        "own_create": rid in cloud.created_ids,
    }
    try:
        droplet = await cloud.get(rid)
    except Exception:  # unreadable: read again for our own ids only
        if not all(checks.values()):
            raise OwnershipError("droplet", rid, _failed(checks)) from None
        return ["readable"]
    checks["exists"] = droplet is not None
    if droplet is not None:
        claim.seen[rid] = droplet.status
        checks |= role_checks(droplet, scope, role)
    failed = _failed(checks)
    if not SETTLING.issuperset(failed):
        raise OwnershipError("droplet", rid, failed)
    return failed


def _failed(checks: Mapping[str, bool]) -> list[str]:
    return [name for name, passed in checks.items() if not passed]


def settling_refusal(audit_path: Path, droplet_id: str) -> bool:
    """Whether the latest audited delete of this droplet was refused only because DigitalOcean
    had not caught up with its create: a check in `SETTLING`, plus `project`, which a name not
    shown yet also fails on the own-unassigned path. Reconcile then hands our own marked worker
    to the guard again, which checks everything afresh. No audit line is False."""
    latest = None
    try:
        lines = audit_path.read_text().splitlines()
    except FileNotFoundError:
        return False
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:  # a line cut short by a crash
            continue
        if entry.get("kind") == "droplet" and entry.get("id") == droplet_id:
            latest = entry
    if latest is None or latest.get("result") != "refused":
        return False
    failed = set(_failed(latest["checks"]))
    return bool(failed & SETTLING) and failed <= SETTLING | {"project"}


async def _retrying(retry: Retry, step: Callable[[], Awaitable[bool]]) -> None:
    """Run `step` until it returns True, at most `retry.attempts` times, `retry.delay` apart."""
    for attempt in range(retry.attempts):
        if await step():
            return
        if attempt + 1 < retry.attempts:
            await retry.sleep(retry.delay)


async def _shown(
    claim: _Claim, ids: list[str], records: Mapping[str, DropletRecord], retry: Retry
) -> dict[str, list[str]]:
    """Before any POST: each id's failed checks on its latest fresh GET ([] when shown). Our
    own creates are read again, `retry.settle` apart, until shown. An id that is not provably
    ours raises `OwnershipError` at once."""
    reads: dict[str, list[str]] = {}
    delays = iter(retry.settle)
    while True:
        for rid in ids:
            if reads.get(rid) != []:
                reads[rid] = await _fresh_owned(claim, rid, records)
        delay = next(delays, None)
        if delay is None or not any(reads.values()):
            return reads
        await retry.sleep(delay)


async def _assign(claim: _Claim, missing: set[str], retry: Retry, path: str) -> str | None:
    """Assign and re-read the scope's project until `missing` is empty or the attempts run out.
    A failed call leaves its ids unconfirmed; only a project that is not the role's raises.
    Returns the class of the latest error a call raised, or None. A pulse droplet's attempt is
    logged and audited (`_trail`; `path`: create, recheck or recovered)."""
    cloud, project_id, raised = claim.cloud, claim.scope.project_id, []
    name = PULSE_PROJECT_NAME if claim.role == "pulse" else PROJECT_NAME

    async def attempt() -> bool:
        try:
            named = await _project_named(cloud, project_id, name)
        except Exception as error:  # boundary: unconfirmed; retried, then removed (fail closed)
            raised.append(type(error).__name__)
            return False
        if not named:
            raise OwnershipError("project", project_id, ["project_id"])
        posted, members, failure = sorted(missing), None, None
        try:
            await cloud.assign_project(project_id, posted, guard=_GUARD)
            members = await cloud.project_droplet_ids(project_id)
        except Exception as error:  # boundary: unconfirmed; retried, then removed (fail closed)
            raised.append(type(error).__name__)
            failure = error
        _trail(claim, path, posted, members, failure)
        if members is None:
            return False
        _projects.setdefault(cloud, {})[project_id] = (monotonic(), members)
        missing.difference_update(members)
        return not missing

    await _retrying(retry, attempt)
    return raised[-1] if raised else None


def _trail(
    claim: _Claim, path: str, ids: list[str], members: frozenset | None, error: Exception | None
) -> None:
    """PULSE-TEARDOWN-3 (6): one INFO line and one audit line per pulse droplet of an assignment
    attempt: the POST's status (DigitalOcean's error id and message on an error, without
    addresses or tokens), whether the re-read lists it, and its status on the latest fresh GET
    (`new` or `active`). On 9 Dec none of this was logged."""
    if claim.role != "pulse" or claim.audit is None:
        return
    resources = f"/v2/projects/{claim.scope.project_id}/resources"
    log = getattr(claim.cloud, "http_log", ())
    post = next((s for m, p, s in reversed(log) if (m, p) == ("POST", resources)), None)
    base = {"time": utcnow().isoformat(), "kind": "assign", "role": "pulse", "path": path}
    base["post"] = post
    if error is not None:
        text = f"{type(error).__name__} {getattr(error, 'code', '')} {getattr(error, 'detail', '')}"
        base["error"] = SECRETS.sub("[removed]", text.strip())[:MESSAGE_LIMIT]
    for rid in ids:
        verified = None if members is None else rid in members
        status = claim.seen.get(rid)
        LOG.info("pulse assign %s %s: POST %s, verified %s, droplet %s", path, rid, post,
                 verified, status)  # fmt: skip
        _audit(claim.audit, base | {"id": rid, "verified": verified, "droplet_status": status})


async def assign_and_verify_project(
    cloud: DigitalOcean,
    scope: Scope,
    droplet_ids: Collection[str],
    records: Mapping[str, DropletRecord],
    audit_path: Path,
    role: Role = "worker",
    retry: Retry = ASSIGN_RETRY,
) -> tuple[frozenset[str], frozenset[str]]:
    """The only assignment path: move droplets we just created into project Atlas (Dev
    Resources for role "pulse", whose scope must be `pulse_scope`; a mismatch is a ValueError).

    Before any POST, every id must be recorded, come from this client's create, and show every
    marker on a fresh GET; an id that is not ours and fails a check raises `OwnershipError` at
    once, and so does a project that is not Atlas. Our own new droplet is read again
    while DigitalOcean catches up (`retry.settle`, about 30 s), and the assignment and its
    re-read are retried (`retry`). Returns (confirmed, failed). Fail closed: an id that is not
    confirmed (still not shown, an error, a project that never lists it) goes to
    `remove_unassigned`.
    """
    _same_kind(scope, role)
    ids = sorted({str(i) for i in droplet_ids})
    if not ids:
        return frozenset(), frozenset()
    claim = _Claim(cloud, scope, role, audit_path)
    reads = await _shown(claim, ids, records, retry)
    missing, raised = {rid for rid in ids if not reads[rid]}, None
    if missing:
        raised = await _assign(claim, missing, retry, "create")
    unconfirmed = sorted(missing | {rid for rid in ids if reads[rid]})
    _require_own(cloud, unconfirmed, records)
    now = utcnow().isoformat()
    for rid in set(ids) - set(unconfirmed):
        records[rid].status, records[rid].assigned_at = "assigned", now
    causes = {
        rid: error_detail(cloud, [rid], failed=reads[rid] or ["project"]) for rid in unconfirmed
    }
    if raised:  # what a swallowed call raised: its class only, never its message
        for rid in missing:
            causes[rid]["assign_error"] = raised
    await remove_unassigned(cloud, scope, records, audit_path, causes, role, retry.save)
    return frozenset(ids) - set(unconfirmed), frozenset(unconfirmed)


async def reassign_own(
    cloud: DigitalOcean,
    scope: Scope,
    droplet_ids: Collection[str],
    records: Mapping[str, DropletRecord],
    audit_path: Path,
    retry: Retry = ASSIGN_RETRY,
) -> frozenset[str]:
    """PULSE-TEARDOWN-3 (1): pulse droplets of this client's create, active and SSH-ready, that
    Dev Resources no longer lists, assigned again (the same checks as
    `assign_and_verify_project`: recorded, our create, every marker on a fresh GET) and
    verified. Each confirmed one notes `reassigned_at` in its `error_detail`. Each not confirmed
    gets the ledger mark `assign_failed_at` and its cause, keeping its status: it runs its hour,
    and its removal takes the own-unassigned path. Returns the ids not confirmed."""
    _same_kind(scope, "pulse")
    ids = sorted({str(i) for i in droplet_ids})
    _require_own(cloud, ids, records)
    claim = _Claim(cloud, scope, "pulse", audit_path)
    reads = await _shown(claim, ids, records, retry)
    missing = {rid for rid in ids if not reads[rid]}
    if missing:
        await _assign(claim, missing, retry, "recheck")
    unconfirmed = missing | {rid for rid in ids if reads[rid]}
    now = utcnow().isoformat()
    for rid in ids:
        record = records[rid]
        if rid in unconfirmed:
            cause = error_detail(cloud, [rid], failed=reads[rid] or ["project"])
            record.assign_failed_at = now
            record.error_detail = (record.error_detail or {}) | {"reassign": cause}
        else:
            record.error_detail = (record.error_detail or {}) | {"reassigned_at": now}
    return frozenset(unconfirmed)


def _require_own(
    cloud: DigitalOcean, ids: Collection[str], records: Mapping[str, DropletRecord]
) -> None:
    """The mark's own precondition (m1): only ids from this client's own create, recorded."""
    for rid in sorted(ids):
        record = records.get(rid)
        if rid not in cloud.created_ids or record is None or record.droplet_id != rid:
            raise OwnershipError("droplet", rid, ["own_create"])


async def remove_unassigned(
    cloud: DigitalOcean,
    scope: Scope,
    records: Mapping[str, DropletRecord],
    audit_path: Path,
    causes: Mapping[str, dict],
    role: Role = "worker",
    save: Callable[[], None] = _unsaved,
) -> None:
    """Fail closed for droplets this client just created whose assignment was never confirmed,
    for any reason (`causes`: id -> `error_detail`). Each is set to `assign_failed` with the
    ledger mark `assign_failed_at` and its error, must never be started, and is deleted through
    the guard (the own-unassigned path; the mark lets a later process retry that delete). The
    caller's `save` writes the mark to its ledger before any delete, so a crash in between
    cannot leave an unmarked worker. Its record ends `destroyed`, or `destroy_refused` /
    `destroy_failed` for the caller to flag (and save). An id that is not from this client's
    create raises `OwnershipError` and nothing is marked. A pulse node (role "pulse", pulse scope)
    takes the same path, its age replaced by its creation after its record's request
    (`created_after_request`; PULSE-TEARDOWN-1): one stuck outside Dev Resources is removed at
    once, not left up for the owner.
    """
    _same_kind(scope, role)
    ids = sorted(causes)
    _require_own(cloud, ids, records)
    now = utcnow().isoformat()
    for rid in ids:
        record = records[rid]
        record.status, record.assign_failed_at = "assign_failed", now
        record.error_class = record.error_class or "project_assign_failed"
        record.error_detail = causes[rid]
    try:
        save()
    except Exception as error:  # boundary: the delete still runs; the caller's own save re-raises
        for rid in ids:
            records[rid].error_detail = causes[rid] | {"save_error": type(error).__name__}
    ledger = Ledger({"droplet": ids}, records)
    for rid in ids:
        try:
            await guarded_delete(cloud, "droplet", rid, scope, ledger, audit_path, role)
            records[rid].status, records[rid].destroyed_at = "destroyed", utcnow().isoformat()
        except OwnershipError:
            records[rid].status = "destroy_refused"
        except Exception:  # boundary: audited by guarded_delete; the other ids still go
            records[rid].status = "destroy_failed"
