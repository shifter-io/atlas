"""LOOP-IO-1: a census or pulse upload's preparation as one call: write and hash a small body,
extract the archive, check its summary.json and, for a pulse run, re-enrich it with the
manager's DB-IP file.

With ATLAS_UPLOAD_PREP_POOL=1 (default 0) and the upload CPU pool (cpu_pool.CpuPool.prepare) the
whole of it runs in one worker process,
so the event loop makes no per-chunk thread hop and no filesystem call for the upload, and the
tar and JSON work holds no orchestrator thread's GIL. Otherwise (the switch at 0, or no pool) the
upload is streamed to disk as before, the extraction and checks run here on a thread and the
re-enrichment as before (pulse_enrich.enrich).

Only plain values go in (a Job) and out (a dict); an archive or summary that is refused raises
the same errors as before (ArchiveError, json.JSONDecodeError, UnicodeDecodeError,
AttributeError), and a re-enrichment that cannot be done comes back as an outcome the upload
reports (pulse_enrich.report), as pulse_enrich.enrich did. Every upload's temporary folder,
browser bundles' too, is made and removed off the loop (temporary_folder).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import secrets
import shutil
import tempfile
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..enrichment import SharedEnricher, Unavailable
from .archive import ArchiveError, check_rows, unpack

if TYPE_CHECKING:
    from .cpu_pool import CpuPool

log = logging.getLogger(__name__)

ARCHIVE, RUN = "run.tar.gz", "run"  # the upload's file and its extracted run, in its folder
SMALL_UPLOAD = 256 << 10  # bytes; a body up to this is received in memory (pulse: about 8 KB)


@dataclass(frozen=True)
class Job:
    folder: str  # made here when `body` is given; else it holds ARCHIVE already
    body: bytes | None  # a small upload's whole body
    sent: str | None  # the sender's sha256 of `body` (X-Content-SHA256), lower-case
    bounds: tuple[int, int]  # extracted bytes, declared artifact rows
    node: dict[str, Any]  # the node's provider and product
    run: dict[str, Any]  # the run's target_id
    enrich: bool  # a pulse run, re-enriched with the worker's DB-IP file


@dataclass(frozen=True)
class Upload:
    """One census or pulse upload as the event loop handles it (api._prepared)."""

    folder: Path
    sent: str | None  # the sender's sha256
    limits: tuple[int, float]  # body bytes, seconds
    bounds: tuple[int, int]  # extracted bytes, declared artifact rows
    pool: CpuPool | None  # the pool when it prepares whole uploads (cpu_pool.preparing)
    small: bool  # received in memory, its folder made and written by the pool task

    def job(self, body: bytes | None, node: dict[str, Any], run: dict[str, Any]) -> Job:
        """The pool task (or thread) call for this upload of `node`'s `run`."""
        who = {"provider": node["provider"], "product": node["product"]}
        enrich = run["kind"] == "pulse" and self.pool is not None
        target = {"target_id": run["target_id"]}
        return Job(str(self.folder), body, self.sent, self.bounds, who, target, enrich)


def small(declared: int | None, limit: int) -> bool:
    """A body whose Content-Length is at most SMALL_UPLOAD bytes (and the size limit)."""
    return declared is not None and declared <= min(SMALL_UPLOAD, limit)


def digests(body: bytes) -> dict[str, Any]:
    """archive.export.file_digests of `body`, as api._receive hashes a streamed one."""
    md5 = hashlib.md5(body, usedforsecurity=False)
    return {"bytes": len(body), "sha256": hashlib.sha256(body).hexdigest(), "md5": md5.hexdigest()}


def open_upload(archive: Path, directory: Path, limit: int) -> Any:
    directory.mkdir(mode=0o700)
    unpack(archive, directory, max_bytes=limit)
    return json.loads((directory / "summary.json").read_text())


def check_summary(summary: Any, node: dict[str, Any], run: dict[str, Any]) -> None:
    if not isinstance(summary, dict):
        raise ArchiveError("summary.json must be an object")
    config, target = summary.get("config") or {}, summary.get("target") or {}
    if (config.get("provider"), config.get("product")) != (node["provider"], node["product"]):
        raise ArchiveError("results belong to another provider or product")
    if target.get("id") != run["target_id"]:
        raise ArchiveError("results are for another target")


