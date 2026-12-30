-- HOUR-TOTALS-1b (#1621): the down step of the calculated layer from v25 back to v24, so a code
-- rollback over the release that brings calculated v25 (HOUR-TOTALS-1, #1615) stays possible: an
-- older release refuses a calculated layer it does not know. v25 only added three tables, the
-- closed hours' batch-run totals: a shadow that no figure reads and that a build adds up again.
-- The base schema (schema_versions) has its own version and down step (down-v25-to-v24.sql): this
-- one neither reads nor changes it. In one transaction it:
--   1. sets lock_timeout (2 s) and the search path to the layer's schema, then pg_temp (a temp
--      table named like a table never takes a name here);
--   2. refuses while a calculation (advisory 817452908, run_lock.KEY, or 817452902, rollups.LOCK,
--      which `atlas db-migrate` takes too) holds its lock;
--   3. refuses unless calculation_schema holds exactly one record, version 25 with #1615's
--      checksum, and the three tables exist; it prints the record;
--   4. refuses when it cannot lock the three tables within lock_timeout;
--   5. prints the hours and the size it drops, drops calculated_hour_cells,
--      calculated_hour_countries and calculated_hour_marks, and replaces the v25 record with v24's,
--      the one record that release's store.initialize() accepts;
--   6. checks before the COMMIT that v24's record is the only one and none of the tables is left.
-- Every refusal changes nothing. The setting calculate.hour_totals stays as it is: v24 code never
-- reads it, and after the next `atlas db-migrate` a "shadow" fills the empty tables again.
--
-- When it may run: only with the orchestrator stopped and no calculation running, and only right
-- before starting a release with calculated v24. The order:
--   1. stop the orchestrator;
--   2. check that no calculate scope is running;
--   3. this down step, as the tables' owner (the admin login): the dry run, then the apply;
--   4. install the older release:
--        bash scripts/server-setup.sh <production|staging> --ref <older commit>;
--   5. start.
--   Dry run (the default): everything is done, printed and rolled back.
--     psql "<connection>" -X -f scripts/db/down-calc-v25-to-v24.sql
--   Apply: the same with -v apply=1.
-- Run with \i from an interactive psql, an error leaves that session's transaction aborted:
-- ROLLBACK; then.
\set ON_ERROR_STOP on
\if :{?apply}
\else
\set apply 0
\endif
-- sha256 of src/atlas/calculated/schema.sql at each version (store_steps.schema()).
\set v25_checksum b7971bc680010e6573f3f3d397d00859f0ce330f8a1b4050a8d5a9d8d03ad9dd
\set v24_checksum 70829a250a316ab35aee84590ef5211b17fb76b172f9750c5510e7474f6a7595
BEGIN;
SET LOCAL lock_timeout = '2s';
SELECT coalesce((SELECT s FROM unnest(current_schemas(false)) WITH ORDINALITY u(s, i)
 WHERE left(s, 8) <> 'pg_temp_' AND to_regclass(format('%I.calculation_schema', s)) IS NOT NULL
 ORDER BY i LIMIT 1), '') AS layer_schema \gset
SELECT :'layer_schema' <> '' AS found_schema \gset
\if :found_schema
\else
DO $$BEGIN RAISE EXCEPTION 'refused: no calculation_schema table on the search path: nothing was '
 'changed'; END$$;
\endif
SET LOCAL search_path = :"layer_schema", pg_temp;
-- 2: no calculation and no migration, before the version is read.
DO $$BEGIN
 IF NOT (pg_try_advisory_xact_lock(817452908) AND pg_try_advisory_xact_lock(817452902)) THEN
  RAISE EXCEPTION 'refused: a calculation holds its lock (advisory lock 817452908, run_lock.KEY, '
   'or 817452902, rollups.LOCK): nothing was changed; run this again once it has finished';
 END IF;
END$$;
-- 3: one record, #1615's v25, and its three tables.
SELECT coalesce(string_agg(version || ' ' || checksum, ', ' ORDER BY version), 'none') AS found,
 count(*) = 1 AND min(version) = 25 AND min(checksum) = :'v25_checksum'
 AND to_regclass('calculated_hour_cells') IS NOT NULL
 AND to_regclass('calculated_hour_countries') IS NOT NULL
 AND to_regclass('calculated_hour_marks') IS NOT NULL AS at_v25
FROM calculation_schema \gset
\echo calculation_schema holds: :found
\if :at_v25
\else
DO $$BEGIN RAISE EXCEPTION 'refused: not the calculated v25 layer of HOUR-TOTALS-1 '
 '(calculation_schema must hold one record, version 25 with its checksum, and the three '
 'calculated_hour_ tables must exist): nothing was changed'; END$$;
\endif
-- 4: the tables locked within lock_timeout.
DO $$BEGIN
 LOCK TABLE calculated_hour_cells, calculated_hour_countries, calculated_hour_marks
  IN ACCESS EXCLUSIVE MODE;
EXCEPTION WHEN lock_not_available THEN
 RAISE EXCEPTION 'refused: a calculated_hour_ table is in use (not locked within lock_timeout %; '
  'is the orchestrator or a calculation still running?): nothing was changed',
  current_setting('lock_timeout');
END$$;
-- 5: the tables and the version.
SELECT count(*) AS hours, pg_size_pretty(pg_total_relation_size('calculated_hour_cells')
 + pg_total_relation_size('calculated_hour_countries')
 + pg_total_relation_size('calculated_hour_marks')) AS size FROM calculated_hour_marks \gset
\echo hours whose totals are dropped: :hours ( :size )
DROP TABLE calculated_hour_cells, calculated_hour_countries, calculated_hour_marks;
DELETE FROM calculation_schema WHERE version = 25;
INSERT INTO calculation_schema(version, checksum) VALUES (24, :'v24_checksum');
-- 6: the v24 record alone, and none of the tables left.
SELECT coalesce((SELECT array_agg(ROW(version, checksum)::text) FROM calculation_schema)
 = ARRAY[ROW(24, :'v24_checksum')::text], false)
 AND to_regclass('calculated_hour_cells') IS NULL
 AND to_regclass('calculated_hour_countries') IS NULL
 AND to_regclass('calculated_hour_marks') IS NULL AS at_v24 \gset
\if :at_v24
\else
DO $$BEGIN RAISE EXCEPTION 'the down step did not reach calculated v24: nothing was changed'; END$$;
\endif
\if :apply
COMMIT;
\echo applied: the calculated layer is v24; install the older release next, then start
\else
ROLLBACK;
\echo dry run: rolled back, nothing changed; run again with -v apply=1 to keep it
\endif
