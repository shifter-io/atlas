-- FREEZE-FAULT-1: record the hours an operator correction removed as not measured
-- (not_measured_hours, schema v23). A correction that removes a network's runs, outages or events
-- because they measured our own setup, not the network, records every UTC hour whose network
-- rows it removed, so a held window's lift rule counts those hours as covered (docs/index.html,
-- "A network that is not measured"). A correction script runs the same INSERT in its own
-- transaction; this file records them alone, also for a correction already made.
--
-- The hours are every UTC hour that overlaps [from, until): from is rounded down to its hour and
-- until is exclusive. An hour already recorded for the product keeps its row.
--   Dry run (the default): the hours are added, listed and rolled back.
--     psql "<connection>" -X -v product=<product_id> -v from='<UTC time>' \
--       -v until='<UTC time>' -v reason='<why>' -f scripts/db/not-measured-hours.sql
--   Apply: the same with -v apply=1.
-- Undo: DELETE FROM not_measured_hours WHERE product_id=<product_id> AND reason='<why>';
\set ON_ERROR_STOP on
\if :{?apply}
\else
\set apply 0
\endif
BEGIN;
INSERT INTO not_measured_hours(product_id,hour,reason)
SELECT :'product'::integer, h, :'reason'
FROM generate_series(date_trunc('hour', :'from'::timestamptz, 'UTC'),
  :'until'::timestamptz - interval '1 microsecond', interval '1 hour') h
ON CONFLICT DO NOTHING;
SELECT product_id, count(*) AS hours, min(hour) AS first, max(hour) AS last
FROM not_measured_hours WHERE product_id = :'product'::integer AND reason = :'reason'
GROUP BY 1;
\if :apply
COMMIT;
\else
\echo dry run: rolled back
ROLLBACK;
\endif
