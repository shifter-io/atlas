"""POOL-DATA-MAX-1: each upload CPU worker's memory cap (RLIMIT_DATA) is 1 GiB by default or
ATLAS_UPLOAD_CPU_DATA_MAX MiB within [512, 2048], and the start keeps N x cap + 3.5 GiB within
the unit's MemoryMax, lowering N with a warning. A capped worker still handles the largest
uploads: extraction and re-enrichment stream, and a summary 4 x the largest real one parses."""

import gzip
import hashlib
import io
import json
import logging
import sys
import tarfile

import cpu_pool_cases as cases
import pytest
from test_pulse_enrich import mmdb_file
from test_storage import measurement

from atlas.enrichment import MMDB_ENV
from atlas.orchestrator import cpu_pool
from atlas.orchestrator.app import build_app, use_upload_cpu_pool
from atlas.orchestrator.cpu_pool import CPU_POOL_KEY, CpuPool, PoolFailed
from atlas.orchestrator.db import DEFAULTS

pytest_plugins = ["test_storage", "orchestrator_cases"]

MiB, GiB = 1 << 20, 1 << 30
EXTRACTED = DEFAULTS["results.max_extracted_bytes"]
LOGGER = "atlas.orchestrator.cpu_pool"
# A DB-IP record with every field a lookup keeps, so a cached lookup is as big as a real one's.
FULL = {
    "country": {"iso_code": "US", "names": {"en": "United States"}},
    "subdivisions": [{"iso_code": "CA", "names": {"en": "California"}}],
    "city": {"names": {"en": "Mountain View"}},
    "traits": {
        "isp": "Example Residential Broadband Services",
        "organization": "Example Residential Broadband Services LLC",
        "autonomous_system_number": 64_512,
        "autonomous_system_organization": "EXAMPLE-RESIDENTIAL-AS",
        "connection_type": "Cable/DSL",
        "user_type": "residential",
    },
}


@pytest.fixture
def pools():
    """CpuPool(workers, mmdb, cap=cap), each stopped after the test."""
    made = []

    def make(workers, mmdb, cap=cpu_pool.DATA_MAX):
        made.append(CpuPool(workers, mmdb, cap=cap))
        return made[-1]

    yield make
    for pool in made:
        pool.close()


@pytest.fixture
def cgroup(tmp_path, monkeypatch):
    """A fake cgroup v2 tree for this process; set(value) writes its memory.max."""
    unit = tmp_path / "cgroup" / "system.slice" / "atlas-orchestrator.service"
    unit.mkdir(parents=True)
    listing = tmp_path / "proc-self-cgroup"
    listing.write_text("0::/system.slice/atlas-orchestrator.service\n")
    monkeypatch.setattr(cpu_pool, "CGROUP_FILE", listing)
    monkeypatch.setattr(cpu_pool, "CGROUP_ROOT", tmp_path / "cgroup")

    def set_max(value: str) -> None:
        (unit / "memory.max").write_text(value + "\n")

    return set_max


class _Zeros(io.RawIOBase):
    """`size` zero bytes, read in chunks: a large member without a large buffer."""

    def __init__(self, size: int):
        self.left = size

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        size = min(len(buffer), self.left)
        buffer[:size] = bytes(size)
        self.left -= size
        return size


def _archive(path, summary: bytes, filler: int = 0):
    """A run archive: summary.json and, with `filler`, a member of that many zero bytes."""
    with tarfile.open(path, "w:gz", compresslevel=1) as tar:
        info = tarfile.TarInfo("summary.json")
        info.size = len(summary)
        tar.addfile(info, io.BytesIO(summary))
        if filler:
            info = tarfile.TarInfo("filler.bin")
            info.size = filler
            tar.addfile(info, io.BufferedReader(_Zeros(filler)))
    return path


def _dense_summary(size: int) -> bytes:
    """A summary.json of about `size` bytes, latency-histogram dense: [value, count] pairs whose
    numbers are not Python's cached small ints, so each parses to objects of its own."""
    pairs = size // 11
    bins = ",".join(f"[{1000 + i % 9000},{300 + i % 700}]" for i in range(pairs))
    head, tail = '{"schema_version":"1","buckets":[{"latency_histogram":{"bins":[', "]}}]}"
    return (head + bins + tail).encode()


