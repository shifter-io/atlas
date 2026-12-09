"""CALC-DBRESTART-2: the job db_restart raises one info alert when the server start time changes."""

import contextlib
import logging
import sys

import psycopg
import pytest
from server_alerts_fake import Server

from atlas.orchestrator import db_restart
from atlas.orchestrator.db import put_setting, setting
from atlas.orchestrator.events import raise_alert
from atlas.storage import connect

pytest_plugins = ["test_storage", "orchestrator_cases"]

ALERTS = "SELECT kind, severity, dedupe_key, data, message FROM alerts WHERE kind=%s"
EARLIER = "2026-12-01T00:00:00+00:00"


async def alerts(db):
    async with db.connection() as conn:
        return await (await conn.execute(ALERTS, (db_restart.KIND,))).fetchall()


async def stored(db):
    async with db.connection() as conn:
        return await setting(conn, db_restart.KEY)


async def test_the_first_run_stores_the_start_time_and_raises_nothing(db):
    result = await db_restart.check(db)
    assert result == {"start": result["start"], "restarted": False}
    assert await stored(db) == result["start"]
    assert await alerts(db) == []
    assert await db_restart.check(db) == {"start": result["start"]}
    assert await alerts(db) == []


async def test_a_changed_start_time_raises_one_info_alert_once(db):
    async with db.connection() as conn:
        await put_setting(conn, db_restart.KEY, EARLIER)
    result = await db_restart.check(db)
    current = result["start"]
    assert result == {"start": current, "restarted": True}
    [row] = await alerts(db)
    assert row["severity"] == "info" and row["dedupe_key"] == f"db_restarted:{current}"
    assert row["data"] == {"previous": EARLIER, "current": current}
    assert row["message"].startswith(f"the database server restarted at {current};")
    assert await stored(db) == current
    assert await db_restart.check(db) == {"start": current}  # the same start: nothing new
    assert len(await alerts(db)) == 1


class _Down:
    """A pool whose server is down: every connection attempt fails."""

    @contextlib.asynccontextmanager
    async def transaction(self):
        raise psycopg.OperationalError("connection refused")
        yield


async def test_a_server_that_cannot_be_read_raises_nothing_and_logs_one_line(db, caplog):
    with caplog.at_level(logging.WARNING, logger=db_restart.__name__):
        result = await db_restart.check(_Down())
    assert result == {"skipped": "the database server cannot be read"}
    assert len(caplog.records) == 1 and "cannot be read" in caplog.records[0].getMessage()
    assert await alerts(db) == []


async def raise_rows(db, *rows):
    """Open alerts (kind, severity), each with its own dedupe key."""
    async with db.transaction() as conn:
        for kind, severity in rows:
            await raise_alert(conn, kind, "x", severity=severity, dedupe_key=f"{kind}:{severity}")


async def test_its_own_rows_are_acknowledged_once_an_hour_old_and_no_other(db):
    """And the other digest-only info rows, a Chrome update's (CHROME-AUTO-UPDATE-1)."""
    updated = ("browser_chrome_updated", "info")
    await raise_rows(db, (db_restart.KIND, "info"), ("other", "info"), updated)
    async with db.connection() as conn:
        await conn.execute("UPDATE alerts SET first_at=now()-interval '61 minutes'")
        await raise_rows(db, (db_restart.KIND, "minor"))  # a newer one waits for its hour
    assert (await db_restart.check(db))["acknowledged"] == 2
    async with db.connection() as conn:
        rows = await conn.execute(
            "SELECT dedupe_key FROM alerts WHERE acknowledged_at IS NULL ORDER BY 1"
        )
        assert [r["dedupe_key"] for r in await rows.fetchall()] == [
            "db_restarted:minor",
            "other:info",
        ]
    assert "acknowledged" not in await db_restart.check(db)


@pytest.mark.skipif(sys.platform != "linux", reason="GNU tools (stat -c, flock)")
async def test_the_router_reads_this_info_kind_only_and_the_direct_posts_none(
    database, db, tmp_path
):
    """server-alerts.sh's own queries on a real alerts table: route_alerts (the router, which
    sends db_restarted to the digest) reads the open db_restarted info row and no other info
    row; check_alerts (which posts every row it reads) reads no info row at all."""
    await raise_rows(db, (db_restart.KIND, "info"), ("other", "info"), ("disk", "major"))
    server = Server(tmp_path)
    (server.home / "atlas" / "production" / "alerts-state").mkdir(parents=True)
    server.database()
    server.unit("atlas-orchestrator.service", ActiveEnterTimestamp="@1")
    server.check()  # the first check_alerts reads only the newest id
    server.check()
    queries = [a[-1] for a in server.argv() if a[0] == "psql" and "FROM alerts" in a[-1]]
    routed = [q for q in queries if "acknowledged_at IS NULL" in q][-1]
    posted = [q for q in queries if "alert_id >" in q][-1]
    with connect(database) as conn:
        assert sorted(r[1] for r in conn.execute(routed)) == ["db_restarted", "disk"]
        assert [r[1] for r in conn.execute(posted)] == ["disk"]
