"""ORCH-MEM-3's soak server: the orchestrator app over TLS with 32 default-executor threads.

Serves the real app (build_app, no scheduler) on --port over HTTPS and adds two routes for the
driver: POST /soak/trim runs the job `memory` (measure, malloc_trim, log) as production does
every 5 minutes; GET /soak/stats returns mallinfo2, glibc's per-arena malloc_info and the
resident part of the main heap and of the thread arenas (malloc.heaps).
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

from aiohttp import web

from atlas.orchestrator import malloc
from atlas.orchestrator.api import DB_KEY
from atlas.orchestrator.app import build_app, server_tls, start_sites
from atlas.orchestrator.memory import GAUGE_KEY, resident

MB = 1 << 20
HEAP = re.compile(r'<heap nr="(\d+)">(.*?)</heap>', re.S)


def _size(body: str, tag: str, kind: str) -> int:
    """The size of malloc_info's <total type=kind> or <system type=kind> in one heap."""
    m = re.search(rf'<{tag} type="{kind}"[^>]*? size="(\d+)"', body)
    return int(m.group(1)) if m else 0


def malloc_info() -> list[dict]:
    """glibc's malloc_info(0, f): per arena its size (system current), free in bins (fast +
    rest), mmapped-in heaps count; MB."""
    libc = ctypes.CDLL(None)
    libc.open_memstream.restype = ctypes.c_void_p
    pointers = [ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(ctypes.c_size_t)]
    libc.open_memstream.argtypes = pointers
    libc.malloc_info.argtypes = [ctypes.c_int, ctypes.c_void_p]
    libc.fclose.argtypes = [ctypes.c_void_p]
    buf, size = ctypes.c_char_p(), ctypes.c_size_t()
    stream = libc.open_memstream(ctypes.byref(buf), ctypes.byref(size))
    libc.malloc_info(0, stream)
    libc.fclose(stream)
    text = ctypes.string_at(buf, size.value).decode()
    libc.free.argtypes = [ctypes.c_void_p]
    libc.free(ctypes.cast(buf, ctypes.c_void_p))
    arenas = []
    for nr, body in HEAP.findall(text):
        free = _size(body, "total", "fast") + _size(body, "total", "rest")
        current = _size(body, "system", "current")
        arenas.append(
            {
                "nr": int(nr),
                "size_mb": round(current / MB, 1),
                "free_mb": round(free / MB, 1),
                "used_mb": round((current - free) / MB, 1),
                "frag": round(free / current, 3) if current else 0,
            }
        )
    return arenas


def stats(_: web.Request | None = None) -> dict:
    arenas = malloc_info()
    return (
        resident()
        | malloc.stats()
        | malloc.heaps()
        | {
            "threads": threading.active_count(),
            "python_blocks": sys.getallocatedblocks(),
            "n_arenas": len(arenas),
            "arena_size_mb": round(sum(a["size_mb"] for a in arenas), 1),
            "arena_free_mb": round(sum(a["free_mb"] for a in arenas), 1),
            "main": arenas[0] if arenas else None,
            "threads_arenas": arenas[1:],
        }
    )


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-file", required=True)
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--port", type=int, default=18443)
    parser.add_argument("--threads", type=int, default=32)
    args = parser.parse_args()
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(args.threads))
    app = build_app(args.database_file, with_scheduler=False, admin_credential=None)

    async def trim(_: web.Request) -> web.Response:
        found = await app[GAUGE_KEY].check(app[DB_KEY])
        return web.json_response({k: v for k, v in found.items() if k != "structures"})

    async def get_stats(_: web.Request) -> web.Response:
        return web.json_response(await asyncio.to_thread(stats))

    app.router.add_post("/soak/trim", trim)
    app.router.add_get("/soak/stats", get_stats)
    runner = await start_sites(app, [("127.0.0.1", args.port, server_tls(args.cert, args.key))])
    print(json.dumps({"ready": args.port}), flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
