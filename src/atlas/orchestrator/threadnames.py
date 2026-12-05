"""OS names for the orchestrator's thread pools (HOURSTART-QUIET-1).

Python 3.12 names its threads only inside Python, so `top -H` and /proc/<pid>/task/*/comm show
every thread as the process's own name. Each pool's threads set their OS name when they start
(prctl PR_SET_NAME, Linux only; elsewhere nothing happens): the loop's default executor `aio-N`,
the uploads' import executor (UPLOAD-PEAK-2) `ingest-N`.
"""

from __future__ import annotations

import asyncio
import ctypes
import itertools
import logging
import os
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger(__name__)

PR_SET_NAME = 15  # linux/prctl.h
NAME_BYTES = 15  # the kernel keeps 16 bytes with the closing NUL


def set_os_name(name: str) -> bool:
    """Name the calling thread for the OS, cut to 15 bytes; whether it was set (Linux only)."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        done = libc.prctl(PR_SET_NAME, ctypes.c_char_p(name.encode()[:NAME_BYTES]), 0, 0, 0)
    except (OSError, AttributeError) as exc:  # no prctl here: the threads keep their name
        log.debug("could not name thread %s: %s", name, exc)
        return False
    return done == 0


def namer(prefix: str) -> Callable[[], None]:
    """A pool's thread initializer: its threads are named `<prefix>-1`, `<prefix>-2`, ..."""
    numbers, lock = itertools.count(1), threading.Lock()

    def initializer() -> None:
        with lock:
            number = next(numbers)
        set_os_name(f"{prefix}-{number}")

    return initializer


def default_executor() -> ThreadPoolExecutor:
    """The loop's default executor, as large as Python's own (min(32, CPUs + 4)), named `aio-N`."""
    workers = min(32, (os.cpu_count() or 1) + 4)
    return ThreadPoolExecutor(workers, thread_name_prefix="aio", initializer=namer("aio"))


def ingest_executor(threads: int) -> ThreadPoolExecutor:
    """The uploads' import executor with `threads` threads, named `ingest-N`."""
    return ThreadPoolExecutor(
        threads, thread_name_prefix="atlas-ingest", initializer=namer("ingest")
    )


def name_default_executor() -> None:
    """Set the running loop's default executor to default_executor(). Called before anything
    ran on the old one (app.until_signal), which then has no thread to leave behind."""
    asyncio.get_running_loop().set_default_executor(default_executor())
