"""The build's `timing: calculate windows` line (CALC-TIME-1): for each window length, what became
of its windows and the bucket rows a build reads for it. It makes no figure of the build, so it is
not one of calculator.SOURCES.
"""

from __future__ import annotations

import time
from bisect import bisect_left
from collections import Counter
from datetime import timedelta

from .. import timing


def label(hours):
    """A window's name in the line, as in the payload: 24h, 7d, 30d."""
    return f"{hours}h" if hours <= 24 else f"{hours // 24}d"


def show(source, buckets, windows):
    """Print the line of an incremental.Incremental's windows (hours): the group windows whose
    stored list is reused (hit), the ones that keep the current build's list (carried,
    carried_lists.py), the others, counted again (missed), and the bucket rows (buckets, by
    bucket_start) from the window's start on (rows)."""
    began, detail = time.monotonic(), {}
    hit = Counter(hours for _, hours in source.hits)
    carried = Counter(hours for _, hours in source.carried)
    missed = Counter(hours for found in source.missed.values() for hours in found)
    for hours in sorted(windows):
        name, since = label(hours), source.as_of - timedelta(hours=hours)
        detail[f"hit_{name}"] = hit[hours]
        detail[f"missed_{name}"] = missed[hours] - carried[hours]
        detail[f"carried_{name}"] = carried[hours]
        rows = len(buckets) - bisect_left(buckets, since, key=lambda b: b["bucket_start"])
        detail[f"rows_{name}"] = rows
    timing.line("calculate", "windows", time.monotonic() - began, **detail)
