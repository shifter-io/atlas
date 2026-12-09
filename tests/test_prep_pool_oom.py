"""PREP-POOL-OOM-1: with ATLAS_UPLOAD_PREP_POOL=1, an upload whose pool task runs out of the
worker's memory cap is prepared on the thread path and re-enriched on a thread (it parses the same
summary), with one warning, and never answered 503 or 422 for it; its batch's recorded failure is
forgotten, so a later one counts as a first. A crash keeps today's answers."""

import logging

import cpu_pool_cases as cases
import pytest
from dbip_fakes import DE, US
from orchestrator_cases import query
from test_pulse_enrich import DROPLET, mmdb_file, stored, upload_pulse
from test_storage import enrichment, measurement
from test_upload_offload import census_upload

from atlas.enrichment import SharedEnricher
from atlas.orchestrator.archive import pack
from atlas.orchestrator.cpu_pool import CPU_POOL_KEY, CpuPool, PoolFailed

pytest_plugins = ["test_storage", "orchestrator_cases", "test_upload_offload"]
WARNING = "prepared on a thread after the worker ran out of memory"


@pytest.fixture
def thread_reenrich(monkeypatch):
    """The re-enrichments run in this process (on a thread), not in a worker."""
    calls, reenrich = [], SharedEnricher.reenrich

    def counted(self, directory):
        calls.append(directory)
        return reenrich(self, directory)

    monkeypatch.setattr(SharedEnricher, "reenrich", counted)
    return calls


def warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if WARNING in r.getMessage()]


async def test_a_pulse_task_out_of_memory_is_prepared_on_a_thread_with_the_same_rows(
    database, db, served, tmp_path, caplog, thread_reenrich
):
    path, release = mmdb_file(tmp_path / "manager.mmdb", low=DE, high=US)
    client, calls = await served(path, swaps={"_prepare": [cases.out_of_memory]})
    with caplog.at_level(logging.WARNING, logger="atlas.orchestrator.upload_prep"):
        batch_id = await upload_pulse(database, db, client, tmp_path)  # 200 twice, no 503/422
    assert stored(database) == ([(0, [release])], [(3, 1)])  # the thread path's rows
    ((counts,),) = query(database, "SELECT country_counts FROM run_enrichments")
    assert counts == {"DE": {"requests": 3, "unique_ips": 1}}
    assert [name for name, _ in calls] == ["_prepare"]  # no pool re-enrichment after it
    assert len(thread_reenrich) == 1  # re-enriched on a thread: the worker would run out again
    assert warnings(caplog) == [f"batch {batch_id} (fixture): {WARNING}"]
    assert query(database, "SELECT count(*) FROM alerts") == [(0,)]


async def test_a_small_census_upload_out_of_memory_is_imported_from_a_thread(
    database,
    db,
    served,
    tmp_path,
    caplog,
):
    path, _ = mmdb_file(tmp_path / "manager.mmdb")
    client, calls = await served(path, swaps={"_prepare": [cases.out_of_memory]})
    url, headers, body = await census_upload(database, db, client, tmp_path)
    with caplog.at_level(logging.WARNING, logger="atlas.orchestrator.upload_prep"):
        reply = await client.post(url, data=body, headers=headers)
    assert reply.status == 200, await reply.text()
    assert (await reply.json())["imported"]
    assert [name for name, _ in calls] == ["_prepare"]
    assert len(warnings(caplog)) == 1
    assert query(database, "SELECT status FROM batch_runs") == [("done",)]


async def test_when_both_steps_would_run_out_of_memory_the_first_try_stores_it(
    database, db, served, tmp_path, thread_reenrich
):
    """QA's probe (503 for ever at f10723a8): the prepare and the re-enrichment both run out of
    memory in a worker. Now the first try answers 200 with the rows, re-enriched on a thread, and
    the batch's recorded failure is forgotten (a later failure of it counts as a first)."""
    path, release = mmdb_file(tmp_path / "manager.mmdb", low=DE, high=US)
    swaps = {"_prepare": [cases.out_of_memory], "_reenrich": [cases.out_of_memory]}
    client, calls = await served(path, swaps=swaps)
    url, headers, _ = await census_upload(database, db, client, tmp_path)
    ((batch_id,),) = query(database, "UPDATE test_batches SET kind='pulse' RETURNING batch_id")
    directory = await measurement(tmp_path / "pulse", requests=3)
    enrichment(directory, release=DROPLET)
    body = pack(directory, tmp_path / "pulse.tar.gz").read_bytes()
    reply = await client.post(url, data=body, headers=headers)
    assert reply.status == 200, await reply.text()
    assert stored(database) == ([(0, [release])], [(3, 1)])
    assert [name for name, _ in calls] == ["_prepare"] and len(thread_reenrich) == 1
    assert batch_id not in client.server.app[CPU_POOL_KEY]._failed


async def test_a_crashed_task_keeps_today_s_answers(database, db, served, tmp_path):
    path, _ = mmdb_file(tmp_path / "manager.mmdb")
    client, _ = await served(path, swaps={"_prepare": [cases.die, cases.die]})
    url, headers, body = await census_upload(database, db, client, tmp_path)
    reply = await client.post(url, data=body, headers=headers)
    assert reply.status == 503 and (await reply.json()) == {"error": "ingest_busy"}
    reply = await client.post(url, data=body, headers=headers)
    assert reply.status == 422
    assert await reply.json() == {"error": "ingest_rejected", "reason": "enrichment_failed"}
    ((status, error),) = query(database, "SELECT status,error FROM batch_runs")
    assert (status, error) == ("failed", "upload preparation failed twice: its worker died")


async def test_a_run_out_of_memory_is_marked_and_its_key_can_be_forgotten():
    workers = CpuPool(1, None)
    try:
        with pytest.raises(PoolFailed) as failed:
            await workers.call(5, cases.out_of_memory)
        assert failed.value.out_of_memory and not failed.value.repeated
        assert 5 in workers._failed
        workers.forget(5)
        workers.forget(6)  # a key never recorded: nothing to do
        assert workers._failed == {}
        with pytest.raises(PoolFailed) as died:
            await workers.call(5, cases.die)
        assert not died.value.out_of_memory and not died.value.repeated
    finally:
        workers.close()
