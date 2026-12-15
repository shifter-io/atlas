-- REFUSED-FIX-2 (#1547): undo a refused-runs correction from its CSV (-v csv=<file> of
-- refused-runs-correction.sql), once the session that held its temp backups (-v backup=temp) has
-- ended; a schema-mode CSV works too. In one transaction it:
--   1. begins as the correction does (refused-runs-begin.sql): the calculation's locks, or a
--      refusal while a calculation holds one, and search_path = <the tables' schema>, pg_temp;
--   2. loads the CSV's (table, JSON row) lines into temp tables shaped like the tables
--      (json_populate_record; fix_runs and fix_hours, the correction's own lists, are skipped;
--      cause=echo_403's outages_cut and country_verdicts are loaded, empty without such rows),
--      prints their row counts, and refuses a table it does not know or a CSV with no batch_runs;
--   3. runs the correction's undo statements (refused-runs-undo.sql) in their order: the rows
--      back, the rollup marks of the changed hours deleted, and the IP state emptied again when
--      the correction emptied it (-v ip_refresh=1; found by itself when the CSV holds its rows);
--   4. checks every backed-up run is back in test_runs and batch_runs, and commits only with
--      -v apply=1.
--   Dry run (the default): everything is done, printed and rolled back.
--     psql "<connection>" -X -v csv=<file> [-v ip_refresh=1] -f scripts/db/refused-runs-restore.sql
--   Apply: the same with -v apply=1.
\set ON_ERROR_STOP on
\if :{?apply}
\else
\set apply 0
\endif
\if :{?csv}
\else
DO $$BEGIN RAISE EXCEPTION 'the restore needs -v csv=<the correction''s CSV>: nothing was changed';
END$$;
\endif
SELECT has_database_privilege(current_user, current_database(), 'TEMP') AS may_load \gset
\if :may_load
\else
DO $$BEGIN RAISE EXCEPTION 'this role has no TEMP privilege on the database: nothing was changed';
END$$;
\endif
\ir refused-runs-begin.sql
CREATE TEMP TABLE fix_csv (source_table text, data text) ON COMMIT DROP;
\setenv REFUSED_FIX_CSV :csv
\copy fix_csv FROM PROGRAM 'cat "$REFUSED_FIX_CSV"' WITH (FORMAT csv, HEADER true)
DO $$
DECLARE
 schema text := current_setting('refused_fix.schema');
 t text;
 n bigint;
 unknown text;
BEGIN
 FOR t IN SELECT unnest(ARRAY['test_runs', 'batch_runs', 'outages', 'test_events',
   'not_measured_hours', 'outages_cut', 'country_verdicts',
   'calculated_bucket_ips', 'calculated_ip_last_seen',
   'calculated_scope_ip_last_seen', 'calculated_ip_vectors', 'calculated_ip_vector_state'])
  UNION SELECT cl.relname FROM pg_constraint k JOIN pg_class cl ON cl.oid = k.conrelid
  WHERE k.contype = 'f' AND k.confrelid = 'test_runs'::regclass AND k.conparentid = 0
   AND k.conrelid <> 'batch_runs'::regclass ORDER BY 1
 LOOP
  EXECUTE format('CREATE TEMP TABLE %I (LIKE %I.%I) ON COMMIT DROP', t, schema,
   CASE t WHEN 'outages_cut' THEN 'outages' ELSE t END);
  EXECUTE format('INSERT INTO pg_temp.%I SELECT r.* FROM fix_csv f, '
   'jsonb_populate_record(NULL::pg_temp.%I, f.data::jsonb) r WHERE f.source_table = %L', t, t, t);
  GET DIAGNOSTICS n = ROW_COUNT;
  RAISE NOTICE '%: % rows from the CSV', t, n;
 END LOOP;
 CREATE TEMP TABLE rollup_hours (hour timestamptz) ON COMMIT DROP;
 INSERT INTO pg_temp.rollup_hours SELECT r.* FROM fix_csv f,
  jsonb_populate_record(NULL::pg_temp.rollup_hours, f.data::jsonb) r
 WHERE f.source_table = 'rollup_hours';
 SELECT string_agg(DISTINCT source_table, ', ') INTO unknown FROM fix_csv
 WHERE source_table NOT IN ('fix_runs', 'fix_hours')
  AND to_regclass(format('pg_temp.%I', source_table)) IS NULL;
 IF unknown IS NOT NULL THEN
  RAISE EXCEPTION 'the CSV holds rows of %, which the restore does not know: nothing was changed',
   unknown;
 END IF;
 IF NOT EXISTS (SELECT FROM pg_temp.batch_runs) THEN
  RAISE EXCEPTION 'the CSV holds no batch_runs row, so it is no refused-runs backup: nothing '
   'was changed';
 END IF;
END$$;
\if :{?ip_refresh}
\else
SELECT CASE WHEN EXISTS (SELECT FROM fix_csv WHERE source_table IN ('calculated_bucket_ips',
 'calculated_ip_last_seen', 'calculated_scope_ip_last_seen', 'calculated_ip_vectors',
 'calculated_ip_vector_state')) THEN 1 ELSE 0 END AS ip_refresh \gset
\endif
\set backup_ns pg_temp
\ir refused-runs-undo.sql
SELECT line FROM fix_undo ORDER BY n, line \gexec
SELECT (SELECT count(*) FROM pg_temp.test_runs) AS runs_in_csv,
 (SELECT count(*) FROM pg_temp.test_runs k JOIN test_runs r USING(run_key)) AS runs_back,
 (SELECT count(*) FROM pg_temp.batch_runs k JOIN batch_runs br USING(batch_id, product_id)
  WHERE br.run_key IS NOT DISTINCT FROM k.run_key AND br.status = k.status) AS batch_runs_back,
 (SELECT count(*) FROM pg_temp.batch_runs) AS batch_runs_in_csv \gset
\echo runs in the CSV: :runs_in_csv, back: :runs_back
\echo batch runs in the CSV: :batch_runs_in_csv, back: :batch_runs_back
SELECT :runs_in_csv = :runs_back AND :batch_runs_in_csv = :batch_runs_back AS restored \gset
\if :restored
\else
\echo 'the restored rows differ from the CSV: nothing was changed'
DO $$BEGIN RAISE EXCEPTION 'restored rows differ from the CSV'; END$$;
\endif
\if :apply
COMMIT;
\echo restored from :csv
\else
ROLLBACK;
\echo dry run: rolled back
\endif
