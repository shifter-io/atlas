"""A network's published standing while it is not measured (STANDING-FREEZE-1, docs/index.html).

The rule is the same for every network, whatever the reason it is not measured (a pause, a refused
account, a scheduler or collection failure): only the stored data decide. A network is stopped at a
build when its newest stored network request (any outcome: a failed request is a measurement) is
[standing] freeze_after_hours (policy.standing_settings(); 0 turns the freeze off) or more before
the build's cutoff, or when it has none. From that build each of its windows is held:

- frozen: the window keeps its last published values from before the stop, carried unchanged from
  build to build: scores, ranks, components, the success, challenge and browser overalls, each
  target's metrics and scores, metrics, uptime, series (with their point scores), the Atlas Score
  trend and period, and with the 30d window the network's days, and its IP pool, place counts,
  estimates and overlap (HELD-POOL-1): a 0 is the same harm as an N/A. Its network list is
  written again at every build from the kept list's rows (CURRENT: the list id is the build's,
  as network lists live only while their build is current; mark()'s "_lists"). The measured
  networks' overlaps stay counted: as a frozen network's IPs leave a window, the pairs with it
  fall and their exclusive shares rise (network_scores.carried() does not count a kept overlap
  again). Standing pool_from is the cutoff the kept pool is from: values_from, or, for a window
  frozen before the pool was kept, the newest published build at or before values_from in which
  the network was still measured (_pools(), taken once); with none (null) the window takes its
  pool, places, lists, overlap and estimates from the current build (COUNTED) until it lifts.
  A retained build published again (netlists.restore()) derives a frozen window's list from its
  own group lists, so its place rows are that build's until the next one;
- stopped: no earlier values to keep (no published build in which the network was still
  measured); the window has no score and no rank.

The values come from the previous published build's held window, else from the newest published
build at or before the cutoff in which the network was still measured (sources()): in steady
operation the previous build, the last values published before the freeze began.

A held window is in no measured peer set: no target rank, Success x/10 (its best rate), overall,
Index Score peer, latency basket penalty, day or point score of a measured network counts its rows.
Its own ranks are held (rerank()): each headline ranking (the Index Score's and the success,
challenge and browser overalls') ranks the measured networks with every frozen network's last score;
a measured network that beats it passes it, and it never ranks above its rank at the stop; the
browser and challenge overalls rank on the values the API serves, and a frozen window keeps the
API's group bests of the build its values are from (standing_shift.py). A held window lifts once the
network is measured again and lift_coverage of the window's hours since the earlier of its first
request there and the stop hold one of its network requests (hours(), _covered()), so a network
measured again for one hour does not rank on that hour, even after a stop longer than the window,
and a young network is not held for a window it never filled. An hour an operator removed as not
measured (not_measured_hours: its data measured our own setup, not the network) counts as covered,
so a window held only by such hours lifts at the next build of a measured network and shows that
build's values, computed from the corrected data (FREEZE-FAULT-1). Every window carries
`standing`: its status (STATUSES), the network's last measurement, when the freeze began and the
cutoff its values are from.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime, timedelta

from psycopg.rows import tuple_row

from . import parts
from . import standing_shift as shift
from .netlists import network_id
from .policy import standing_settings

MEASURED, FROZEN, STOPPED = "measured", "frozen", "stopped"
STATUSES = (MEASURED, FROZEN, STOPPED)
HELD = (FROZEN, STOPPED)
# What a frozen window takes from the current build rather than from its last values: its network
# list, which the build writes again from the kept list's rows (its "_lists" members, mark()).
CURRENT = ("lists",)
# What a frozen window with no kept pool (standing pool_from null: frozen before HELD-POOL-1, with
# no retained build to take it from) still takes from the current build.
COUNTED = ("pool", "lists", "breakdown_entries", "overlap", "estimated")
# The window keys of the overall scores ranked across networks (browser_overall: per engine).
OVERALLS = ("success_overall", "challenge_overall")

# The current build's head networks that may be held now: no request in the 30d window by
# %(stop)s, or a held window.
CANDIDATES = (
    "SELECT n FROM calculated_snapshots s JOIN current_calculation USING(build_id),"
    " jsonb_array_elements(coalesce(s.payload->'networks','[]')) n"
    " WHERE coalesce((n->'windows'->'30d'->'metrics'->>'last_observed')::timestamptz<=%(stop)s,"
    " true) OR EXISTS (SELECT 1 FROM jsonb_each(n->'windows') w"
    " WHERE w.value->'standing'->>'status'=ANY(%(held)s))"
)
# The published builds at or before a cutoff, newest first, and one network of one of them.
PUBLISHED = (
    "SELECT build_id,as_of FROM calculation_builds WHERE published AND as_of<=%s "
    "ORDER BY as_of DESC,build_id DESC"
)
ENTRY = (
    "SELECT n FROM calculated_snapshots s, jsonb_array_elements(coalesce(s.payload->'networks',"
    "'[]')) n WHERE s.build_id=%s AND n->>'id'=%s"
)
# Which of some list ids still exist (a network list lives only while its build is current).
LIVE = "SELECT list_id FROM calculated_lists WHERE list_id=ANY(%s)"


def _time(value):
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def last_measured(entry):
    """The newest stored network request of a network entry: its windows' newest last_observed
    or, of a stored held window, last measurement."""
    found = []
    for w in entry["windows"].values():
        found += [w["metrics"].get("last_observed"), (w.get("standing") or {}).get("last_measured")]
    return max((_time(t) for t in found if t is not None), default=None)


def held(entry):
    """Whether a stored network entry has a held window."""
    return any((w.get("standing") or {}).get("status") in HELD for w in entry["windows"].values())


def sources(conn, as_of, config):
    """{network id: {"held": the current head's entry when it has a held window, "measured":
    {"as_of", "entry", "peers", "lists"} of the newest published build at or before as_of in which
    the network was still measured, or None, "pools": the kept pools of its frozen windows stored
    without one (_pools())}} of the networks that may be held at as_of (CANDIDATES). Earlier
    builds are read only for a network whose stop began before the current head was built."""
    limit = timedelta(hours=standing_settings(config)["freeze_after_hours"])
    if not limit:
        return {}
    cursor = conn.cursor(row_factory=tuple_row)
    params = {"stop": as_of - limit, "held": list(HELD)}
    found = {row[0]["id"]: row[0] for row in cursor.execute(CANDIDATES, params)}
    if not found:
        return {}
    builds = cursor.execute(PUBLISHED, (as_of,)).fetchall()
    out = {}
    for network, entry in found.items():
        source = {"held": entry if held(entry) else None, "measured": None}
        if not source["held"] or any(
            (w.get("standing") or {}).get("status", MEASURED) == MEASURED
            for w in entry["windows"].values()
        ):
            source["measured"] = _measured(conn, builds, network, limit)
        if source["held"]:
            source["bests"] = _refill(cursor, builds, entry)
            source["pools"] = _pools(conn, builds, network, entry, limit)
        out[network] = source
    return out


def _measured(conn, builds, network, limit, peers=True):
    """{"as_of", "entry", "peers", "lists"} of the newest of builds in which network's newest
    request was less than limit before its cutoff (peers: that build's networks of its kind;
    lists: _lists()), or None."""
    cursor = conn.cursor(row_factory=tuple_row)
    for build_id, built in builds:
        row = cursor.execute(ENTRY, (build_id, network)).fetchone()
        last = row and last_measured(row[0])
        if last is not None and built - last < limit:
            found = {"as_of": built, "entry": row[0], "lists": _lists(conn, build_id, row[0])}
            if peers:
                found["peers"] = shift.peers(cursor, build_id, row[0]["kind"])
            return found
    return None


def _pools(conn, builds, network, entry, limit):
    """{label: _measured() of the newest of builds at or before the cutoff its values are from,
    or None} of a held entry's frozen windows stored without a kept pool (frozen before
    HELD-POOL-1: no standing pool_from), so they gain one once (mark())."""
    out, found = {}, {}
    for label, w in entry["windows"].items():
        own = w.get("standing") or {}
        if own.get("status") != FROZEN or "pool_from" in own:
            continue
        since = own.get("values_from")
        if since not in found:
            older = [b for b in builds if since and b[1] <= _time(since)]
            found[since] = _measured(conn, older, network, limit, peers=False)
        out[label] = found[since]
    return out


def _lists(conn, build_id, entry):
    """{label: the list ids whose merge is the network list of that window of entry, a stored
    network entry of build_id}: its own list while it exists (a network list lives while its
    build is current, netlists.py), else the network's group lists of that build."""
    named = {label: w["lists"]["id"] for label, w in entry["windows"].items() if w.get("lists")}
    cursor = conn.cursor(row_factory=tuple_row)
    alive = {row[0] for row in cursor.execute(LIVE, (list(named.values()),))}
    if alive >= set(named.values()):
        return {label: [list_id] for label, list_id in named.items()}
    found = defaultdict(set)
    for group in parts.stream(conn, build_id, "products"):
        if network_id(group) != entry["id"]:
            continue
        for label, w in group["windows"].items():
            if w.get("lists"):
                found[label].add(w["lists"]["id"])
    return {label: sorted(ids) for label, ids in found.items()}


