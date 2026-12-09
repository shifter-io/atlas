"""Calls for the CPU pool's worker processes in tests (PROC-OFFLOAD-1): importable by name in a
spawned worker, so stdlib only."""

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