def reenrich(enricher: SharedEnricher | None, directory: Path) -> tuple[str, str] | None:
    """enricher.reenrich(directory): None when done, else ("unavailable", why) or ("failed", the
    error's class), which pulse_enrich.report logs and alerts."""
    try:
        if enricher is None:
            raise Unavailable("no DB-IP file")
        enricher.reenrich(directory)
    except Unavailable as exc:
        return ("unavailable", str(exc))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return ("failed", type(exc).__name__)
    return None


def prepare(job: Job, enricher: SharedEnricher | None = None) -> dict[str, Any]:
    """The upload in `job.folder` extracted and checked: its digests (None for a streamed body,
    which the loop hashed), summary (None when the body is not the sent sha256: nothing is
    extracted) and re-enrichment outcome (reenrich's; None when done or not asked)."""
    folder = Path(job.folder)
    found = None
    if job.body is not None:
        folder.mkdir(mode=0o700)
        with (folder / ARCHIVE).open("xb") as stream:
            stream.write(job.body)
        found = digests(job.body)
        if job.sent is not None and job.sent != found["sha256"]:
            return {"digests": found, "summary": None, "enrichment": None}
    extracted, rows = job.bounds
    summary = open_upload(folder / ARCHIVE, folder / RUN, extracted)
    check_summary(summary, job.node, job.run)
    check_rows(summary, rows)
    outcome = None
    if job.enrich and summary.get("pool_eligible"):
        outcome = reenrich(enricher, folder / RUN)
    return {"digests": found, "summary": summary, "enrichment": outcome}


async def run_job(upload: Upload, job: Job, key: Any, network: str) -> dict[str, Any]:
    """`job` prepared: by the pool's one task when it prepares whole uploads ("pooled" True),
    else on a thread with the re-enrichment left to the caller ("pooled" False). A task that ran
    out of the worker's memory cap is prepared on the thread instead, with one warning, and its
    re-enrichment must stay off the pool too ("out_of_memory" True: it parses the same summary),
    so the cap never refuses an upload the limits accept (PREP-POOL-OOM-1); other failures go
    up."""
    if upload.pool is not None:
        from .cpu_pool import PoolFailed  # cpu_pool imports this module

        try:
            return await upload.pool.prepare(job, key=key) | {"pooled": True}
        except PoolFailed as exc:
            if not exc.out_of_memory:
                raise
        log.warning(
            "batch %s (%s): prepared on a thread after the worker ran out of memory", key, network
        )
        upload.pool.forget(key)  # a later failure of this batch must not count as a repeat
        await asyncio.to_thread(clear, job)
        prepared = await asyncio.to_thread(prepare, replace(job, enrich=False))
        return prepared | {"pooled": False, "out_of_memory": True}
    return await asyncio.to_thread(prepare, replace(job, enrich=False)) | {"pooled": False}


def clear(job: Job) -> None:
    """What a pool task left: its extracted run, or a small upload's whole folder (its body is
    written again)."""
    shutil.rmtree(Path(job.folder, RUN) if job.body is None else job.folder, ignore_errors=True)


@contextlib.asynccontextmanager
async def temporary_folder(prefix: str, make: bool = True) -> AsyncIterator[Path]:
    """A private folder for one upload, made and removed off the event loop. With `make` False
    only its name is chosen (no system call): the upload's pool task makes it. Removed after
    the block; a removal that fails logs one warning and changes no answer."""
    if make:
        folder = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix=prefix))
    else:
        folder = Path(tempfile.gettempdir(), prefix + secrets.token_hex(8))
    try:
        yield folder
    finally:
        await _remove(folder)


async def _remove(folder: Path) -> None:
    failures: list[tuple[str, BaseException]] = []

    def failed(_function: Any, path: str, exc: BaseException) -> None:
        if not isinstance(exc, FileNotFoundError):  # a folder its pool task never made
            failures.append((path, exc))

    await asyncio.to_thread(shutil.rmtree, folder, onexc=failed)
    if failures:
        path, exc = failures[0]
        log.warning(
            "temporary folder %s not removed: %d failures, the first %s: %s",
            folder,
            len(failures),
            path,
            exc,
        )
