"""Calls for the CPU pool's worker processes in tests (PROC-OFFLOAD-1): importable by name in a
spawned worker, so stdlib only at import (a call imports what else it needs)."""

import os
import time


def pid() -> int:
    return os.getpid()


def sleep(seconds: float) -> float:
    time.sleep(seconds)
    return seconds


def die(*_args) -> None:
    os._exit(3)  # a worker that dies mid-run, as a crash or an out-of-memory kill does


def refuse() -> None:
    raise ValueError("refused by the run")


def own_timeout() -> None:
    raise TimeoutError("the run's own")


def out_of_memory(*_args) -> None:
    raise MemoryError  # a run past the worker's cap (DATA_MAX), as RLIMIT_DATA makes it fail


def data_limit() -> int:
    """This worker's RLIMIT_DATA soft limit (POOL-DATA-MAX-1)."""
    import resource

    return resource.getrlimit(resource.RLIMIT_DATA)[0]


def allocate(size: int) -> int:
    return len(bytearray(size))


def open_upload(archive: str, directory: str, limit: int) -> int:
    """The upload's own extraction and summary parse, in this worker; the summary's keys."""
    from pathlib import Path

    from atlas.orchestrator.upload_prep import open_upload as opened

    return len(opened(Path(archive), Path(directory), limit))


def cached() -> int:
    """The DB-IP lookups this worker's reader keeps."""
    from atlas.orchestrator import cpu_pool

    return cpu_pool._enricher.cached() if cpu_pool._enricher else 0
