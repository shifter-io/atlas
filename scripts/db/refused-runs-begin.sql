-- REFUSED-FIX-2 (#1547): the transaction start that refused-runs-correction.sql and
-- refused-runs-restore.sql share (\ir); not run on its own. It begins, sets the time zone to UTC,
-- takes the calculation's locks (advisory 817452908, calculated/run_lock.py KEY, and 817452902,
-- rollups.LOCK) until the transaction ends, or refuses while a calculation holds one, and sets
--   SET LOCAL search_path = <the tables' schema>, pg_temp;
-- The temp schema is otherwise searched FIRST: temp backups named like the tables (batch_runs,
-- test_runs, ...) would take every unqualified name, so the script would change the backups and
-- not the tables. The tables' schema (:tables_schema) is the first schema of the search path,
-- temp schemas left out, that holds batch_runs ('batch_runs'::regclass would find an earlier
-- run's temp copy in the same session).
BEGIN;
SET LOCAL TIME ZONE 'UTC';
DO $$BEGIN
 IF NOT (pg_try_advisory_xact_lock(817452908) AND pg_try_advisory_xact_lock(817452902)) THEN
  RAISE EXCEPTION 'a calculation holds its lock (advisory lock 817452908, run_lock.KEY, or '
   '817452902, rollups.LOCK): nothing was changed; run this again once it has finished';
 END IF;
END$$;
SELECT coalesce((SELECT s FROM unnest(current_schemas(false)) WITH ORDINALITY u(s, i)
 WHERE left(s, 8) <> 'pg_temp_' AND to_regclass(format('%I.batch_runs', s)) IS NOT NULL
 ORDER BY i LIMIT 1), '') AS tables_schema \gset
SELECT set_config('refused_fix.schema', :'tables_schema', true) IS NULL AS unset \gset
DO $$BEGIN
 IF current_setting('refused_fix.schema') = '' THEN
  RAISE EXCEPTION 'no batch_runs table on the search path: nothing was changed';
 END IF;
END$$;
SET LOCAL search_path = :"tables_schema", pg_temp;
