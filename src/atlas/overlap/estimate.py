"""The limit settings and the estimate rule for a network that limits our account (OVERLAP-EST-1).

A network that limits our account shows us only a small repeating set of addresses while other
customers get fresh ones, so a network sharing much of its pool with it looks more exclusive
than it is. The rule keeps what can still be counted, the addresses no normal network saw (U),
and applies the part a limited network caught during its normal days (the early part, p) with
an age correction: the exclusive share is `min(U - V, U * factor) / ips`, where the factor is
the product of `1 - p * age` over the groups limited in the window (`serve`).

Two keys of the existing `settings` table hold the settings:

- `overlap_estimate`: `"estimated"` or `"counted"`;
- `overlap_limits`: `{"version": 1, "groups": [...]}`; each group has an `id`, a `kind`, its
  `members` (`provider`, `since`, `until` or null), the `early` period (`since`, `until`) and a
  `reference` of `{provider: {"p24", "plong", "age"}}` (an empty one means no estimate yet). An
  entry may carry `pairs`: `{member: {"ours24", "theirs24", "ourslong", "theirslong"}}`, the
  early-days share of the network's addresses a member also saw (ours) and of the member's
  addresses the network also saw (theirs), which `serve_pairs` serves on the pair rows
  (OVERLAP-EST-10).

Only `read` and the writers touch the database; everything else is pure. This module is not one
of the calculator's hashed sources, so it changes no calculation id.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb

from ..errors import UserError

MODE = "overlap_estimate"
LIMITS = "overlap_limits"
MODES = ("estimated", "counted")
VERSION = 1
GROUP_KEYS = {"id", "kind", "members", "early", "reference", "computed_at", "note"}
REFERENCE_KEYS = ("p24", "plong", "age")
PAIRS = "pairs"
PAIR_KEYS = ("ours24", "theirs24", "ourslong", "theirslong")


class LimitsError(UserError):
    """Settings that fail a check; the message names the bad value with public ids only."""


@dataclass(frozen=True)
class Settings:
    """The mode in force, the checked groups (as stored) and why the mode fell back, if it did."""

    mode: str = "counted"
    groups: tuple[dict, ...] = field(default_factory=tuple)
    problem: str | None = None


def _time(value: Any, where: str) -> datetime:
    """An ISO time with its UTC offset."""
    try:
        result = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise LimitsError(f"{where} is not an ISO time: {value!r}") from None
    if result.tzinfo is None:
        raise LimitsError(f"{where} has no UTC offset: {value!r}")
    return result


def _period(entry: dict, where: str, open_end: bool) -> tuple[datetime, datetime | None]:
    """`since` and `until` of a member (until may be null) or of the early period."""
    if not isinstance(entry, dict):
        raise LimitsError(f"{where} is not an object")
    since = _time(entry.get("since"), f"{where}.since")
    if open_end and entry.get("until") is None:
        return since, None
    until = _time(entry.get("until"), f"{where}.until")
    if since >= until:
        raise LimitsError(f"{where}: since is not before until")
    return since, until


def _share(value: Any, where: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= 1:
        raise LimitsError(f"{where} is not a number in [0, 1]: {value!r}")


def _pairs(pairs: Any, members: set[str], where: str) -> None:
    """A reference entry's pairs: by member, the four shares; each span's ours and theirs are
    both 0 or both above 0 (a shared address is in both pools)."""
    if not isinstance(pairs, dict):
        raise LimitsError(f"{where} is not an object")
    for member, entry in pairs.items():
        if member not in members:
            raise LimitsError(f"{where}.{member} is not a member of the group")
        if not isinstance(entry, dict) or set(entry) != set(PAIR_KEYS):
            raise LimitsError(f"{where}.{member} needs exactly {', '.join(PAIR_KEYS)}")
        for key in PAIR_KEYS:
            _share(entry[key], f"{where}.{member}.{key}")
        for span in ("24", "long"):
            if (entry[f"ours{span}"] == 0) != (entry[f"theirs{span}"] == 0):
                raise LimitsError(f"{where}.{member}: ours{span} and theirs{span} differ on 0")


def _reference(reference: Any, members: set[str], where: str) -> None:
    if not isinstance(reference, dict):
        raise LimitsError(f"{where} is not an object")
    for provider, entry in reference.items():
        keys = set(entry) - {PAIRS} if isinstance(entry, dict) else None
        if keys != set(REFERENCE_KEYS):
            needs = ", ".join(REFERENCE_KEYS)
            raise LimitsError(f"{where}.{provider} needs exactly {needs} (and optional {PAIRS})")
        for key in REFERENCE_KEYS:
            _share(entry[key], f"{where}.{provider}.{key}")
        if PAIRS in entry:
            if provider in members:
                raise LimitsError(f"{where}.{provider} is a member and has {PAIRS}")
            _pairs(entry[PAIRS], members, f"{where}.{provider}.{PAIRS}")


def _group(group: Any, where: str) -> list[str]:
    """Check one group; returns its open members (no until)."""
    if not isinstance(group, dict):
        raise LimitsError(f"{where} is not an object")
    unknown = set(group) - GROUP_KEYS
    if unknown:
        raise LimitsError(f"{where} has unknown keys: {', '.join(sorted(unknown))}")
    for key in ("id", "kind"):
        if not isinstance(group.get(key), str) or not group[key]:
            raise LimitsError(f"{where}.{key} is not a non-empty string")
    members = group.get("members")
    if not isinstance(members, list) or not members:
        raise LimitsError(f"{where}.members is empty")
    starts, open_members = [], []
    for index, member in enumerate(members):
        since, until = _period(member, f"{where}.members[{index}]", open_end=True)
        if not isinstance(member.get("provider"), str) or not member["provider"]:
            raise LimitsError(f"{where}.members[{index}].provider is not a non-empty string")
        starts.append(since)
        if until is None:
            open_members.append(member["provider"])
    _, early_until = _period(group.get("early"), f"{where}.early", open_end=False)
    if early_until > min(starts):
        raise LimitsError(f"{where}.early ends after the earliest member's since")
    names = {member["provider"] for member in members}
    _reference(group.get("reference"), names, f"{where}.reference")
    return open_members


def check(document: Any) -> tuple[dict, ...]:
    """The groups of an `overlap_limits` document; raises LimitsError on the first failed check."""
    if not isinstance(document, dict) or document.get("version") != VERSION:
        raise LimitsError(f"{LIMITS} needs version {VERSION}")
    groups = document.get("groups")
    if not isinstance(groups, list):
        raise LimitsError(f"{LIMITS}.groups is not a list")
    ids, opened = set(), set()
    for index, group in enumerate(groups):
        where = f"groups[{index}]"
        open_members = _group(group, where)
        if group["id"] in ids:
            raise LimitsError(f"{where}: group id {group['id']!r} is used twice")
        ids.add(group["id"])
        for provider in open_members:
            if (group["kind"], provider) in opened:
                raise LimitsError(f"{where}: {provider} is open in two {group['kind']} groups")
            opened.add((group["kind"], provider))
    return tuple(groups)


def _stored(value: Any) -> Any:
    """A stored value; one stored as a JSON string is decoded (bad JSON raises LimitsError)."""
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        raise LimitsError("stored value is not valid JSON") from None


def parse(mode: Any, limits: Any) -> Settings:
    """Settings from the two stored values (None when a key is missing); never raises."""
    if limits is None:
        return Settings(problem=f"{LIMITS} is not set")
    try:
        groups = check(_stored(limits))
    except LimitsError as exc:
        return Settings(problem=f"{LIMITS}: {exc}")
    if mode not in MODES:
        problem = f"{MODE} is not set" if mode is None else f"{MODE} is not one of {MODES}"
        return Settings(groups=groups, problem=problem)
    return Settings(mode=mode, groups=groups)


def _value(conn, key: str) -> Any:
    with conn.cursor(row_factory=tuple_row) as cursor:
        row = cursor.execute("SELECT value FROM settings WHERE key=%s", (key,)).fetchone()
    return row[0] if row else None


def read(conn) -> Settings:
    """The stored settings; a missing key, bad JSON or a failed check gives mode counted."""
    return parse(_value(conn, MODE), _value(conn, LIMITS))


def _write(conn, key: str, value: Any, apply: bool) -> dict:
    if apply:
        conn.execute(
            "INSERT INTO settings(key,value) VALUES (%s,%s) ON CONFLICT(key) DO UPDATE "
            "SET value=excluded.value,updated_at=now()",
            (key, Jsonb(value)),
        )
    return {key: value}


def write_mode(conn, mode: str, apply: bool = False) -> dict:
    """Check the mode; returns what is (with apply) or would be written."""
    if mode not in MODES:
        raise LimitsError(f"{MODE} must be one of {', '.join(MODES)}: {mode!r}")
    return _write(conn, MODE, mode, apply)


def write_limits(conn, groups: list, apply: bool = False) -> dict:
    """Check the groups; returns the document that is (with apply) or would be written."""
    document = {"version": VERSION, "groups": groups}
    check(document)
    return _write(conn, LIMITS, document, apply)


def _overlaps(member: dict, since: datetime, until: datetime) -> bool:
    start, end = _period(member, "member", open_end=True)
    return start < until and (end is None or end > since)


def limited(settings: Settings, kind: str, since: datetime, until: datetime) -> set[str]:
    """The providers of `kind` whose limit period overlaps [since, until)."""
    return {
        member["provider"]
        for group in settings.groups
        if group["kind"] == kind
        for member in group["members"]
        if _overlaps(member, since, until)
    }


def factor(
    settings: Settings, provider: str, kind: str, since: datetime, until: datetime, hours: float
) -> tuple[float, list[str]]:
    """The product of `1 - p * age` over the groups limited in the window, and their ids.

    A group counts when one of its members is limited in [since, until), `provider` is not a
    member and its reference has `provider`; p is p24 for windows of at most 24 hours.
    """
    result, used = 1.0, []
    for group in settings.groups:
        members = group["members"]
        if group["kind"] != kind or provider in {m["provider"] for m in members}:
            continue
        reference = group["reference"].get(provider)
        if reference is None or not any(_overlaps(m, since, until) for m in members):
            continue
        p = reference["p24"] if hours <= 24 else reference["plong"]
        result *= 1 - p * reference["age"]
        used.append(group["id"])
    return result, used


def serve(
    settings: Settings,
    counted: dict | None,
    provider: str,
    kind: str,
    since: datetime,
    until: datetime,
    hours: float,
) -> tuple[float | None, float | None, dict | None]:
    """The served (exclusive_share, shared_share, estimate) from the build's counted block.

    The counted shares are served as they are (estimate None) in mode counted, for a provider
    limited itself in the window, or when no group applies (factor 1); without a counted block
    there is nothing to serve: (None, None, None).
    """
    if counted is None:
        return None, None, None
    shares = (counted["exclusive_share"], counted["shared_share"], None)
    if settings.mode != "estimated" or not counted["ips"]:
        return shares
    if provider in limited(settings, kind, since, until):
        return shares
    value, groups = factor(settings, provider, kind, since, until, hours)
    if value == 1:
        return shares
    outside, outside_limited = counted["outside_normal"], counted["outside_normal_limited"]
    exclusive = min(outside - outside_limited, outside * value) / counted["ips"]
    return exclusive, 1 - exclusive, {"factor": value, "groups": groups}


def _pair_shares(settings: Settings, provider: str, kind: str, limits: set[str], span: str):
    """{peer: (reference ours, reference theirs)} from provider's side, for each pair with a
    network limited in the window (limits) that a reference serves; two limited networks stay
    counted."""
    found = {}
    for group in settings.groups:
        if group["kind"] != kind:
            continue
        members = {member["provider"] for member in group["members"]}
        for network, entry in group["reference"].items():
            pairs = entry.get(PAIRS, {})
            if network == provider and provider not in limits:
                for member in pairs.keys() & limits:
                    found[member] = (pairs[member][f"ours{span}"], pairs[member][f"theirs{span}"])
            elif provider in limits & members and provider in pairs and network not in limits:
                pair = pairs[provider]
                found[network] = (pair[f"theirs{span}"], pair[f"ours{span}"])
    return found


def serve_pairs(
    settings: Settings,
    counted_peers: list[dict],
    provider: str,
    kind: str,
    period: tuple[datetime, datetime, float],
    ips: int,
    products: dict[str, tuple[Any, int]],
) -> list[dict]:
    """The served peer rows of one network window (OVERLAP-EST-10).

    period is (since, until, hours); ips the network's counted IPs; products {provider of the
    kind: (product_id, its counted IPs)}, in provider order. Each pair with a network limited in
    the window that a reference pair serves gets `max(counted, reference)` of each share, ours
    (of this network's IPs) and theirs (of the peer's): `shared_ips = round(ours * ips)`,
    `ips_ours = ips` and `ips_theirs = round(shared_ips / theirs)`; a limited network reads a
    normal one's pair from its own side (ours and theirs swapped). The counted rows come back
    unchanged in mode counted, or when no pair applies.
    """
    since, until, hours = period
    limits = limited(settings, kind, since, until)
    if settings.mode != "estimated" or not limits:
        return list(counted_peers)
    span = "24" if hours <= 24 else "long"
    pairs = _pair_shares(settings, provider, kind, limits, span)
    rows = {row["provider"]: row for row in counted_peers}
    for peer, (ours, theirs) in pairs.items():
        row = rows.get(peer)
        if row is not None and ips:
            ours = max(ours, row["shared_ips"] / ips)
            theirs = max(theirs, row["shared_ips"] / row["ips_theirs"])
        shared = round(ours * ips)
        if not shared or peer not in products and row is None:
            continue
        product_id = row["product_id"] if row is not None else products[peer][0]
        served = {"provider": peer, "product_id": product_id, "shared_ips": shared}
        rows[peer] = served | {"ips_ours": ips, "ips_theirs": round(shared / theirs)}
    order = {name: index for index, name in enumerate(products)}
    return sorted(rows.values(), key=lambda row: order.get(row["provider"], len(order)))


def tally(rows: Iterable[tuple[frozenset, int]]) -> dict[str, Counter]:
    """For each member, its IPs counted by the set of the other members that saw them too."""
    result: dict[str, Counter] = {}
    for members, ips in rows:
        for member in members:
            result.setdefault(member, Counter())[members - {member}] += ips
    return result


def outside(counter: Counter, limited_ids: Iterable[str]) -> tuple[int, int, int, int]:
    """(ips, exclusive, U, V) of one member's tally.

    U is the IPs that no normal network saw: every other member is limited (none at all
    included); V is the part of U that at least one limited member saw.
    """
    limits = frozenset(limited_ids)
    ips = sum(counter.values())
    exclusive = counter.get(frozenset(), 0)
    outside_normal = sum(n for others, n in counter.items() if others <= limits)
    return ips, exclusive, outside_normal, outside_normal - exclusive
