"""storage.ingest_many's waits on the database (INGEST-RTT-1, ROUNDTRIP-PIN-2): each path takes
EXACTLY four Syncs, no simple Query and no CopyDone, and 0 or 1 Flush after the last Sync; a
batch takes the Syncs and the statements of a batch of one.

ingest_cases.Proxy counts the client's protocol messages between it and PostgreSQL by type
(Sync S, simple Query Q, Flush H, CopyDone c: each is one wait on the server); the connection's
startup and authentication are not counted. Measured on the real PostgreSQL (main b92f0f2d,
10 Dec 2026). Statements are bounded with <=: the stage marks (SELECT clock_timestamp()) change
the number whenever one is added, while a change that adds real statements still fails.

Why the Flush is 0 or 1: it is the only wait that depends on timing. storage._stored ends its
`with conn.pipeline()` block (storage.py) after queueing the COMMIT, the temp tables' drop and
the ingest lock's release; the block's exit sends the 4th Sync and then, in psycopg 3.3.6
(Pipeline.__exit__ -> _exit_gen -> _fetch_gen(flush=True), psycopg/_pipeline_base.py), a Flush
request only when some of those answers have not arrived yet: when they have, it sends none.
So the Flush follows the Sync after the COMMIT, no lock is held, and whether it is sent is a
race with the server's answer. Every other wait is a Sync, which no timing changes. A wait
inside the locks (an extra Sync, or a result asked for before it arrived, which sends a Flush
before the last Sync) still fails: the Syncs are exact and a Flush is allowed only as the last
wait (order).
"""

from typing import NamedTuple

from ingest_cases import Proxy, daily_test, proxied, pulse

from atlas.providers.credentials import read_credentials
from atlas.storage import ingest, ingest_many

pytest_plugins = ["test_storage"]

PINNED = {"S": 4, "Q": 0, "c": 0}  # the waits no timing changes, as measured


class Measured(NamedTuple):
    waits: dict  # by message type: S, Q, H, c
    order: str  # the waits in the order they were sent
    statements: int

    @property
    def fixed(self) -> dict:
        """The waits that do not depend on timing: Syncs, Queries and CopyDones."""
        return {kind: self.waits[kind] for kind in PINNED}


def counted(database, tmp_path, batches, **options):
    """The Measured of ingest_many for each of batches, through the proxy."""
    values = read_credentials(database, "postgres")
    found = []
    with Proxy(values["host"], values["port"]) as proxy:
        credentials = proxied(values, proxy, tmp_path)
        for batch in batches:
            proxy.reset()
            ingest_many(batch, credentials, **options)
            assert len(proxy.frontends) == 1
            found.append(Measured(proxy.waits(), proxy.order(), proxy.statements()))
    return found


def measure(proxy, call):
    """The Measured of one call, over one connection."""
    proxy.reset()
    call()
    assert len(proxy.frontends) == 1
    return Measured(proxy.waits(), proxy.order(), proxy.statements())


def pinned(found):
    """The Syncs, Queries and CopyDones exactly; at most 1 Flush, and only as the last wait."""
    assert found.fixed == PINNED
    assert found.waits["H"] <= 1
    assert "H" not in found.order[:-1]


def test_a_normal_pulse_takes_four_syncs(database, tmp_path):
    """A pulse with the day's partitions present: exactly 4 Syncs, in order:
    1. Sync: the shared ingest lock, then the reads (schema version, stored run, partitions
       found). No network lock is held.
    2. Sync: the shared step (staging, the shared transactions committed) and the locks of the
       network and the run, with the reads under them. The network lock is taken here.
    3. Sync: the batch's writes. The network lock is held.
    4. Sync: the scope totals and the COMMIT (with the temp tables' drop and the ingest lock's
       release). The COMMIT lets the network lock go.
    Then 0 or 1 Flush (see the module docstring): after the 4th Sync, so after the COMMIT, no
    lock held."""
    first, second = pulse(tmp_path / "p0", 0), pulse(tmp_path / "p1", 1)
    values = read_credentials(database, "postgres")
    with Proxy(values["host"], values["port"]) as proxy:
        credentials = proxied(values, proxy, tmp_path)
        ingest(first, credentials, ip_rows=False)  # the day's partitions
        found = measure(proxy, lambda: ingest(second, credentials, ip_rows=False)["imported"])
    pinned(found)
    assert found.statements <= 57  # measured 57


