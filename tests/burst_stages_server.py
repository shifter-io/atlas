"""IMPORT-LOCK-SCOPE-1 diagnosis, not a test: `atlas orchestrator` logging every upload import's
timing, for tests/upload_burst.py --stages (the code served may be another tree's, through
PYTHONPATH: before and after the change log the same line).

    python tests/burst_stages_server.py orchestrator --host ... (the same arguments)

storage_locks.SLOW_SECONDS is 0, and each storage.ingest logs one line, `STAGES {json}`: its
wall time (from the call, so the connection and the run directory's reading too), the import's
own time (storage_locks.Marks, from the connection on), each storage_batch.sync's wait for the
server in order (sync0 is the first round trip: the reads after the change, the reads with the
locks before), the rest of the import's own time (client: Python and the last round trip,
which the scope totals and COMMIT end), the marks' stages (server times between marks) and their
sum (server: IMPORT-LOCK-SCOPE-2's cost bar).
Nothing here changes what is stored.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time

from atlas import storage, storage_batch, storage_locks
from atlas.cli import main

log = logging.getLogger("atlas.burst_stages")
local = threading.local()
real_sync, real_ingest, real_log_slow = storage_batch.sync, storage.ingest, None
# The stages and steps that together hold every mark's interval once (storage_locks.Marks.seconds:
# a step's statements count in its step): the import's server time, the sum of its marks.
SERVER = ("start", "ingest_shared", "shared", "partition", "network", "run", "write", "commit")


def sync(conn, pipeline) -> None:
    began = time.monotonic()
    try:
        real_sync(conn, pipeline)
    finally:
        local.syncs.append(time.monotonic() - began)


def log_slow(self, runs) -> None:
    local.own, local.took = time.monotonic() - self.began, self.seconds()
    real_log_slow(self, runs)


def ingest(*args, **kwargs):
    local.syncs, local.own, local.took, began = [], 0.0, {}, time.monotonic()
    try:
        return real_ingest(*args, **kwargs)
    finally:
        line = {"wall": time.monotonic() - began, "own": local.own}
        line |= {f"sync{n}": seconds for n, seconds in enumerate(local.syncs)}
        line["client"] = local.own - sum(local.syncs)
        line |= {stage: seconds for stage, seconds in local.took.items() if stage != "other"}
        line["server"] = sum(local.took.get(stage, 0.0) for stage in SERVER)
        log.info("STAGES %s", json.dumps({k: round(v, 4) for k, v in line.items()}))


if __name__ == "__main__":
    storage_locks.SLOW_SECONDS = 0
    real_log_slow = storage_locks.Marks.log_slow
    storage_locks.Marks.log_slow = log_slow
    storage_batch.sync, storage.ingest = sync, ingest
    raise SystemExit(main(sys.argv[1:]))
