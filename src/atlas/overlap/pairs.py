"""The preview's pair rows (OVERLAP-EST-10): for each network window and each peer when exactly one
of the two is limited in the window, the share of the network's IPs the peer also saw (ours) and
of the peer's IPs the network saw (theirs), as published, as counted and as
estimate.serve_pairs serves them.

The checks, each a failed line in the preview, with the release gate's rules (OVERLAP-EST-15):

- counted equals published under the shares' rule (exactly when the head keeps its counted peer
  rows in `overlap.counted.peers`), except in a carried window (a 7d or 30d overlap counted
  before the head, preview.py): its rows are compared only with `--strict`;
- every served share is in [0, 1] and not below its counted value by more than half an IP of the
  row's pool (ips_ours for ours, ips_theirs for theirs): a served theirs is
  shared / round(shared / theirs), which rounding the peer's pool to whole IPs moves by at most
  0.5 * theirs / ips_theirs;
- one side's served ours is the other side's served theirs, within what rounding the rows to
  whole IPs allows;
- a limited network's served ips_ours is its counted pool."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable

from . import estimate

EXACT = 1e-9  # the float noise a share comparison ignores
STAGES = ("published", "counted", "served")
COLUMNS = (
    ("network", "provider"),
    ("peer", "peer"),
    ("kind", "kind"),
    ("range", "range"),
    *((f"{side} {stage}", f"{side}_{stage}") for side in ("ours", "theirs") for stage in STAGES),
)


def counted_peers(combos: Counter, provider: str, order: list[str]) -> tuple[int, list[dict]]:
    """(provider's IPs, its counted peer rows) of one kind and range's combinations
    {frozenset(providers): IPs}, the peers in order."""
    totals, shared = Counter(), Counter()
    for providers, ips in combos.items():
        totals.update(dict.fromkeys(providers, ips))
        if provider in providers:
            shared.update(dict.fromkeys(providers - {provider}, ips))
    ips = totals[provider]
    rows = [
        {"provider": p, "product_id": None, "shared_ips": shared[p], "ips_ours": ips}
        | {"ips_theirs": totals[p]}
        for p in order
        if shared[p]
    ]
    return ips, rows


def _shares(row: dict | None) -> tuple[float, float]:
    """(ours, theirs) of a peer row; no row shares nothing."""
    if row is None or not row["shared_ips"]:
        return 0.0, 0.0
    return row["shared_ips"] / row["ips_ours"], row["shared_ips"] / row["ips_theirs"]


def _row(w, peer: str, published, counted, served) -> dict:
    found = {"provider": w.provider, "peer": peer, "kind": w.kind, "range": w.label}
    for stage, row in zip(STAGES, (published, counted, served), strict=True):
        found["ours_" + stage], found["theirs_" + stage] = _shares(row)
    found["ips_ours"] = served and served["ips_ours"]
    found["ips_theirs"] = served and served["ips_theirs"]
    return found


def half_ip(ips: int | None) -> float:
    """The share half an IP of a pool of ips is, plus the float noise; EXACT without a pool."""
    return (0.5 / ips if ips else 0.0) + EXACT


def _problems(row: dict, tolerance: float | None, pool: int | None) -> list[str]:
    """The failed checks of one pair row; tolerance None (a carried window) skips counted
    against published."""
    where = f"{row['provider']} toward {row['peer']} {row['kind']} {row['range']}"
    found = []
    for side in ("ours", "theirs"):
        published, counted, served = (row[f"{side}_{stage}"] for stage in STAGES)
        if tolerance is not None and abs(counted - published) > tolerance:
            found.append(f"{where}: {side} counted {counted} but published {published}")
        if not 0 <= served <= 1:
            found.append(f"{where}: {side} served {served} is not in [0, 1]")
        if counted - served > half_ip(row[f"ips_{side}"]):
            found.append(f"{where}: {side} served {served} is below counted {counted}")
    if pool is not None and row["ips_ours"] not in (None, pool):
        found.append(f"{where}: ips_ours {row['ips_ours']} is not the counted pool {pool}")
    return found


def window_rows(w, combos: Counter, order, settings, tolerance) -> tuple[list[dict], list[str]]:
    """The pair rows of one network window and their failed checks."""
    limits = estimate.limited(settings, w.kind, w.since, w.until)
    if not limits:
        return [], []
    ips, counted = counted_peers(combos, w.provider, order)
    products = {p: (None, 0) for p in order}
    served = estimate.serve_pairs(
        settings, counted, w.provider, w.kind, (w.since, w.until, w.hours), ips, products
    )
    block = w.overlap.get("counted") or {}
    published = block.get("peers") if block.get("peers") is not None else w.overlap.get("peers")
    allowed = tolerance(w)
    if allowed is not None and block.get("peers") is not None:
        allowed = EXACT
    rows, problems = [], []
    by = [{r["provider"]: r for r in found or ()} for found in (published, counted, served)]
    for peer in order:
        if peer == w.provider or (peer in limits) == (w.provider in limits):
            continue
        if not any(peer in rows_by for rows_by in by):
            continue
        rows.append(_row(w, peer, *(rows_by.get(peer) for rows_by in by)))
        pool = ips if w.provider in limits else None
        problems += _problems(rows[-1], allowed, pool)
    return rows, problems


def symmetry(rows: list[dict]) -> list[str]:
    """One side's served ours against the other side's served theirs, within rounding: half an
    IP of this side's pool plus half an IP of the other side's ips_theirs."""
    by = {(r["kind"], r["range"], r["provider"], r["peer"]): r for r in rows}
    problems = []
    for (kind, label, provider, peer), row in by.items():
        other = by.get((kind, label, peer, provider))
        if other is None or not row["ips_ours"] or not other["ips_theirs"]:
            continue
        allowed = half_ip(row["ips_ours"]) + half_ip(other["ips_theirs"])
        if abs(row["ours_served"] - other["theirs_served"]) > allowed:
            problems.append(
                f"{provider} toward {peer} {kind} {label}: served ours {row['ours_served']} but "
                f"{peer}'s served theirs {other['theirs_served']}"
            )
    return problems


def compare(windows, combos: dict, settings, tolerance: Callable) -> tuple[list[dict], list[str]]:
    """(the pair rows, the failed checks) of windows against combos {(hours, kind): Counter};
    tolerance(window) is counted's allowed difference from published, None to skip it."""
    rows, problems = [], []
    for w in windows:
        order = [v.provider for v in windows if (v.hours, v.kind) == (w.hours, w.kind)]
        found = window_rows(w, combos.get((w.hours, w.kind), Counter()), order, settings, tolerance)
        rows += found[0]
        problems += found[1]
    return rows, problems + symmetry(rows)
