-- REFUSED-FIX-2 (#1547): the undo of a refused-runs correction, which refused-runs-correction.sql
-- prints between BEGIN; and COMMIT; and refused-runs-restore.sql runs (\ir); not run on its own.
-- It puts the statements, in their order, into the temp table fix_undo(n, line): the search path
-- rule first (refused-runs-begin.sql), then the rows back from the backups in :backup_ns (the
-- backup schema, or pg_temp), the memos of the changed hours counted again, and with
-- :ip_refresh = 1 the IP state emptied again rather than restored (right whatever ran since).
-- The ends of the outages cut at from and the removed country_verdicts (cause=echo_403,
-- ECHO-REFUSED-FIX-1) come back only when their backups exist, so another cause's undo is as before.
CREATE TEMP TABLE fix_undo ON COMMIT DROP AS
SELECT n, line FROM (
 SELECT 0 AS n, format('SET LOCAL search_path = %I, pg_temp;', :'tables_schema') AS line UNION ALL
 SELECT 1, format('INSERT INTO test_runs OVERRIDING SYSTEM VALUE SELECT * FROM %I.test_runs;',
  :'backup_ns') UNION ALL
 SELECT 2, format('INSERT INTO %I SELECT * FROM %I.%I;', c.relname, :'backup_ns', c.relname)
 FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid WHERE k.contype = 'f'
  AND k.confrelid = 'test_runs'::regclass AND k.conparentid = 0
  AND k.conrelid <> 'batch_runs'::regclass UNION ALL
 SELECT 3, format('UPDATE batch_runs br SET status=k.status,error=k.error,'
  'stop_reason=k.stop_reason,run_key=k.run_key FROM %I.batch_runs k WHERE '
  'br.batch_id=k.batch_id AND br.product_id=k.product_id;', :'backup_ns') UNION ALL
 SELECT 4, format('INSERT INTO outages OVERRIDING SYSTEM VALUE SELECT * FROM %I.outages;',
  :'backup_ns') UNION ALL
 SELECT 4, format('UPDATE outages o SET ended_at=k.ended_at,end_reason=k.end_reason FROM '
  '%I.outages_cut k WHERE o.outage_id=k.outage_id;', :'backup_ns')
 WHERE to_regclass(format('%I.outages_cut', :'backup_ns')) IS NOT NULL UNION ALL
 SELECT 5, format('INSERT INTO country_verdicts SELECT * FROM %I.country_verdicts;', :'backup_ns')
 WHERE to_regclass(format('%I.country_verdicts', :'backup_ns')) IS NOT NULL UNION ALL
 SELECT 5, format('INSERT INTO test_events OVERRIDING SYSTEM VALUE SELECT * FROM %I.test_events;',
  :'backup_ns') UNION ALL
 SELECT 6, format('DELETE FROM not_measured_hours n USING %I.not_measured_hours k WHERE '
  'n.product_id=k.product_id AND n.hour=k.hour;', :'backup_ns') UNION ALL
 SELECT 7, format('DELETE FROM %I WHERE hour IN (SELECT hour FROM %I.rollup_hours);', m,
  :'backup_ns')
 FROM unnest(ARRAY['calculated_geo_rollups', 'calculated_pulse_rollups']) m UNION ALL
 SELECT 8, format('DELETE FROM %I;', m) FROM unnest(ARRAY['calculated_bucket_ips',
  'calculated_ip_last_seen', 'calculated_scope_ip_last_seen', 'calculated_ip_vectors',
  'calculated_ip_vector_state']) m WHERE :'ip_refresh' = '1') u;
