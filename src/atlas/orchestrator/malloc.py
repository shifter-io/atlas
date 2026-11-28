"""ORCH-MEM-2: glibc's allocator, measured and trimmed.

On 27-28 Nov 2026 the orchestrator's anonymous memory grew from 670 to 1,131 MB in 14 hours
while every structure the gauge logs and Python's allocated blocks (about 2.05 million) stayed
flat: the growth was in glibc's malloc, not in an object we keep. It rose in steps, at the
hours whose upload burst was the largest. A burst holds hundreds of TLS connections and
imports at once (the imports in the default executor's 32 threads, each with a malloc arena of
its own); when it ends, malloc keeps the memory it freed for the next one. In a soak of 400
uploads at once over TLS, malloc held 26 MB in use and 297 MB free; malloc_trim(0) after each
round kept the process at about 110 MB of anonymous memory instead of 370.

`stats()` reads glibc's own count of what malloc holds (mallinfo2, every arena) and `trim()`
gives the free pages back to the system (malloc_trim(0)); the job `memory` does both every 5
minutes (memory.py). Off glibc (macOS, musl) both do nothing.

ORCH-MEM-3: after the trim, the memory left after each burst still rose on 28 Nov 2026 (anonymous
445, 478, 502 MB after three bursts) while malloc_free_mb rose faster (246, 322, 374 MB): most
of that is the main heap's address space, whose free pages the trim had already given back
(its size 451 -> 502 MB while its resident part fell 216 -> 198 MB). What the process held
grew in the thread arenas. A 72-hour soak with real-sized DB-IP records showed it: with glibc's
default, 31 thread arenas, each keeping its own fragments, grew in steps from 29 to 109 MB
resident before levelling off at about hour 55; with MALLOC_ARENA_MAX=4 (the orchestrator
unit sets it) the process was flat from hour 11 at about 235 MB instead of 325. `heaps()` logs
the resident part of the main heap and of the thread arenas, so the log shows which one grows.
"""

from __future__ import annotations

import ctypes
from pathlib import Path
from typing import Any

MB = 1 << 20
SMAPS = Path("/proc/self/smaps")
HEAP_MAX = 64 << 20  # a thread arena's heap is a reservation at a 64 MB boundary (64-bit glibc)


class _Mallinfo2(ctypes.Structure):
    """glibc's struct mallinfo2 (glibc 2.33 and later): every field a size_t."""

    _fields_ = [
        (name, ctypes.c_size_t)
        for name in (
            "arena",  # bytes taken from the system with brk/sbrk, every arena
            "ordblks",
            "smblks",
            "hblks",
            "hblkhd",  # bytes in blocks of their own (mmap)
            "usmblks",
            "fsmblks",
            "uordblks",  # bytes in use in the arenas
            "fordblks",  # bytes free in the arenas, resident or already given back
            "keepcost",
        )
    ]


def load() -> Any | None:
    """The process's C library when it is glibc with mallinfo2 and malloc_trim, else None."""
    try:
        libc = ctypes.CDLL(None)  # the C library this Python is linked with
        info, trim_ = libc.mallinfo2, libc.malloc_trim
    except (OSError, AttributeError):
        return None
    info.restype, info.argtypes = _Mallinfo2, []
    trim_.restype, trim_.argtypes = ctypes.c_int, [ctypes.c_size_t]
    return libc


LIBC = load()


def stats(libc: Any | None = LIBC) -> dict[str, int]:
    """What malloc holds in MB: in use (malloc_used_mb) and free inside its arenas
    (malloc_free_mb); {} off glibc. In use rising with time is a leak. Free counts the pages a
    trim already gave back too (still malloc's, no longer resident): what trim() frees shows as
    the job's trimmed_mb and in anon_mb, not here."""
    if libc is None:
        return {}
    info = libc.mallinfo2()
    return {
        "malloc_used_mb": (info.uordblks + info.hblkhd) // MB,
        "malloc_free_mb": info.fordblks // MB,
    }


def trim(libc: Any | None = LIBC) -> bool:
    """Give the free pages of every arena back to the system (malloc_trim(0)): True when some
    were, False when none or off glibc. ctypes releases the GIL for the call."""
    return bool(libc is not None and libc.malloc_trim(0))


def heaps(smaps: Path = SMAPS) -> dict[str, int]:
    """What of malloc's heaps is resident, in MB (Linux /proc/self/smaps; {} without it): the
    main arena's ([heap], the main thread's: the event loop's TLS and requests) and the thread
    arenas' (anonymous mappings that start at a 64 MB boundary: the default executor's imports),
    and how many thread-arena heaps there are. malloc_free_mb counts pages a trim gave back;
    these count only what the process still holds. A large block malloc mmapped on its own can
    also start at 64 MB (it is unmapped when freed, so only a reading during a burst can count
    it); glibc's heaps carry no flag of their own in smaps (no `nr` on production's)."""
    try:
        text = smaps.read_text()
    except OSError:
        return {}
    rss = {"malloc_heap_rss_mb": 0, "malloc_arenas_rss_mb": 0}
    count, key = 0, None
    for line in text.splitlines():
        field = line.split()
        if not field:
            continue
        if not field[0].endswith(":"):  # a mapping: range, perms, offset, device, inode, name
            name = field[5] if len(field) > 5 else ""
            start = int(field[0].partition("-")[0], 16)
            key = "malloc_heap_rss_mb" if name == "[heap]" else None
            if not name and start % HEAP_MAX == 0:
                key, count = "malloc_arenas_rss_mb", count + 1
        elif field[0] == "Rss:" and key is not None:
            rss[key] += int(field[1])  # kB
    return {k: v // 1024 for k, v in rss.items()} | {"malloc_arena_heaps": count}
