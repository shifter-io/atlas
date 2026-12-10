"""storage.ingest_many's waits on the database (INGEST-RTT-1): each path takes EXACTLY five
round trips (four Syncs and a Flush), and a batch takes as many round trips and statements as a
batch of one.

ingest_cases.Proxy counts the client's protocol messages between it and PostgreSQL (each Sync,
simple Query, Flush or CopyDone is one wait on the server); the connection's startup and
authentication are not counted. Measured on the real PostgreSQL (main b92f0f2d, 10 Dec 2026).
Statements are bounded with <=: the stage marks (SELECT clock_timestamp()) change the number
whenever one is added, while a change that adds real statements still fails.
"""

from ingest_cases import Proxy, daily_test, proxied, pulse

from atlas.providers.credentials import read_credentials
from atlas.storage import ingest, ingest_many

pytest_plugins = ["test_storage"]


def counted(database, tmp_path, batches, **options):
    """(round trips, statements) of ingest_many for each of batches, through the proxy."""
    values = read_credentials(database, "postgres")
    found = []
    with Proxy(values["host"], values["port"]) as proxy:
        credentials = proxied(values, proxy, tmp_path)
        for batch in batches:
            proxy.reset()
            ingest_many(batch, credentials, **options)
            assert len(proxy.frontends) == 1
            found.append((proxy.round_trips(), proxy.statements()))
    return found


def measure(proxy, call):
    """(round trips, statements) of one call, over one connection."""
    proxy.reset()
    call()
    assert len(proxy.frontends) == 1
    return proxy.round_trips(), proxy.statements()


def test_a_normal_pulse_takes_five_round_trips(database, tmp_path):
    """A pulse with the day's partitions present: exactly 5 round trips, in order:
    1. Sync: the shared ingest lock, then the reads (schema version, stored run, partitions
       found). No network lock is held.
    2. Sync: the shared step (staging, the shared transactions committed) and the locks of the
       network and the run, with the reads under them. The network lock is taken here.
    3. Sync: the batch's writes. The network lock is held.
    4. Sync: the scope totals and the COMMIT (with the temp tables' drop and the ingest lock's
       release). The COMMIT lets the network lock go.
    5. Flush: after the last Sync, nothing queued after the COMMIT. No lock is held."""
    first, second = pulse(tmp_path / "p0", 0), pulse(tmp_path / "p1", 1)
    values = read_credentials(database, "postgres")
    with Proxy(values["host"], values["port"]) as proxy:
        credentials = proxied(values, proxy, tmp_path)
        ingest(first, credentials, ip_rows=False)  # the day's partitions
        trips, statements = measure(
            proxy, lambda: ingest(second, credentials, ip_rows=False)["imported"]
        )
    assert trips == 5
    assert statements <= 57  # measured 57


def test_a_pulse_creating_partitions_takes_five_round_trips(database, tmp_path):
    """The first pulse of a fresh database creates the day's partitions: still exactly 5, in
    order: 1. Sync: the shared ingest lock and the reads (no network lock). 2. Sync: the
    partitions' creation (its own transaction, the ingest lock exclusive), then the shared step
    and the network and run locks with the reads under them (the network lock is taken here).
    3. Sync: the writes (network lock held). 4. Sync: the scope totals and the COMMIT (the lock
    goes). 5. Flush: after the COMMIT, no lock held."""
    first = pulse(tmp_path / "p0", 0)
    values = read_credentials(database, "postgres")
    with Proxy(values["host"], values["port"]) as proxy:
        credentials = proxied(values, proxy, tmp_path)
        trips, statements = measure(proxy, lambda: ingest(first, credentials, ip_rows=False))
    assert trips == 5
    assert statements <= 71  # measured 71


def test_a_replay_takes_five_round_trips(database, tmp_path):
    """A replay of a stored pulse: exactly 5, in order: 1. Sync: the shared ingest lock and the
    reads (no network lock). 2. Sync: the shared step, the locks of the network and the run and
    the read of the stored run under them (the network lock is taken here). 3. Sync: the write
    step, with nothing to write for a stored run (network lock held). 4. Sync: the COMMIT (the
    lock goes). 5. Flush: after the COMMIT, no lock held."""
    first = pulse(tmp_path / "p0", 0)
    values = read_credentials(database, "postgres")
    with Proxy(values["host"], values["port"]) as proxy:
        credentials = proxied(values, proxy, tmp_path)
        assert ingest(first, credentials, ip_rows=False)["imported"]
        trips, statements = measure(proxy, lambda: ingest(first, credentials, ip_rows=False))
    assert trips == 5
    assert statements <= 46  # measured 46


def test_a_daily_test_takes_five_round_trips(database, tmp_path):
    """A daily test (per-IP rows and enrichment) with the day's partitions present: exactly 5, in
    order: 1. Sync: the shared ingest lock and the reads (no network lock). 2. Sync: the shared
    step (the addresses, then the releases and names, then the per-IP enrichment, each committed
    in its own transaction) and the locks of the network and the run, with the reads under
    them (the network lock is taken here). 3. Sync: the writes (network lock held). 4. Sync: the
    scope totals and the COMMIT (the lock goes). 5. Flush: after the COMMIT, no lock held."""
    tests = [daily_test(tmp_path / f"d{n}", n, ips=60, repeats=20) for n in range(2)]
    values = read_credentials(database, "postgres")
    with Proxy(values["host"], values["port"]) as proxy:
        credentials = proxied(values, proxy, tmp_path)
        ingest(tests[0], credentials)  # the day's partitions
        trips, statements = measure(proxy, lambda: ingest(tests[1], credentials))
    assert trips == 5
    assert statements <= 83  # measured 83


def test_pulse_batches_take_the_round_trips_of_one(database, tmp_path):
    """A batch of 8 pulses takes the 5 round trips (4 Syncs and a Flush, as in
    test_a_normal_pulse_takes_five_round_trips) and the statements of a batch of one."""
    pulses = [pulse(tmp_path / f"p{n}", n) for n in range(10)]
    ingest(pulses[0], database, ip_rows=False)  # the day's partitions, so no batch creates them
    one, many = counted(database, tmp_path, [pulses[1:2], pulses[2:]], ip_rows=False)
    assert one == many and one[0] == 5


def test_daily_test_batches_take_the_round_trips_of_one(database, tmp_path):
    """A batch of 3 daily tests takes the 5 round trips of test_a_daily_test_takes_five_round_trips
    and the statements of a batch of one."""
    tests = [daily_test(tmp_path / f"d{n}", n, ips=60, repeats=20) for n in range(5)]
    ingest(tests[0], database)
    one, many = counted(database, tmp_path, [tests[1:2], tests[2:]])
    assert one == many and one[0] == 5