def _refill(cursor, builds, entry):
    """{label: its group bests (shift.bests())} of a held entry's frozen windows stored without
    them (frozen before they were kept), from the newest of builds at or before the cutoff their
    values are from (normally that build; {} when none is kept), so they are read once."""
    out = {}
    for label, w in entry["windows"].items():
        own = w.get("standing") or {}
        if own.get("status") != FROZEN or "bests" in own:
            continue
        since = own.get("values_from") and _time(own["values_from"])
        build = next((b for b, built in builds if since and built <= since), None)
        found = build is not None and shift.peers(cursor, build, entry["kind"])
        out[label] = bests(found, label) if found else {}
    return out


def bests(peers, label):
    """shift.bests() of the measured windows label of peers (one build's networks of one kind):
    the group bests a window frozen from that build keeps."""
    windows = [p["windows"].get(label) for p in peers]
    return shift.bests(
        [w for w in windows if w and (w.get("standing") or {}).get("status") not in HELD]
    )


def hours(rows, end, removed=()):
    """(the hours holding one of rows or in removed, the hours from the first of them to end) of
    a window's network rows and its hours an operator removed as not measured (removed, their
    starts: not_measured_hours), which count as covered: what mark() compares with lift_coverage."""
    found = {int(r["bucket_start"].timestamp()) // 3600 for r in rows}
    found |= {int(hour.timestamp()) // 3600 for hour in removed}
    return len(found), (math.ceil(end.timestamp() / 3600) - min(found)) if found else 0


def mark(networks, found, as_of, config):
    """Give every window of build()'s network summaries its `standing` (see the module) from
    found (sources()); a held window gains "_held", the stored window it keeps (None: stopped),
    a frozen one with a kept pool "_lists", the lists netlists.write_network_lists() merges into
    its network list (its kept rows), and a network whose 30d window is held its kept days.
    Returns the held (network id, label)."""
    settings = standing_settings(config)
    limit = timedelta(hours=settings["freeze_after_hours"])
    out = set()
    for entry in networks:
        last = last_measured(entry)
        stopped = bool(limit) and (last is None or as_of - last >= limit)
        source = found.get(entry["id"]) or {"held": None, "measured": None}
        for label, w in entry["windows"].items():
            cover = (*w.pop("_hours"), w["period"]["hours"], settings["lift_coverage"])
            kept = _kept(source, label, stopped, cover if limit else None, as_of)
            if kept is None:
                w["standing"] = _label(MEASURED, last)
                continue
            w["_held"], w["standing"] = kept[0], kept[1] | {"last_measured": last}
            if kept[3]:
                w["_lists"] = kept[3]
            out.add((entry["id"], label))
            if label == "30d":
                entry["days"] = kept[2]
    return out


def _kept(source, label, stopped, cover, as_of):
    """(the stored window kept or None, its standing, the days kept, the lists of its network
    list or None) of one window, or None when it is measured: a held window stays held while the
    network is stopped or the window is not covered (_covered(); cover None: the freeze is off);
    a measured one is held once the network is stopped. A frozen window keeps the pool of the
    build its standing's pool_from names (_pool())."""
    before = (source["held"] or {}).get("windows", {}).get(label)
    status = ((before or {}).get("standing") or {}).get("status")
    if status in HELD and (stopped or not _covered(cover, before, as_of)):
        if status == STOPPED:
            return None, dict(before["standing"]), source["held"].get("days", []), None
        own = dict(before["standing"])
        if "bests" not in own:
            own["bests"] = source.get("bests", {}).get(label, {})
        window, lists = _pool(before, own, (source.get("pools") or {}).get(label), label)
        return window, own, source["held"].get("days", []), lists
    if not stopped:
        return None
    measured = source["measured"]
    window = measured and measured["entry"]["windows"].get(label)
    if not window:
        return None, _label(STOPPED, None, as_of), [], None
    values_from = _time(measured["as_of"])
    found = bests(measured.get("peers", ()), label)
    own = _label(FROZEN, None, as_of, values_from) | {"bests": found, "pool_from": values_from}
    return window, own, measured["entry"].get("days", []), (measured.get("lists") or {}).get(label)


def _pool(before, own, found, label):
    """(the window a held frozen window keeps, the lists of its network list or None), setting
    own's pool_from: a window with a kept pool keeps its stored one and its list's rows; one
    frozen before HELD-POOL-1 takes, once, the COUNTED groups and list of found (_pools()), or
    with none (or no list there) keeps taking them from the current build (pool_from None)."""
    if "pool_from" in own:
        kept = own["pool_from"] is not None and before.get("lists")
        return before, [kept["id"]] if kept else None
    window = found and found["lists"].get(label) and found["entry"]["windows"].get(label)
    own["pool_from"] = _time(found["as_of"]) if window else None
    if not window:
        return before, None
    taken = {k: window[k] for k in COUNTED if k in window and k != "lists"}
    return before | taken, found["lists"].get(label)


def _covered(cover, held, as_of):
    """Whether a held window (held: the stored one) is covered again: its hours with a network
    request (cover: hours(), the window's hours and lift_coverage) reach lift_coverage of its
    hours since the earlier of its first request and the stop (the kept values' newest request,
    else the freeze's start), at most the window's. The stopped hours count as uncovered, so a
    window whose rows all came after a stop longer than it does not lift on its first hour back."""
    if cover is None:
        return True
    measured, span, hours, share = cover
    found = [held["standing"].get("frozen_since"), held["metrics"].get("last_observed")]
    found = [_time(t) for t in found if t is not None]
    if found:
        back = math.ceil((as_of - min(found)).total_seconds() / 3600)
        span = max(span, min(hours, back))
    return measured >= share * span


def _label(status, last, since=None, values_from=None):
    return {
        "status": status,
        "last_measured": last,
        "frozen_since": since,
        "values_from": values_from,
    }


def kept_overlaps(networks, previous, label):
    """The ids of networks whose window label is frozen with a kept pool in previous (a stored
    head) and held now (mark()'s "_held"): their overlap is the kept one, not a count."""
    now = {n["id"] for n in networks if (n.get("windows", {}).get(label) or {}).get("_held")}
    out = set()
    for entry in previous["networks"]:
        own = (entry.get("windows", {}).get(label) or {}).get("standing") or {}
        if entry["id"] in now and own.get("status") == FROZEN and own.get("pool_from"):
            out.add(entry["id"])
    return out


def live(networks):
    """Each network with only its measured windows (shared, not copied): the peers of every
    measured score."""
    return [
        entry | {"windows": {k: w for k, w in entry["windows"].items() if "_held" not in w}}
        for entry in networks
    ]


def hold(networks, previous):
    """Put each held window's kept values in place (see the module), once network.attach() has
    scored the measured windows, and rank the frozen windows' last scores with the measured ones
    (rerank()). previous is parts.previous(): a frozen Index Score's previous rank is the
    previous build's."""
    old = {n["id"]: n["windows"] for n in (previous or {}).get("networks", ())}
    for entry in networks:
        for label, w in list(entry["windows"].items()):
            if "_held" not in w:
                continue
            kept = w.pop("_held")
            if kept is None:  # stopped: its current figures without what scoring would consume
                _internal(w)
                continue
            current = COUNTED if w["standing"].get("pool_from") is None else CURRENT
            frozen = {k: v for k, v in kept.items() if k not in current}
            frozen |= {k: w[k] for k in current if k in w} | {"standing": w["standing"]}
            balanced = (frozen.get("scores") or {}).get("balanced")
            if balanced:
                before = old.get(entry["id"], {}).get(label, {}).get("scores", {})
                balanced["previous_rank"] = (before.get("balanced") or {}).get("rank")
            entry["windows"][label] = frozen
    rerank(networks)


def rerank(networks):
    """Rank every headline score of each kind and window over the measured and frozen windows
    (place()): the Index Score by its rule (window_scoring.rank(): ties share the best rank), the
    overalls by theirs (ties share the average rank, with ranked_of). The browser and challenge
    overalls rank on the values the API serves (served()), so a rank and its served score always
    agree (standing_shift.py)."""
    peers = {}
    for entry in networks:
        for label, w in entry["windows"].items():
            own = w.get("standing") or {}
            frozen = own.get("status") == FROZEN
            for key, score in _headline(w):
                member = (score, frozen, own.get("bests") or {})
                peers.setdefault((entry["kind"], label, key), []).append(member)
    for (_, _, key), members in peers.items():
        if not any(frozen for _, frozen, _ in members):
            continue
        balanced = key == "balanced"
        live = [s for s, frozen, _ in members if not frozen and _eligible(s, balanced)]
        held = [(s, b) for s, frozen, b in members if frozen and s.get("rank") is not None]
        value = shift.served(key, live, held)
        place(live, [(s, s["rank"]) for s, _ in held], not balanced, value)


def _headline(window):
    """(key, score object) of a window's ranked scores: the balanced Index Score, each overall's
    and each browser engine's overall success score."""
    balanced = (window.get("scores") or {}).get("balanced")
    if balanced:
        yield "balanced", balanced
    for key in OVERALLS:
        if window.get(key):
            yield key, window[key]
    for engine, found in (window.get("browser_overall") or {}).items():
        if found.get("success"):
            yield f"browser:{engine}", found["success"]


def _eligible(score, balanced):
    if score.get("score") is None:
        return False
    return score.get("state") in ("ready", "retained") if balanced else True


def place(live, kept, average, value=None):
    """Rank live (score objects with a score) and kept ((score object, its rank at the stop)) in
    place by value ({id(score object): value}, served(); default: their scores): live highest
    first; each kept one inserted after every value above its own and never above its rank at
    the stop. Adjacent equal values share the best (average: the mean) of their places; a kept
    one never ranks better than its rank at the stop. average also sets ranked_of. Fewer than two
    (Index Score) or none (overall) change no rank."""
    value = value or {}
    of = {id(s): value.get(id(s), s["score"]) for s in [*live, *(s for s, _ in kept)]}
    order = sorted(live, key=lambda s: -of[id(s)])
    floors = {}
    for score, at in sorted(kept, key=lambda k: k[1]):
        above = sum(of[id(other)] > of[id(score)] for other in order)
        order.insert(min(max(int(at) - 1, above), len(order)), score)
        floors[id(score)] = at
    if len(order) < (1 if average else 2):
        return
    ranks = _adjacent([of[id(s)] for s in order], average)
    for s, rank in zip(order, ranks, strict=True):
        s["rank"] = max(rank, floors.get(id(s), rank))
        if average:
            s["ranked_of"] = len(order)


def _adjacent(values, average):
    """Each position's rank (1 the first) where runs of adjacent equal values share their best
    (average: mean) place."""
    ranks, start = [], 0
    while start < len(values):
        end = start
        while end + 1 < len(values) and values[end + 1] == values[start]:
            end += 1
        rank = (start + end) / 2 + 1 if average else start + 1
        ranks += [rank] * (end - start + 1)
        start = end + 1
    return ranks


def _internal(window):
    """Remove the window's and its series points' internal keys ("_..."), which only the
    measured windows' scoring consumes."""
    for key in [k for k in window if k.startswith("_")]:
        del window[key]
    for point in window.get("series", ()):
        for key in [k for k in point if k.startswith("_")]:
            del point[key]