@pytest.mark.skipif(sys.platform != "linux", reason="RLIMIT_DATA is enforced on Linux only")
async def test_a_spawned_worker_runs_under_the_pool_s_cap(pools):
    """The cap reaches the spawned worker (its initializer), 1 GiB by default or the override,
    and an allocation past it is the pool's out-of-memory failure, not a dead worker."""
    assert cpu_pool.DATA_MAX == GiB
    assert await pools(1, None).call(None, cases.data_limit) == GiB
    capped = pools(1, None, 512 * MiB)
    assert await capped.call(None, cases.data_limit) == 512 * MiB
    with pytest.raises(PoolFailed, match="ran out of memory"):
        await capped.call(None, cases.allocate, 600 * MiB)
    assert await capped.call(None, cases.allocate, 64 * MiB) == 64 * MiB  # the worker goes on


def test_the_cap_setting_is_refused_outside_its_range(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    monkeypatch.delenv(cpu_pool.DATA_MAX_ENV, raising=False)
    assert cpu_pool.data_max() == GiB
    for value, cap in (("512", 512 * MiB), (" 2048 ", 2 * GiB), ("768", 768 * MiB)):
        monkeypatch.setenv(cpu_pool.DATA_MAX_ENV, value)
        assert cpu_pool.data_max() == cap
    assert caplog.records == []
    for value in ("511", "2049", "1.5", "x", "-600", "\u0661\u0660\u0662\u0664"):
        caplog.clear()
        monkeypatch.setenv(cpu_pool.DATA_MAX_ENV, value)
        assert cpu_pool.data_max() == GiB
        ((record,),) = [caplog.records]
        assert record.levelno == logging.ERROR
        assert record.getMessage() == (
            f"ATLAS_UPLOAD_CPU_DATA_MAX={value.strip()!r} refused: a whole number of MiB from"
            " 512 to 2048; the default 1024 MiB is kept"
        )


def test_the_memory_rule_lowers_n_to_what_fits(cgroup, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    cgroup(str(12 * GiB))
    assert cpu_pool.memory_max() == (12 * GiB, "its cgroup")
    assert cpu_pool.allowed_workers(8, GiB) == 8  # 8 x 1 + 3.5 = 11.5 GiB
    assert cpu_pool.allowed_workers(17, 512 * MiB) == 17
    assert caplog.records == []
    assert cpu_pool.allowed_workers(20, GiB) == 8
    assert caplog.records[-1].levelno == logging.WARNING
    assert caplog.records[-1].getMessage() == (
        "upload CPU workers: 8, not 20: 20 x 1024 MiB + 3.5 GiB must stay within MemoryMax"
        " 12288 MiB (its cgroup)"
    )
    cgroup(str(3 * GiB))  # not even one worker fits
    assert cpu_pool.allowed_workers(1, 512 * MiB) == 0
    for value in ("max", "garbage"):  # no limit, or none to read: 12 GiB, never more
        cgroup(value)
        assert cpu_pool.memory_max() == (cpu_pool.MEMORY_MAX, "default")
        assert cpu_pool.allowed_workers(9, GiB) == 8


def test_without_a_cgroup_the_rule_assumes_12_gib(tmp_path, monkeypatch):
    monkeypatch.setattr(cpu_pool, "CGROUP_FILE", tmp_path / "missing")
    assert cpu_pool.memory_max() == (12 * GiB, "default")
    listing = tmp_path / "v1"
    listing.write_text("12:memory:/system.slice/x.service\n")  # cgroup v1 only
    monkeypatch.setattr(cpu_pool, "CGROUP_FILE", listing)
    assert cpu_pool.memory_max() == (12 * GiB, "default")


async def test_the_start_keeps_the_rule_and_logs_the_cap(
    database, db, monkeypatch, tmp_path, cgroup, caplog
):
    """Unset settings: the 1 GiB cap and the wanted N when it fits; an N past the rule falls
    back with a warning; no N that fits turns the pool off. Never over the rule."""
    caplog.set_level(logging.INFO)
    monkeypatch.setenv(MMDB_ENV, str(tmp_path / "manager.mmdb"))
    monkeypatch.delenv(cpu_pool.DATA_MAX_ENV, raising=False)
    monkeypatch.delenv(cpu_pool.PREP_ENV, raising=False)
    cgroup(str(12 * GiB))
    for wanted, workers in (("4", 4), ("20", 8)):
        monkeypatch.setenv(cpu_pool.WORKERS_ENV, wanted)
        caplog.clear()
        app = build_app(database, with_scheduler=False, db=db)
        use_upload_cpu_pool(app)
        pool = app[CPU_POOL_KEY]
        assert (pool.workers, pool.cap) == (workers, GiB)
        pool.close()
        lines = [r.getMessage() for r in caplog.records if r.name == LOGGER]
        assert lines[-1] == (
            f"upload CPU workers: {workers}, memory cap 1024 MiB each (ATLAS_UPLOAD_CPU_DATA_MAX);"
            " whole uploads prepared there: off (ATLAS_UPLOAD_PREP_POOL)"
        )
        assert len(lines) == (1 if wanted == "4" else 2)  # the warning before it
    monkeypatch.setenv(cpu_pool.DATA_MAX_ENV, "512")
    app = build_app(database, with_scheduler=False, db=db)
    use_upload_cpu_pool(app)
    assert (app[CPU_POOL_KEY].workers, app[CPU_POOL_KEY].cap) == (17, 512 * MiB)
    app[CPU_POOL_KEY].close()
    cgroup(str(3 * GiB))
    caplog.clear()
    app = build_app(database, with_scheduler=False, db=db)
    use_upload_cpu_pool(app)
    assert CPU_POOL_KEY not in app
    assert "upload CPU pool off: not one worker fits the memory rule" in caplog.text


async def test_a_worker_at_512_mib_streams_a_member_bigger_than_its_cap(pools, tmp_path):
    """Extraction copies in chunks: a 768 MiB member goes through upload_prep.open_upload (what
    a prepared upload runs, LOOP-IO-1) in a worker capped at 512 MiB, within the real bound."""
    archive = _archive(tmp_path / "big.tar.gz", b'{"schema_version":"1"}', filler=768 * MiB)
    pool, extracted = pools(1, None, 512 * MiB), tmp_path / "x"
    try:
        assert await pool.call(None, cases.open_upload, str(archive), str(extracted), EXTRACTED)
        assert (extracted / "filler.bin").stat().st_size == 768 * MiB
    finally:
        (extracted / "filler.bin").unlink(missing_ok=True)


async def test_a_worker_at_the_default_cap_parses_a_dense_summary_4x_the_largest(pools, tmp_path):
    """The largest real summary.json is a daily run's 6.3 MB; one of about 26 MB, histogram
    dense, parses in a worker at the 1 GiB default (the cap's reason, not 2 x VmData)."""
    summary = _dense_summary(26 * MiB)
    assert len(summary) > 25 * MiB
    archive = _archive(tmp_path / "dense.tar.gz", summary)
    pool = pools(1, None, cpu_pool.data_max())
    assert pool.cap == GiB
    keys = await pool.call(None, cases.open_upload, str(archive), str(tmp_path / "y"), EXTRACTED)
    assert keys == 2


async def test_a_worker_at_512_mib_reenriches_with_a_full_lookup_cache(pools, tmp_path):
    """Re-enrichment streams its rows; what stays is the lookup cache, at most 100,000
    lookups. 120,000 distinct IPs fill it in a worker capped at 512 MiB."""
    path, release = mmdb_file(tmp_path / "manager.mmdb", low=FULL, high=FULL)
    directory = await measurement(tmp_path / "run", requests=3)
    source = directory / "ips.jsonl.gz"
    with gzip.open(source, "rt") as stream:
        row = json.loads(stream.readline())
    rows = 120_000
    with gzip.open(source, "wt", compresslevel=1) as stream:
        for i in range(rows):
            ip = f"{1 + i % 223}.{i >> 16 & 255}.{i >> 8 & 255}.{i & 255}"
            stream.write(json.dumps(row | {"ip": ip}) + "\n")
    summary_path = directory / "summary.json"
    summary = json.loads(summary_path.read_text())
    summary["artifacts"]["ips"].update(
        rows=rows, sha256=hashlib.sha256(source.read_bytes()).hexdigest()
    )
    summary_path.write_text(json.dumps(summary))
    pool = pools(1, path, 512 * MiB)
    report = await pool.reenrich(directory)
    assert (report["rows"], report["unmatched_rows"]) == (rows, 0)
    assert report["release"]["sha256"] == release
    assert await pool.call(None, cases.cached) == 100_000
