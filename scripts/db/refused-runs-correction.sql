-- REFUSED-FIX-1 (#1544): remove a network's runs that its gateway refused for our login or
-- account (proxy_auth: a 407, 401, 402 or the 403 forbidden host; proxy_login.py), so they leave
-- its figures at the next build, with no recount. Those runs measured our setup, not the network.
-- A partly refused run is removed too: its refusals are ours, and the few real successes it
-- loses are the smaller error (printed). Clean runs in the span are never touched. In one
-- transaction it:
--   1. takes the calculation's locks (advisory 817452908, calculated/run_lock.py KEY, and
--      817452902, rollups.LOCK) until it ends, or refuses while a calculation holds one, and
--      sets search_path to the tables' schema, then pg_temp (refused-runs-begin.sql);
--   2. selects the product's pulse, census and load batch runs (browser runs only with
--      -v browser=1: a browser run's proxy_auth can be Chrome's fault, a person judges it first)
--      started in [from, until) with any refused request, and prints per kind how many were
--      mostly refused, partly refused (with their successes) and clean;
--   3. backs up every row it changes or deletes (where: below) and, with -v csv=<file>, writes
--      one CSV of (table, JSON row) lines of those backups before the COMMIT, reads it back and
--      refuses unless each table's rows in it equal its backup's (printed);
--   4. sets those batch_runs failed by our side (error 'account refused: <reason>', run_key
--      NULL) and deletes their test_runs rows and every child of test_runs (found from the
--      foreign keys, so a child added later is not missed);
--   5. deletes the outages those runs opened that started in [from, until), with the
--      'recovered' event that ended each (the data ended it), and every tape event of those runs
--      (their batch and
--      network), each listed first, and takes the events off test_event_buckets; it refuses
--      while an outage those runs opened is still open, or started before from (a pulse outage
--      starts at the last healthy sighting: set from at or before it, or a person judges it);
--   6. records every UTC hour a removed run touched in not_measured_hours (FREEZE-FAULT-1);
--   7. deletes the rollup marks (calculated_geo_rollups, calculated_pulse_rollups) of those hours
--      and of every hour that held one of their buckets, so the next build counts them again
--      from the corrected rows (calculated/rollups.py);
--   8. commits only with -v apply=1 and -v expect=<the run count of the dry run> (not 0), and
--      only when the backups equal what was deleted and no tape count went negative.
-- -v cause=echo_403 (ECHO-REFUSED-FIX-1, #1578; the default is cause=proxy_auth, as above): runs
-- the gateway's bare 403 to our IP-check host failed (ECHO-REFUSED-1, from 10-11 Dec 2026). Step 2
-- is refused-runs-echo-select.sql (the echo-target pulse, census and load runs and the daily runs
-- whose 403s are MORE than -v min_share, default 0.10, of their requests; the share histogram;
-- their country_verdicts and the fleet memo rows those fed), step 5 refused-runs-echo-outages.sql
-- (every outage started in the span, with or without a batch link; those begun before from cut at
-- from). Never with -v browser=1. The operator's runbook, per network, one at a time:
--   1. from: fleetproxy and proxyempire 2026-12-11 10:00Z; nodemaven the first hour whose bare
--      403s are at least 10% of its echo answers (about 2026-12-10 13:00-15:00Z), read with
--        SELECT date_trunc('hour', br.started_at) AS hour, sum(coalesce((r.summary->
--         'status_codes'->>'403')::bigint, 0)) * 100 / nullif(sum(br.requests), 0) AS pct_403
--        FROM batch_runs br JOIN test_batches b USING(batch_id) JOIN test_runs r USING(run_key)
--        WHERE br.product_id = <product_id> AND b.target_id IN ('generic_http', 'generic_https')
--         AND br.started_at >= '2026-12-10' GROUP BY 1 ORDER BY 1;
--      until: the apply's own hour start. Reason: 'the gateway refused the IP-check host <host>
--      (bare 403)'.
--   2. The dry run. The architect reviews each network's first: the share histogram (more than a
--      handful of runs at 10-20%: stop, the architect sets min_share), the per-kind counts,
--      linked, unlinked and cut outages, events per kind, and verdict_country_days and
--      memo_buckets_fed beside removed_observed_ips, from which the architect decides ip_refresh
--      (memo rows fed and about 0 removed IPs: -v ip_refresh=1 on that apply, with its timing).
--   3. The apply with expect. Then scripts/tape_end_not_measured.py (its dry run, then --apply)
--      writes the cut outages' not-measured ends; its list is checked against the dry run's cut
--      list.
--      To undo an apply after that (ECHO-REFUSED-FIX-2, #1581), the ORDER matters: the apply cut
--      those outages at from (end_reason not_measured) and the tape tool then wrote their end
--      events at from. If the correction's undo ran first, it would put the outages' old ends
--      back and the tape would keep the end events written at from. So: first
--        python scripts/tape_end_not_measured.py --database-file <database.toml> --undo <its CSV>
--      (the CSV of its --apply), and check that it removed the events it wrote (its printed
--      count equals the CSV's lines; a second undo removes none); only then the correction's
--      printed undo, or refused-runs-restore.sql from the CSV. The dry run's cut-outage list is
--      the reference for both steps. Nothing refuses a wrong order: the undo statements do not
--      look for those end events.
--   4. Until ECHO-REFUSED-1 is deployed, repeat (daily) with from = the previous until; a repeat
--      is applied after its dry run with expect and only its counts are reported, unless it shows
--      more than a handful of low_403_left_out or partly refused runs, a cut outage or an open
--      outage: then the architect judges it.
-- The fleet IP memos and the IP state only ever add (calculated/fleet_verdicts.py): the IPs the
-- removed runs observed stay counted there until they leave the 31-day window or a recount.
-- The script prints how many (removed_observed_ips). -v ip_refresh=1 empties those five tables
-- (fleet_verdicts.EMPTY, backed up; the undo empties them again rather than restore them, which
-- is right whatever ran since), so the next build folds its whole window again: one slow
-- build. Use it only when the correction removes many real successful observations (an
-- echo-host case like 27 Nov's), right after a build finished, never in HH:50-HH:15 and never
-- near the first build of the UTC day.
-- Where the backups go (REFUSED-FIX-2, #1547), refused at the start, before any change, when the
-- role may not:
--   -v backup=schema (the default): a new schema refused_fix_<product>_<UTC time>_<reason>,
--     kept until someone drops it. It needs CREATE on the database.
--   -v backup=temp: the session's temp tables (pg_temp, the TEMP privilege, PUBLIC's by
--     default), named like the tables, and -v csv=<file> is required. Use it when the role has no
--     CREATE on the database, as production's operator role proxy_reviews (9 Dec). The temp
--     tables, and the printed undo that reads them, last only until the session ends; after
--     that the CSV is the backup and refused-runs-restore.sql the undo. So run it from an
--     interactive psql with \i, not -f, and keep the session open until the CSV and the rows
--     are checked. An error leaves that session's transaction aborted: ROLLBACK; then, and
--     \o to end a CSV output it may have left open. Temp mode refuses a session that already
--     holds temp tables (an earlier apply's backups): they would go into the CSV.
-- The CSV file must not exist yet (refused at the start: it may be an earlier apply's only
-- backup); a dry run deletes its own CSV after the rollback. Give a path without ~ (the
-- read-back runs it through sh, which does not expand a quoted ~).
-- Times without an offset are UTC (the session's time zone is set to UTC).
--   Dry run (the default): everything is done, printed and rolled back.
--     psql "<connection>" -X -v product=<product_id> -v from='<UTC time>' -v until='<UTC time>' \
--       -v reason='<why>' [-v csv=<file>] [-v ip_refresh=1] [-v cause=echo_403] \
--       -f scripts/db/refused-runs-correction.sql
--   Apply: the same with -v apply=1 -v expect=<runs to remove, as the dry run printed>.
--   Undo: the statements it prints from BEGIN; to COMMIT; (they read the backup schema). With
--     -v cause=echo_403, if tape_end_not_measured.py ran after the apply, its --undo runs FIRST
--     (runbook step 3).
--   Temp mode, from the repository folder (the dry run, then the apply, in one session):
--     psql "<connection>" -X
--     \set product <product_id>
--     \set from '<UTC time>'
--     \set until '<UTC time>'
--     \set reason '<why>'
--     \set backup temp
--     \set csv <file>
--     \i scripts/db/refused-runs-correction.sql
--     \set apply 1
--     \set expect <runs to remove, as the dry run printed>
--     \i scripts/db/refused-runs-correction.sql
--   After the COMMIT the apply checks the rows themselves and prints runs_left (0) and
--   failed_batch_runs (the run count), each table named with the tables' schema it found. After
--   the COMMIT the temp schema is searched first again, so a check by hand in that session names
--   it too (<schema>: public in production):
--     SELECT count(*) FROM <schema>.test_runs
--      WHERE run_key IN (SELECT run_key FROM pg_temp.test_runs);
--     SELECT count(*) FROM <schema>.batch_runs br
--      JOIN pg_temp.batch_runs k USING(batch_id, product_id)
--      WHERE br.status = 'failed' AND br.run_key IS NULL;
--   Undo in that session: the printed statements (for echo_403 after tape_end_not_measured.py
--   ran: its --undo first, runbook step 3). Undo once it has ended, from the CSV:
--     psql "<connection>" -X -v csv=<file> [-v apply=1] -f scripts/db/refused-runs-restore.sql
\set ON_ERROR_STOP on
\if :{?apply}
\else
\set apply 0
\endif
\if :{?browser}
\else
\set browser 0
\endif
\if :{?ip_refresh}
\else
\set ip_refresh 0
\endif
\if :{?backup}
\else
\set backup schema
\endif
\if :{?cause}
\else
\set cause proxy_auth
\endif
\if :{?min_share}
\else
\set min_share 0.10
\endif
SELECT :'cause' = 'echo_403' AS echo, :'cause' IN ('proxy_auth', 'echo_403') AS known_cause,
 NOT (:'cause' = 'echo_403' AND :'browser' = '1') AS cause_fits,
 :'min_share' ~ '^0?[.][0-9]*[1-9][0-9]*$' AS share_fits \gset
\if :known_cause
\else
DO $$BEGIN RAISE EXCEPTION 'cause must be proxy_auth or echo_403: nothing was changed'; END$$;
\endif
\if :cause_fits
\else
DO $$BEGIN RAISE EXCEPTION 'cause=echo_403 never selects browser runs (no -v browser=1): nothing '
 'was changed'; END$$;
\endif
\if :share_fits
\else
DO $$BEGIN RAISE EXCEPTION 'min_share must be a decimal between 0 and 1, like 0.10: nothing was '
 'changed'; END$$;
\endif
\if :apply
\if :{?expect}
\else
\echo 'apply needs -v expect=<the run count the dry run printed>: nothing was changed'
DO $$BEGIN RAISE EXCEPTION 'apply without expect'; END$$;
\endif
\endif
SELECT :'backup' = 'temp' AS temp_mode, :'backup' IN ('schema', 'temp') AS known_mode,
 has_database_privilege(current_user, current_database(), 'TEMP') AS may_temp,
 :'backup' = 'temp' OR has_database_privilege(current_user, current_database(), 'CREATE')
 AS may_schema \gset
\if :known_mode
\else
DO $$BEGIN RAISE EXCEPTION 'backup must be schema or temp: nothing was changed'; END$$;
\endif
\if :temp_mode
\if :{?csv}
\else
DO $$BEGIN RAISE EXCEPTION 'backup=temp needs -v csv=<file>, the only backup once the session '
 'ends: nothing was changed'; END$$;
\endif
\endif
\if :may_temp
\else
DO $$BEGIN RAISE EXCEPTION 'this role has no TEMP privilege on the database for the temp '
 'tables: nothing was changed'; END$$;
\endif
\if :may_schema
\else
DO $$BEGIN RAISE EXCEPTION 'this role has no CREATE on the database for the backup schema: run '
 'with -v backup=temp -v csv=<file> (session temp tables and the CSV); nothing was changed';
END$$;
\endif
\if :temp_mode
SELECT NOT EXISTS (SELECT FROM pg_class WHERE relnamespace = pg_my_temp_schema()
 AND relkind IN ('r', 'p')) AS no_temp_tables \gset
\if :no_temp_tables
\else
DO $$BEGIN RAISE EXCEPTION 'this session already holds temp tables (an earlier apply''s '
 'backups?), which would go into the CSV: run it from a new session; nothing was changed';
END$$;
\endif
\endif
\if :{?csv}
\setenv REFUSED_FIX_CSV :csv
\copy (SELECT 1 WHERE false) TO PROGRAM 'test ! -e "$REFUSED_FIX_CSV" || { echo "the CSV file exists (maybe the only backup of an earlier apply): choose another; nothing was changed" >&2; exit 1; }'
\endif
\ir refused-runs-begin.sql
SELECT set_config('refused_fix.valid', (:'from'::timestamptz < :'until'::timestamptz
 AND :'reason' <> '')::text, true) IS NULL AS unset \gset
DO $$BEGIN
 IF current_setting('refused_fix.valid') <> 'true' THEN
  RAISE EXCEPTION 'from must be before until and reason not empty: nothing was changed';
 END IF;
END$$;
SELECT CASE WHEN :'backup' = 'temp' THEN 'pg_temp' ELSE 'refused_fix_' || (:'product')::integer
 || '_' || to_char(now() AT TIME ZONE 'UTC', 'YYYYMMDD"t"HH24MI') || '_'
 || left(trim(BOTH '_' FROM regexp_replace(lower(:'reason'), '[^a-z0-9]+', '_', 'g')), 30)
 END AS backup_ns \gset
SELECT set_config('refused_fix.backup', :'backup_ns', true) IS NULL AS unset \gset
\if :temp_mode
\else
CREATE SCHEMA :"backup_ns";
\endif
\if :echo
\ir refused-runs-echo-select.sql
\else
CREATE TEMP TABLE fix_runs ON COMMIT DROP AS
SELECT br.batch_id, br.product_id, br.run_key, b.kind, br.requests, br.successes,
 coalesce((r.summary->'errors'->>'proxy_auth')::bigint, 0) AS refused, r.started_at, r.finished_at
FROM batch_runs br JOIN test_batches b USING(batch_id) JOIN test_runs r ON r.run_key = br.run_key
WHERE br.product_id = :'product'::integer
 AND (b.kind IN ('pulse', 'census', 'load') OR b.kind = 'browser' AND :'browser' = '1')
 AND br.started_at >= :'from'::timestamptz AND br.started_at < :'until'::timestamptz;
SELECT kind, count(*) FILTER (WHERE refused > 0 AND refused >= 0.5 * requests) AS mostly_refused,
 count(*) FILTER (WHERE refused > 0 AND refused < 0.5 * requests) AS partly_refused,
 coalesce(sum(successes) FILTER (WHERE refused > 0 AND refused < 0.5 * requests), 0)
 AS partly_successes_removed, count(*) FILTER (WHERE refused = 0) AS clean_left_out
FROM fix_runs GROUP BY kind ORDER BY kind;
DELETE FROM fix_runs WHERE refused = 0;
\endif
SELECT count(*) AS runs, count(batch_id) AS batch_runs FROM fix_runs \gset
\echo runs to remove: :runs
CREATE TEMP TABLE fix_hours ON COMMIT DROP AS
SELECT DISTINCT h AS hour FROM fix_runs f, generate_series(date_trunc('hour', f.started_at, 'UTC'),
 greatest(f.started_at, f.finished_at - interval '1 microsecond'), interval '1 hour') h;
-- 3 and 4: the batch runs, every child of test_runs, then the runs.
CREATE TABLE :"backup_ns".batch_runs AS
SELECT br.* FROM batch_runs br JOIN fix_runs f USING(batch_id, product_id);
UPDATE batch_runs br SET status = 'failed', error = 'account refused: ' || :'reason',
 stop_reason = coalesce(br.stop_reason, 'error'), run_key = NULL
FROM fix_runs f WHERE br.batch_id = f.batch_id AND br.product_id = f.product_id;
DO $$
DECLARE
 backup text := current_setting('refused_fix.backup');
 c record;
 kept bigint;
 gone bigint;
BEGIN
 FOR c IN SELECT k.conrelid::regclass AS child, cl.relname, a.attname, k.conkey
  FROM pg_constraint k JOIN pg_class cl ON cl.oid = k.conrelid
  JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = k.conkey[1]
  WHERE k.contype = 'f' AND k.confrelid = 'test_runs'::regclass AND k.conparentid = 0
   AND k.conrelid <> 'batch_runs'::regclass ORDER BY cl.relname
 LOOP
  IF cardinality(c.conkey) <> 1 OR EXISTS (SELECT FROM pg_constraint
   WHERE contype = 'f' AND confrelid = c.child) THEN
   RAISE EXCEPTION '% has a key this script does not handle: nothing was changed', c.child;
  END IF;
  EXECUTE format('CREATE TABLE %I.%I AS SELECT t.* FROM %s t WHERE t.%I IN '
   '(SELECT run_key FROM fix_runs)', backup, c.relname, c.child, c.attname);
  GET DIAGNOSTICS kept = ROW_COUNT;
  EXECUTE format('DELETE FROM %s t WHERE t.%I IN (SELECT run_key FROM fix_runs)',
   c.child, c.attname);
  GET DIAGNOSTICS gone = ROW_COUNT;
  IF kept <> gone THEN
   RAISE EXCEPTION '%: % rows backed up, % deleted: nothing was changed', c.child, kept, gone;
  END IF;
  RAISE NOTICE '%: % rows backed up and deleted', c.relname, gone;
 END LOOP;
END$$;
CREATE TABLE :"backup_ns".test_runs AS
SELECT r.* FROM test_runs r WHERE r.run_key IN (SELECT run_key FROM fix_runs);
DELETE FROM test_runs WHERE run_key IN (SELECT run_key FROM fix_runs);
-- 5: the outages those runs opened (each in the span and ended, else refused), and the tape
-- events (listed first).
\if :echo
\ir refused-runs-echo-outages.sql
\else
CREATE TABLE :"backup_ns".outages AS
SELECT o.* FROM outages o JOIN fix_runs f USING(batch_id, product_id);
SELECT outage_id, country_code, source, batch_id, started_at, ended_at
FROM :"backup_ns".outages ORDER BY started_at, outage_id;
SELECT set_config('refused_fix.open', (SELECT count(*) FROM :"backup_ns".outages
 WHERE ended_at IS NULL)::text, true) IS NULL AS unset \gset
SELECT set_config('refused_fix.outside', coalesce((SELECT min(started_at) FROM :"backup_ns".outages
 WHERE started_at < :'from'::timestamptz OR started_at >= :'until'::timestamptz)::text, ''),
 true) IS NULL AS unset \gset
DO $$BEGIN
 IF current_setting('refused_fix.open') <> '0' THEN
  RAISE EXCEPTION 'an outage these runs opened is still open: a person judges it first; '
   'nothing was changed';
 END IF;
 IF current_setting('refused_fix.outside') <> '' THEN
  RAISE EXCEPTION 'an outage these runs opened started at %, outside [from, until): set from '
   'at or before it, or a person judges it; nothing was changed',
   current_setting('refused_fix.outside');
 END IF;
END$$;
CREATE TABLE :"backup_ns".test_events AS
SELECT e.* FROM test_events e WHERE e.product_id = :'product'::integer
 AND (e.batch_id IN (SELECT batch_id FROM fix_runs) OR e.kind = 'recovered' AND EXISTS (
  SELECT FROM :"backup_ns".outages o WHERE o.country_code = e.country_code AND o.ended_at = e.at
   AND o.end_reason IS NULL));
SELECT event_id, at, kind, batch_id, country_code, target_id, severity
FROM :"backup_ns".test_events ORDER BY at, event_id;
\endif
WITH removed AS (
 SELECT date_bin('30 minutes', at, '2000-01-01 00:00+00') AS bucket_start,
  coalesce(product_id, 0) AS product_id, CASE WHEN left(kind, 7) = 'census_'
  OR kind IN ('daily_test_started', 'daily_test_finished', 'estimate_hour_released') THEN 'census'
  WHEN left(kind, 6) = 'pulse_' THEN 'pulse' WHEN kind IN ('new_hosting_asn', 'ip_overlap')
  THEN 'audit' ELSE 'incident' END AS category, count(*)::integer AS n,
  (count(*) FILTER (WHERE signal > 0))::integer AS good,
  (count(*) FILTER (WHERE signal < 0))::integer AS bad
 FROM :"backup_ns".test_events GROUP BY 1, 2, 3)
UPDATE test_event_buckets b SET events = b.events - c.n, good = b.good - c.good,
 bad = b.bad - c.bad
FROM removed c WHERE b.bucket_start = c.bucket_start AND b.product_id = c.product_id
 AND b.category = c.category;
DELETE FROM test_events e USING :"backup_ns".test_events k
WHERE e.event_id = k.event_id AND e.at = k.at;
DELETE FROM outages WHERE outage_id IN (SELECT outage_id FROM :"backup_ns".outages);
-- 6 and 7: the hours the removed runs touched; the rollups of those and of their buckets' hours.
CREATE TABLE :"backup_ns".not_measured_hours (LIKE not_measured_hours);
WITH added AS (
 INSERT INTO not_measured_hours(product_id, hour, reason)
 SELECT :'product'::integer, hour, :'reason' FROM fix_hours ON CONFLICT DO NOTHING RETURNING *)
INSERT INTO :"backup_ns".not_measured_hours SELECT * FROM added;
CREATE TABLE :"backup_ns".rollup_hours AS
SELECT hour FROM fix_hours
UNION SELECT date_bin('1 hour', bucket_start, '2000-01-01 00:00+00') FROM :"backup_ns".run_buckets
UNION SELECT date_bin('1 hour', bucket_start, '2000-01-01 00:00+00')
FROM :"backup_ns".run_geo_buckets;
DELETE FROM calculated_geo_rollups WHERE hour IN (SELECT hour FROM :"backup_ns".rollup_hours);
DELETE FROM calculated_pulse_rollups WHERE hour IN (SELECT hour FROM :"backup_ns".rollup_hours);
\if :ip_refresh
CREATE TABLE :"backup_ns".calculated_bucket_ips AS SELECT * FROM calculated_bucket_ips;
CREATE TABLE :"backup_ns".calculated_ip_last_seen AS SELECT * FROM calculated_ip_last_seen;
CREATE TABLE :"backup_ns".calculated_scope_ip_last_seen AS SELECT * FROM calculated_scope_ip_last_seen;
CREATE TABLE :"backup_ns".calculated_ip_vectors AS SELECT * FROM calculated_ip_vectors;
CREATE TABLE :"backup_ns".calculated_ip_vector_state AS SELECT * FROM calculated_ip_vector_state;
DELETE FROM calculated_bucket_ips;
DELETE FROM calculated_ip_last_seen;
DELETE FROM calculated_scope_ip_last_seen;
DELETE FROM calculated_ip_vectors;
DELETE FROM calculated_ip_vector_state;
\endif
SELECT (SELECT count(*) FROM :"backup_ns".test_events) AS events_removed,
 (SELECT count(*) FROM :"backup_ns".outages) AS outages_removed,
 (SELECT count(*) FROM :"backup_ns".not_measured_hours) AS hours_recorded,
 (SELECT count(*) FROM :"backup_ns".rollup_hours) AS rollup_hours_to_recount,
 (SELECT count(DISTINCT ip_id) FROM :"backup_ns".ip_observations) AS removed_observed_ips,
 :'ip_refresh' = '1' AS ip_state_emptied;
-- 3: the CSV of every backup table (in temp mode also fix_runs and fix_hours, which a restore
-- skips), written before the COMMIT and read back: each table's rows in it equal its backup's.
\if :{?csv}
SELECT CASE WHEN :'backup' = 'temp' THEN (SELECT nspname FROM pg_namespace
 WHERE oid = pg_my_temp_schema()) ELSE :'backup_ns' END AS backup_at \gset
SELECT set_config('refused_fix.backup_at', :'backup_at', true) IS NULL AS unset \gset
\pset tuples_only on
\pset format unaligned
\o :csv
\qecho source_table,row
SELECT format('COPY (SELECT %L, to_jsonb(t)::text FROM %I.%I t) TO STDOUT WITH (FORMAT csv)',
 tablename, schemaname, tablename) FROM pg_tables WHERE schemaname = :'backup_at' ORDER BY 1 \gexec
\o
\pset tuples_only off
\pset format aligned
CREATE TEMP TABLE fix_csv (source_table text, data text) ON COMMIT DROP;
\copy fix_csv FROM PROGRAM 'cat "$REFUSED_FIX_CSV"' WITH (FORMAT csv, HEADER true)
CREATE TEMP TABLE fix_csv_counts ON COMMIT DROP AS
SELECT source_table, 0::bigint AS backup_rows, count(*) AS csv_rows FROM fix_csv GROUP BY 1;
DO $$
DECLARE
 t record;
 n bigint;
BEGIN
 FOR t IN SELECT schemaname, tablename FROM pg_tables
  WHERE schemaname = current_setting('refused_fix.backup_at')
   AND tablename NOT IN ('fix_csv', 'fix_csv_counts')
 LOOP
  EXECUTE format('SELECT count(*) FROM %I.%I', t.schemaname, t.tablename) INTO n;
  INSERT INTO fix_csv_counts VALUES (t.tablename, n, 0);
 END LOOP;
END$$;
SELECT source_table, sum(backup_rows) AS backup_rows, sum(csv_rows) AS csv_rows
FROM fix_csv_counts GROUP BY 1 ORDER BY 1;
SELECT coalesce(bool_and(b = c), false) AS csv_exact FROM (SELECT sum(backup_rows) AS b,
 sum(csv_rows) AS c FROM fix_csv_counts GROUP BY source_table) s \gset
\if :csv_exact
\else
\echo 'the CSV differs from the backups: nothing was changed'
DO $$BEGIN RAISE EXCEPTION 'the CSV differs from the backups'; END$$;
\endif
\endif
-- The undo, from the backups: the rows back, the memos of the changed hours counted again
-- (refused-runs-undo.sql, which refused-runs-restore.sql runs from the CSV).
\ir refused-runs-undo.sql
\pset tuples_only on
\pset format unaligned
\echo BEGIN;
SELECT line FROM fix_undo ORDER BY n, line;
\echo COMMIT;
\pset tuples_only off
\pset format aligned
-- 8: each table's backup equals what was deleted, and the set is the one the dry run showed.
SELECT (SELECT count(*) FROM :"backup_ns".batch_runs) = :batch_runs
 AND (SELECT count(*) FROM :"backup_ns".test_runs) = :runs
 AND NOT EXISTS (SELECT FROM test_runs WHERE run_key IN (SELECT run_key FROM fix_runs))
 AND NOT EXISTS (SELECT FROM test_events e JOIN :"backup_ns".test_events k USING(event_id, at))
 AND NOT EXISTS (SELECT FROM outages o JOIN :"backup_ns".outages k USING(outage_id))
 AND NOT EXISTS (SELECT FROM test_event_buckets WHERE product_id = :'product'::integer
  AND (events < 0 OR good < 0 OR bad < 0)) AS exact \gset
\if :echo
SELECT :'exact'::boolean AND (SELECT count(*) FROM outages o JOIN :"backup_ns".outages_cut k
  USING(outage_id) WHERE o.ended_at = :'from'::timestamptz AND o.end_reason = 'not_measured')
  = (SELECT count(*) FROM :"backup_ns".outages_cut)
 AND NOT EXISTS (SELECT FROM country_verdicts v JOIN :"backup_ns".country_verdicts k USING(run_key))
 AS exact \gset
\endif
\if :exact
\else
\echo 'the backups and the deletions differ: nothing was changed'
DO $$BEGIN RAISE EXCEPTION 'backups and deletions differ'; END$$;
\endif
\if :apply
SELECT :'expect'::bigint = :runs AND :runs > 0 AS expected \gset
\if :expected
COMMIT;
\if :temp_mode
\echo applied: the backups are the session temp tables (pg_temp) and the CSV :csv
\else
\echo applied: backup schema :backup_ns
\endif
SELECT (SELECT count(*) FROM :"tables_schema".test_runs
  WHERE run_key IN (SELECT run_key FROM :"backup_ns".test_runs)) AS runs_left,
 (SELECT count(*) FROM :"tables_schema".batch_runs br
  JOIN :"backup_ns".batch_runs k USING(batch_id, product_id)
  WHERE br.status = 'failed' AND br.run_key IS NULL) AS failed_batch_runs;
\else
\echo expect= :expect but the set holds :runs runs, or none: nothing was changed
DO $$BEGIN RAISE EXCEPTION 'expect differs from the set'; END$$;
\endif
\else
ROLLBACK;
\echo dry run: rolled back
\if :{?csv}
\! rm -f -- "$REFUSED_FIX_CSV"
\echo the dry run CSV is deleted: a rolled-back run backs up nothing
\endif
\endif
