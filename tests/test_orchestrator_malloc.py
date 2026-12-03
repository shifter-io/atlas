"""ORCH-MEM-2: the memory job reads glibc's malloc and gives its free pages back to the system.
ORCH-MEM-3: it also logs what of malloc's main heap and thread arenas is resident."""

import logging
import threading
from pathlib import Path
from typing import Any

import pytest
from orchestrator_cases import query, set_setting

from atlas.orchestrator import malloc, memory
from atlas.orchestrator.memory import MemoryGauge, resident

pytest_plugins = ["test_storage", "admin_cases"]

GLIBC = pytest.mark.skipif(malloc.LIBC is None, reason="glibc's malloc only (CI runs on Linux)")


class FakeLibc:
    def __init__(self, gave_back=1):
        self.trims, self.gave_back = [], gave_back

    def mallinfo2(self):
        return malloc._Mallinfo2(uordblks=30 << 20, hblkhd=10 << 20, fordblks=500 << 20)

    def malloc_trim(self, pad):
        self.trims.append(pad)
        return self.gave_back


def test_stats_are_in_use_and_free_in_mb():
    assert malloc.stats(FakeLibc()) == {"malloc_used_mb": 40, "malloc_free_mb": 500}


def test_trim_trims_every_arena_and_says_whether_it_gave_back():
    libc = FakeLibc()
    assert malloc.trim(libc) is True and libc.trims == [0]
    assert malloc.trim(FakeLibc(gave_back=0)) is False


def test_off_glibc_nothing_is_read_or_trimmed(monkeypatch):
    assert malloc.stats(None) == {} and malloc.trim(None) is False

    class NoMalloc:  # musl, macOS: no mallinfo2
        pass

    monkeypatch.setattr(malloc.ctypes, "CDLL", lambda name: NoMalloc())
    assert malloc.load() is None


def mapping(start: int, size_kb: int, rss_kb: int, name: str = "", perms: str = "rw-p") -> str:
    """One /proc/<pid>/smaps entry."""
    head = f"{start:012x}-{start + size_kb * 1024:012x} {perms} 00000000 00:00 0"
    fields = ["Size", "KernelPageSize", "Rss", "Pss", "Anonymous"]
    values = [size_kb, 4, rss_kb, rss_kb, rss_kb]
    lines = [f"{head}          {name}".rstrip()] + [
        f"{field}:{value:>16} kB" for field, value in zip(fields, values, strict=True)
    ]
    return "\n".join(lines + ["VmFlags: rd wr mr mw me ac"]) + "\n"


def test_heaps_split_the_main_heap_from_the_thread_arenas(tmp_path):
    arena = 0x7F00_0000_0000  # at a 64 MB boundary, as glibc reserves a thread arena's heap
    smaps = tmp_path / "smaps"
    smaps.write_text(
        mapping(0x5600_0000_1000, 400 * 1024, 200 * 1024, "[heap]")
        + mapping(arena, 30 * 1024, 20 * 1024)
        + mapping(arena + 30 * 1024 * 1024, 34 * 1024, 0, perms="---p")  # the reserved rest
        + mapping(arena + 64 * 1024 * 1024, 10 * 1024, 5 * 1024 + 512)
        + "\n"  # a blank line is skipped
        + mapping(0x7F10_0000_1000, 1024, 1024)  # Python's arenas, mmapped blocks
        + mapping(arena + 128 * 1024 * 1024, 1_300_000, 900_000, "/srv/dbip-full.mmdb", "r--s")
    )
    assert malloc.heaps(smaps) == {
        "malloc_heap_rss_mb": 200,
        "malloc_arenas_rss_mb": 25,
        "malloc_arena_heaps": 2,
    }
    assert malloc.heaps(tmp_path / "missing") == {}  # off Linux


@GLIBC
def test_on_glibc_the_process_malloc_is_read():
    found = malloc.stats()
    assert found["malloc_used_mb"] > 0 and found["malloc_free_mb"] >= 0
    measured = MemoryGauge().measure()
    assert "malloc_used_mb" in measured and measured["malloc_heap_rss_mb"] >= 0


