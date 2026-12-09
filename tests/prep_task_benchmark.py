"""LOOP-IO-1 proof, not a test: the unloaded time of one upload CPU pool task for a pulse upload.

    uv run --no-editable python tests/prep_task_benchmark.py [uploads] [requests]

One worker, no load generator, no TLS, no database: one pulse upload (`requests` requests, as
tests/upload_burst.py makes them, about 8 KB) is sent through the pool `uploads` times, one at a
time, as the switch at 0 does it (the archive extracted and checked on a thread, then the
re-enrichment task) and as ATLAS_UPLOAD_PREP_POOL=1 does it (one task: write, hash, extract,
check, re-enrich). Each pool task is timed from the event loop (submit to answer), so the time
includes the trip to the worker and back. N workers serve about N / mean task time uploads a
second. Prints one JSON line.
"""

import asyncio
import json
import secrets
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from dbip_fakes import DE, US, tiny_mmdb  # noqa: E402
from malloc_soak import RandomIPs  # noqa: E402
from storage_cases import enrichment, measurement  # noqa: E402

from atlas.orchestrator import upload_prep  # noqa: E402
from atlas.orchestrator.archive import pack  # noqa: E402
from atlas.orchestrator.cpu_pool import CpuPool  # noqa: E402


def stats(times: list[float]) -> dict:
    ordered = sorted(times)
    return {
        "mean_ms": round(statistics.fmean(times) * 1000, 2),
        "p50_ms": round(ordered[len(ordered) // 2] * 1000, 2),
        "p99_ms": round(ordered[int(0.99 * (len(ordered) - 1))] * 1000, 2),
        "max_ms": round(ordered[-1] * 1000, 2),
    }


async def before(pool: CpuPool, root: Path, body: bytes, job: dict, uploads: int) -> dict:
    """The switch at 0: extraction and checks on a thread (untimed here: no pool slot), then the
    re-enrichment task, timed."""
    times, threads = [], []
    for _ in range(uploads):
        folder = Path(tempfile.mkdtemp(dir=root))
        (folder / upload_prep.ARCHIVE).write_bytes(body)
        args = upload_prep.Job(str(folder), None, enrich=False, **job)
        began = time.perf_counter()
        await asyncio.to_thread(upload_prep.prepare, args)
        threads.append(time.perf_counter() - began)
        began = time.perf_counter()
        await pool.reenrich(folder / upload_prep.RUN)
        times.append(time.perf_counter() - began)
    return {"pool_task": stats(times), "thread_extract_and_check": stats(threads)}


async def after(pool: CpuPool, root: Path, body: bytes, job: dict, uploads: int) -> dict:
    """ATLAS_UPLOAD_PREP_POOL=1: the one combined task, timed."""
    times = []
    for _ in range(uploads):
        folder = root / f"after-{secrets.token_hex(8)}"
        args = upload_prep.Job(str(folder), body, enrich=True, **job)
        began = time.perf_counter()
        result = await pool.prepare(args)
        times.append(time.perf_counter() - began)
        assert result["summary"] is not None and result["enrichment"] is None, result
    return {"pool_task": stats(times)}


async def main(uploads: int, requests: int) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        mmdb = root / "manager.mmdb"
        mmdb.write_bytes(tiny_mmdb(US, DE))
        run = await measurement(root / "run", requests=requests, transport_factory=RandomIPs)
        enrichment(run, release="b" * 64)
        body = pack(run, root / "run.tar.gz").read_bytes()
        summary = json.loads((run / "summary.json").read_text())
        config = summary["config"]
        job = {
            "sent": None,
            "bounds": (1 << 30, 10_000_000),
            "node": {"provider": config["provider"], "product": config["product"]},
            "run": {"target_id": summary["target"]["id"]},
        }
        assert summary.get("pool_eligible"), "the run must be re-enriched"
        pool = CpuPool(1, mmdb)
        try:
            await pool.call(None, len, b"")  # the worker spawned and its file opened
            for _ in range(20):  # warm both paths
                await before(pool, root, body, job, 1)
                await after(pool, root, body, job, 1)
            result = {"uploads": uploads, "requests": requests, "body_bytes": len(body)}
            result["before"] = await before(pool, root, body, job, uploads)
            result["after"] = await after(pool, root, body, job, uploads)
        finally:
            pool.close()
    mean = result["after"]["pool_task"]["mean_ms"] / 1000
    result["after_tasks_per_s_per_worker"] = round(1 / mean, 1)
    result["after_tasks_per_s_4_workers"] = round(4 / mean, 1)
    print(json.dumps(result))


if __name__ == "__main__":
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 500
    asyncio.run(main(count, int(sys.argv[2]) if len(sys.argv) > 2 else 50))