def test_a_pulse_creating_partitions_takes_four_syncs(database, tmp_path):
    """The first pulse of a fresh database creates the day's partitions: still exactly 4 Syncs,
    in order: 1. Sync: the shared ingest lock and the reads (no network lock). 2. Sync: the
    partitions' creation (its own transaction, the ingest lock exclusive), then the shared step
    and the network and run locks with the reads under them (the network lock is taken here).
    3. Sync: the writes (network lock held). 4. Sync: the scope totals and the COMMIT (the lock
    goes). Then 0 or 1 Flush: after the COMMIT, no lock held."""
    first = pulse(tmp_path / "p0", 0)
    values = read_credentials(database, "postgres")
    with Proxy(values["host"], values["port"]) as proxy:
        credentials = proxied(values, proxy, tmp_path)
        found = measure(proxy, lambda: ingest(first, credentials, ip_rows=False))
    pinned(found)
    assert found.statements <= 71  # measured 71


def test_a_replay_takes_four_syncs(database, tmp_path):
    """A replay of a stored pulse: exactly 4 Syncs, in order: 1. Sync: the shared ingest lock and
    the reads (no network lock). 2. Sync: the shared step, the locks of the network and the run
    and the read of the stored run under them (the network lock is taken here). 3. Sync: the
    write step, with nothing to write for a stored run (network lock held). 4. Sync: the COMMIT
    (the lock goes). Then 0 or 1 Flush: after the COMMIT, no lock held."""
    first = pulse(tmp_path / "p0", 0)
    values = read_credentials(database, "postgres")
    with Proxy(values["host"], values["port"]) as proxy:
        credentials = proxied(values, proxy, tmp_path)
        assert ingest(first, credentials, ip_rows=False)["imported"]
        found = measure(proxy, lambda: ingest(first, credentials, ip_rows=False))
    pinned(found)
    assert found.statements <= 46  # measured 46


def test_a_daily_test_takes_four_syncs(database, tmp_path):
    """A daily test (per-IP rows and enrichment) with the day's partitions present: exactly 4
    Syncs, in order: 1. Sync: the shared ingest lock and the reads (no network lock). 2. Sync: the
    shared step (the addresses, then the releases and names, then the per-IP enrichment, each
    committed in its own transaction) and the locks of the network and the run, with the reads
    under them (the network lock is taken here). 3. Sync: the writes (network lock held). 4. Sync:
    the scope totals and the COMMIT (the lock goes). Then 0 or 1 Flush: after the COMMIT, no lock
    held."""
    tests = [daily_test(tmp_path / f"d{n}", n, ips=60, repeats=20) for n in range(2)]
    values = read_credentials(database, "postgres")
    with Proxy(values["host"], values["port"]) as proxy:
        credentials = proxied(values, proxy, tmp_path)
        ingest(tests[0], credentials)  # the day's partitions
        found = measure(proxy, lambda: ingest(tests[1], credentials))
    pinned(found)
    assert found.statements <= 83  # measured 83


def test_pulse_batches_take_the_round_trips_of_one(database, tmp_path):
    """A batch of 8 pulses takes the 4 Syncs (as in test_a_normal_pulse_takes_four_syncs) and the
    statements of a batch of one; the Flush (0 or 1) is not compared."""
    pulses = [pulse(tmp_path / f"p{n}", n) for n in range(10)]
    ingest(pulses[0], database, ip_rows=False)  # the day's partitions, so no batch creates them
    one, many = counted(database, tmp_path, [pulses[1:2], pulses[2:]], ip_rows=False)
    for found in (one, many):
        pinned(found)
    assert one.fixed == many.fixed and one.statements == many.statements


def test_daily_test_batches_take_the_round_trips_of_one(database, tmp_path):
    """A batch of 3 daily tests takes the 4 Syncs of test_a_daily_test_takes_four_syncs and the
    statements of a batch of one; the Flush (0 or 1) is not compared."""
    tests = [daily_test(tmp_path / f"d{n}", n, ips=60, repeats=20) for n in range(5)]
    ingest(tests[0], database)
    one, many = counted(database, tmp_path, [tests[1:2], tests[2:]])
    for found in (one, many):
        pinned(found)
    assert one.fixed == many.fixed and one.statements == many.statements