def fragment(megabytes: int) -> list[bytes]:
    """In a thread of its own (its own arena, as an import in the default executor), allocate
    `megabytes` of 1 kB blocks and keep one in 64: the rest is freed but stays with the process,
    held between the kept ones."""
    kept: list[bytes] = []

    def work() -> None:
        blocks = [bytes(1000) for _ in range(megabytes * 1000)]
        kept.extend(blocks[::64])

    thread = threading.Thread(target=work)
    thread.start()
    thread.join()
    return kept


def in_main_heap(address: int, maps: Path = Path("/proc/self/maps")) -> bool:
    """Whether `address` is in the main arena's heap ([heap]), not in a thread arena."""
    for line in maps.read_text().splitlines():
        if line.endswith("[heap]"):
            start, _, end = line.split()[0].partition("-")
            return int(start, 16) <= address < int(end, 16)
    return False


@GLIBC
async def test_the_job_gives_the_memory_a_burst_freed_back_to_the_system(db, caplog, monkeypatch):
    """FLAKY-MALLOC-1: measured in what /proc/self/status counts, never against an absolute
    arena floor read from smaps. heaps() finds a thread-arena heap by its mapping starting at a
    64 MB boundary; the kernel merges a heap with an anonymous mapping that ends where it starts
    (a pymalloc arena, another thread's block), and that heap's resident part is then not
    counted: on tier1 a 200 MB burst read 142-148 MB against a floor of 150."""
    malloc.trim()  # what earlier tests freed goes first: what the job gives back is the burst's
    kept = fragment(200)
    assert not in_main_heap(id(kept[0]))  # a thread arena's, as an executor import's
    held = resident()["anon_mb"]
    order: list[Any] = []
    real_trim, real_heaps = malloc.trim, malloc.heaps
    monkeypatch.setattr(malloc, "trim", lambda: order.append("trim") or real_trim())
    monkeypatch.setattr(malloc, "heaps", lambda: order.append(real_heaps()) or order[-1])
    with caplog.at_level(logging.INFO, logger=memory.__name__):
        found = await MemoryGauge().check(db)
    # 200 MB of 1 kB blocks with one in 64 kept: about 197 MB freed in 63 kB gaps, nearly all
    # of it whole pages (188-192 MB given back on a test server); half the burst leaves the
    # margin for what other threads allocate meanwhile.
    assert found["trimmed_mb"] >= 100, (held, found)
    assert found["anon_mb"] <= held - 100 and resident()["anon_mb"] <= held - 100, (held, found)
    # The heaps logged are read after the trim, not the measure's from before it.
    assert order[1] == "trim" and found.items() >= order[2].items(), (order, found)
    assert f"malloc_arenas_rss_mb={found['malloc_arenas_rss_mb']}" in caplog.text
    assert f"trimmed_mb={found['trimmed_mb']}" in caplog.text
    assert len(kept) == 3125  # still alive: only the free pages went


async def test_with_trimming_off_the_job_only_measures(db, monkeypatch):
    libc = FakeLibc()
    real = malloc.trim
    monkeypatch.setattr(malloc, "trim", lambda: real(libc))
    await set_setting(db, "orchestrator.memory_trim", False)
    found = await MemoryGauge().check(db)
    assert "trimmed_mb" not in found and libc.trims == []


async def test_the_alert_compares_the_memory_left_after_the_trim(database, db, monkeypatch):
    readings = iter([{"rss_mb": 5000, "anon_mb": 4000}, {"rss_mb": 3000, "anon_mb": 2000}])
    monkeypatch.setattr(memory, "resident", lambda: next(readings))
    monkeypatch.setattr(malloc, "trim", lambda: True)
    found = await MemoryGauge().check(db)  # the default limit, 4096 MB
    assert (found["rss_mb"], found["anon_mb"], found["trimmed_mb"]) == (3000, 2000, 2000)
    assert query(database, "SELECT count(*) FROM alerts") == [(0,)]
