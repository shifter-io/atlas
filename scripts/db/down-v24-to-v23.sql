-- DB-DOWN-24-1 (#1551): the down step from schema v24 back to v23, so a code rollback over the
-- v24 release (PULSE-REFUSED-SKIP-1, #1564) to a v23 release (07cf0e3d) stays possible. v24 only
-- added batch_runs.refused_count and payment_count: the refusal counts of runs that were not
-- imported. No measurement data lives there. In one transaction it:
--   1. sets lock_timeout (5 s) and the search path to the tables' schema, then pg_temp (a temp
--      table named like a table, e.g. a refused-runs-correction.sql temp backup, never takes a
--      name here);
--   2. refuses unless schema_versions holds exactly one record, version 24 (as storage.migrate()
--      records it), and batch_runs has both columns; it prints that record's checksum. A v23, a
--      v25, two records or a missing column are refused;
--   3. refuses while a calculation holds its lock (advisory 817452908, run_lock.KEY, or
--      817452902, rollups.LOCK), and when it cannot lock batch_runs within lock_timeout;
--   4. prints how many batch_runs rows hold a refused_count or payment_count: what it drops;
--   5. drops both columns and replaces the v24 record with (23, the rollback target's checksum),
--      the one record that target's storage.initialize() accepts; the calculated layer is the
--      same in v23 and v24;
--   6. checks before the COMMIT that the version is 23 and that neither column exists.
-- It leaves the not_measured_hours rows tagged 'account refused (PULSE-REFUSED-SKIP-1)' and the
-- failed, not-imported runs (error 'account refused: ...', run_key NULL): both are valid v23 data.
-- Every refusal changes nothing.
--
-- When it may run: only with the orchestrator stopped and no calculation running (a v24
-- orchestrator writes the columns, and a v24 build refuses the v23 database), and only right
-- before starting a v23 release. The order:
--   1. stop the orchestrator;
--   2. check that no calculate scope is running;
--   3. this down step: the dry run, then the apply;
--   4. install the v23 release:
--        bash scripts/server-setup.sh <production|staging> --ref <v23 commit>;
--   5. start.
-- The v23 checksum is the rollback target's: storage records sha256 of its schema.sql as Python
-- reads it. The default is 07cf0e3d's; check it, or compute another v23 target's, from a clone:
--   git show <v23 commit>:src/atlas/schema.sql | python3 -I -c \
--     'import hashlib,sys; print(hashlib.sha256(sys.stdin.read().encode()).hexdigest())'
--   Dry run (the default): everything is done, printed and rolled back.
--     psql "<connection>" -X [-v v23_checksum=<hex>] -f scripts/db/down-v24-to-v23.sql
--   Apply: the same with -v apply=1.
-- Run with \i from an interactive psql, an error leaves that session's transaction aborted:
-- ROLLBACK; then.
\set ON_ERROR_STOP on
\if :{?apply}
\else
\set apply 0
\endif
\if :{?v23_checksum}
\else
\set v23_checksum 4d08468cdbd83445438beb41ca1c3d22be5b160b5d0adc71503392c49d6ff711
\endif
BEGIN;
SET LOCAL lock_timeout = '5s';
SELECT :'v23_checksum' ~ '^[0-9a-f]{64}$' AS valid_checksum,
 coalesce((SELECT s FROM unnest(current_schemas(false)) WITH ORDINALITY u(s, i)
 WHERE left(s, 8) <> 'pg_temp_' AND to_regclass(format('%I.schema_versions', s)) IS NOT NULL
 ORDER BY i LIMIT 1), '') AS tables_schema \gset
\if :valid_checksum
\else
DO $$BEGIN RAISE EXCEPTION 'refused: v23_checksum must be 64 lowercase hex digits: nothing was '
 'changed'; END$$;
\endif
SELECT :'tables_schema' <> '' AS found_schema \gset
\if :found_schema
\else
DO $$BEGIN RAISE EXCEPTION 'refused: no schema_versions table on the search path: nothing was '
 'changed'; END$$;
\endif
SET LOCAL search_path = :"tables_schema", pg_temp;
-- 2: one record, version 24, and both columns.
SELECT coalesce(string_agg(version || ' ' || checksum, ', ' ORDER BY version), 'none') AS found,
 count(*) = 1 AND min(version) = 24 AND (SELECT count(*) FROM pg_attribute
  WHERE attrelid = 'batch_runs'::regclass AND NOT attisdropped
   AND attname IN ('refused_count', 'payment_count')) = 2 AS at_v24
FROM schema_versions \gset
\echo schema_versions holds: :found
\if :at_v24
\else
DO $$BEGIN RAISE EXCEPTION 'refused: not a v24 database (schema_versions must hold one record, '
 'version 24, and batch_runs both refused_count and payment_count): nothing was changed'; END$$;
\endif
-- 3: no calculation, and batch_runs locked within lock_timeout.
DO $$BEGIN
 IF NOT (pg_try_advisory_xact_lock(817452908) AND pg_try_advisory_xact_lock(817452902)) THEN
  RAISE EXCEPTION 'refused: a calculation holds its lock (advisory lock 817452908, run_lock.KEY, '
   'or 817452902, rollups.LOCK): nothing was changed; run this again once it has finished';
 END IF;
END$$;
DO $$BEGIN
 LOCK TABLE batch_runs IN ACCESS EXCLUSIVE MODE;
EXCEPTION WHEN lock_not_available THEN
 RAISE EXCEPTION 'refused: batch_runs is in use (not locked within lock_timeout %; is the '
  'orchestrator or a calculation still running?): nothing was changed',
  current_setting('lock_timeout');
END$$;
-- 4 and 5.
SELECT count(*) AS dropped_counts FROM batch_runs
WHERE refused_count IS NOT NULL OR payment_count IS NOT NULL \gset
\echo batch_runs rows whose refused_count or payment_count is dropped: :dropped_counts
ALTER TABLE batch_runs DROP COLUMN refused_count, DROP COLUMN payment_count;
DELETE FROM schema_versions WHERE version = 24;
INSERT INTO schema_versions(version, checksum) VALUES (23, :'v23_checksum');
-- 6: the v23 record alone, and neither column left.
SELECT coalesce((SELECT array_agg(ROW(version, checksum)::text) FROM schema_versions)
 = ARRAY[ROW(23, :'v23_checksum')::text], false)
 AND NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid = 'batch_runs'::regclass
  AND attname IN ('refused_count', 'payment_count') AND NOT attisdropped) AS at_v23 \gset
\if :at_v23
\else
DO $$BEGIN RAISE EXCEPTION 'the down step did not reach v23: nothing was changed'; END$$;
\endif
\if :apply
COMMIT;
\echo applied: the schema is v23 ( :v23_checksum ); install the v23 release next, then start
\else
ROLLBACK;
\echo dry run: rolled back, nothing changed; run again with -v apply=1 to keep it
\endif
