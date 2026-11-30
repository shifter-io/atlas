"""TAPE-NOTMEASURED-1: the tape shows where an outage closed as not measured ended.

The rules that close an outage as 'not_measured' (pulse_unmeasured.close_unmeasured,
OUTAGE-NOT-MEASURED-1; pulse_stale.close_not_measured and close_untested, OUTAGE-STALE-1) write
no 'recovered': nothing was measured to recover. Without an event of its own, the outage's
'down' on the public tape read as an outage that never ended. So each rule, as it closes
outages, gives their end one neutral event (signal 0, severity info) at the outage's end, which
claims no recovery (write_ends()):

- pulse_end_not_measured: a network outage's (batch_id NULL), one per network and end with all
  its rows in `outage_ids`, as pulse_recovered; only where its pulse_down is on the tape.
- end_not_measured: a per-country outage's (pulse or census, `data.source`), with its country
  and region, only where the tape shows a 'down' of the network in that country (from a day
  before the outage's start to its end) with no 'recovered' or end_not_measured there after it:
  an outage no 'down' announced, or whose 'down' a later pulse or an earlier end already ended,
  gets no end.

data: events.outage_end_data, where duration_s is the time measured down. An end already on the
tape is never written again, and one in a month without a test_events partition (older than
the tape keeps, retention.events_days) is not written. scripts/tape_end_not_measured.py writes,
with the same ENDS_SQL, the ends of the outages closed before this rule ran.
"""

from __future__ import annotations

import psycopg

from .events import END_NOT_MEASURED, PULSE_END_NOT_MEASURED, EventRow, emit, outage_end_data

# The not-measured ends of the outages %(ids)s (all of them when NULL) since %(since)s that the
# tape lacks, oldest first: network outages grouped by network and end (country_code NULL),
# per-country ones one by one.
ENDS_SQL = f"""
WITH closed AS (
 SELECT * FROM outages o WHERE o.end_reason='not_measured' AND o.ended_at>=%(since)s
 AND (%(ids)s::bigint[] IS NULL OR o.outage_id=ANY(%(ids)s::bigint[]))
), ends AS (
 SELECT o.product_id,NULL::char(2) AS country_code,NULL::smallint AS region_id,
  NULL::text AS source,o.ended_at AS at,min(o.started_at) AS down_since,
  array_agg(o.outage_id ORDER BY o.outage_id) AS outage_ids
 FROM closed o WHERE o.source='pulse' AND o.batch_id IS NULL GROUP BY o.product_id,o.ended_at
 HAVING EXISTS (SELECT 1 FROM test_events e WHERE e.kind='pulse_down'
  AND e.product_id=o.product_id AND e.at=min(o.started_at))
 UNION ALL
 SELECT o.product_id,o.country_code,o.region_id,o.source,o.ended_at,o.started_at,
  ARRAY[o.outage_id]
 FROM closed o WHERE o.batch_id IS NOT NULL AND EXISTS (SELECT 1 FROM test_events d
  WHERE d.kind='down' AND d.product_id=o.product_id AND d.country_code=o.country_code
  AND d.at>=o.started_at-interval '1 day' AND d.at<=o.ended_at AND NOT EXISTS (SELECT 1
  FROM test_events r WHERE r.kind IN ('recovered','{END_NOT_MEASURED}')
  AND r.product_id=o.product_id AND r.country_code=o.country_code AND r.at>=d.at))
)
SELECT n.* FROM ends n WHERE NOT EXISTS (SELECT 1 FROM test_events e
 WHERE e.kind IN ('{PULSE_END_NOT_MEASURED}','{END_NOT_MEASURED}')
 AND e.product_id=n.product_id AND e.at=n.at AND e.data->'outage_ids'->0=to_jsonb(n.outage_ids[1]))
 AND to_regclass('test_events_'||to_char(n.at AT TIME ZONE 'UTC','YYYY_MM')) IS NOT NULL
ORDER BY n.at,n.product_id,n.country_code NULLS FIRST
"""
ALL_TIME = "-infinity"


def end_event(row: dict) -> EventRow:
    """The tape event of one ENDS_SQL row."""
    data = outage_end_data(row["at"], row["down_since"], tuple(row["outage_ids"]))
    if row["country_code"] is None:
        return EventRow(
            kind=PULSE_END_NOT_MEASURED, at=row["at"], product_id=row["product_id"], data=data
        )
    return EventRow(
        kind=END_NOT_MEASURED,
        at=row["at"],
        product_id=row["product_id"],
        country_code=row["country_code"],
        region_id=row["region_id"],
        data=data | {"source": row["source"]},
    )


async def write_ends(conn: psycopg.AsyncConnection, outage_ids: list[int]) -> int:
    """Write the tape ends of these outages, just closed as not measured, that the tape lacks;
    returns how many events. Call in the transaction that closed them."""
    if not outage_ids:
        return 0
    params = {"ids": sorted(outage_ids), "since": ALL_TIME}
    rows = await (await conn.execute(ENDS_SQL, params)).fetchall()
    for row in rows:
        await emit(conn, end_event(row))
    return len(rows)
