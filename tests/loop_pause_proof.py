"""PROC-OFFLOAD-1 proof, not a test: the event loop's longest pause while one large pulse run is
re-enriched with the manager's DB-IP file in a thread (as before) and in the CPU pool (now).

    uv run --no-editable python tests/loop_pause_proof.py [rows]

A probe in the loop sleeps 10 ms at a time (its longest overshoot is the longest pause) and times
100 loop iterations in a row: each iteration's select() lets the GIL go, and getting it back
from a CPU-bound thread takes up to the 5-ms switch interval, the convoy that stalled the
scheduler on 6 Dec 2026. Prints one JSON line per mode.
"""

import asyncio
import gzip
import hashlib
import json
import os
import random
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from dbip_fakes import DE, US, tiny_mmdb  # noqa: E402
from storage_cases import measurement  # noqa: E402

from atlas.enrichment import SharedEnricher  # noqa: E402
from atlas.orchestrator.cpu_pool import CpuPool  # noqa: E402


async def large_run(root: Path, rows: int) -> Path:
    """A pulse run directory whose IP artifact has `rows` rows of random exit IPs."""
    directory = await measurement(root / "run", requests=3)
    source = directory / "ips.jsonl.gz"
    with gzip.open(source, "rt") as stream:
        template = json.loads(stream.readline())
    rng = random.Random(1528)
    with gzip.open(source, "wt") as out:
        for _ in range(rows):
            ip = ".".join(str(rng.randrange(1, 255)) for _ in range(4))
            out.write(json.dumps(template | {"ip": ip}) + "\n")
    summary = json.loads((directory / "summary.json").read_text())
    summary["artifacts"]["ips"]["rows"] = rows
    summary["artifacts"]["ips"]["sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
    (directory / "summary.json").write_text(json.dumps(summary))
    return directory


async def probe(stop: asyncio.Event, result: dict) -> None:
    pause = burst = 0.0
    while not stop.is_set():
        began = time.perf_counter()
        await asyncio.sleep(0.01)
        pause = max(pause, time.perf_counter() - began - 0.01)
        began = time.perf_counter()
        for _ in range(100):
            await asyncio.sleep(0)
        burst = max(burst, time.perf_counter() - began)
    result["longest_pause_ms"] = round(pause * 1000, 1)
    result["hundred_iterations_ms"] = round(burst * 1000, 1)


async def measured(mode: str, work) -> None:
    stop, result = asyncio.Event(), {}
    task = asyncio.ensure_future(probe(stop, result))
    began = time.perf_counter()
    report = await work()
    elapsed = time.perf_counter() - began
    stop.set()
    await task
    print(json.dumps({"mode": mode, "rows": report["rows"], "work_s": round(elapsed, 1)} | result))


async def main(rows: int) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        mmdb = root / "manager.mmdb"
        mmdb.write_bytes(tiny_mmdb(US, DE))
        directory = await large_run(root, rows)
        await measured("idle", lambda: asyncio.sleep(3, {"rows": 0}))
        shared = SharedEnricher(mmdb)
        await measured("thread", lambda: asyncio.to_thread(shared.reenrich, directory))
        shared.close()
        pool = CpuPool(2, mmdb)
        try:
            await pool.call(None, os.getpid)  # the worker spawned before the measure
            await measured("process pool", lambda: pool.reenrich(directory))
        finally:
            pool.close()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 300_000))
