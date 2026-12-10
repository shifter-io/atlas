-- IP-RETENTION-2 (#1564): the down step from schema v25 back to v24, so a code rollback over the
-- v25 release to a v24 release stays possible. v25 dropped pool_ips and scope_ips (the lifetime
-- counters' membership sets), dropped the ip_observations → ip_addresses foreign key, set
-- autovacuum at 1% on product_ips, ip_enrichment and ip_addresses, and froze the lifetime
-- counters (the setting lifetime_counters.frozen_at, the views' column comments). In one
-- transaction it:
--   1. sets lock_timeout (5 s) and the search path to the tables' schema, then pg_temp (a temp
--      table named like a table, e.g. a refused-runs-correction.sql temp backup, never takes a
--      name here);
--   2. refuses unless schema_versions holds exactly one record, version 25, and pool_ips,
--      scope_ips and every ip_observations → ip_addresses key are absent; it prints the record;
--   3. refuses while a calculation (advisory 817452908, run_lock.KEY, or 817452902, rollups.LOCK)
--      or anyone else (817452901, the ingest lock, or 817452907, batches.PLAN_LOCK, which the up
--      step takes too) holds its lock, and when it cannot lock the tables it changes within
--      lock_timeout;
--   4. recreates pool_ips and scope_ips EMPTY, as v24 defines them (keys and foreign keys), and
--      gives them to the roles that use ip_observations, so the v24 upload login (any name) can
--      write them again: SELECT and INSERT to each role holding INSERT on it (the ingest role,
--      scripts/db/ingest-role.sql of v24), SELECT to each holding SELECT (readers); it prints them;
--   5. adds the ip_observations → ip_addresses key back NOT VALID, so nothing is scanned:
--      PostgreSQL 17 refuses NOT VALID on a partitioned table, so there it goes on each leaf
--      partition (a plain table); on 18 or newer on the parent (server_version_num);
--   6. deletes the frozen setting, the two column comments and the three autovacuum factors, and
--      replaces the v25 record with (24, the rollback target's checksum), the one record that
--      target's storage.initialize() accepts; the calculated layer is the same in v24 and v25;
--   7. checks before the COMMIT that the version is 24, both tables exist and the key is back.
-- Every refusal changes nothing.
--
-- After it: the v24 code adds pool and scope memberships again into the empty tables, so every IP
-- counts as new to its pool and scope once more: the frozen pool_stats.unique_ips and
-- scope_stats.metrics.unique_ips jump (they double count). That is expected, not data damage.
-- On PostgreSQL 17, partitions created after the rollback (the v24 code makes one per day) carry
-- no ip_observations → ip_addresses key until the next up step, which drops every such key
-- anyway. That affects integrity only: no reader depends on the key.
--
-- When it may run: only with the orchestrator stopped and no calculation running, and only right
-- before starting a v24 release. The order:
--   1. stop the orchestrator;
--   2. check that no calculate scope is running;
--   3. this down step: the dry run, then the apply;
--   4. install the v24 release:
--        bash scripts/server-setup.sh <production|staging> --ref <v24 commit>;
--   5. start.
-- The v24 checksum is the rollback target's: storage records sha256 of its schema.sql as Python
-- reads it. The default is main's v24 (unchanged from 99d2776a to the commit before v25); check
-- it, or compute another v24 target's, from a clone:
--   git show <v24 commit>:src/atlas/schema.sql | python3 -I -c \
--     'import hashlib,sys; print(hashlib.sha256(sys.stdin.read().encode()).hexdigest())'
--   Dry run (the default): everything is done, printed and rolled back.
--     psql "<connection>" -X [-v v24_checksum=<hex>] -f scripts/db/down-v25-to-v24.sql
--   Apply: the same with -v apply=1.
-- Run with \i from an interactive psql, an error leaves that session's transaction aborted:
-- ROLLBACK; then.
\set ON_ERROR_STOP on
\if :{?apply}
\else
\set apply 0
\endif
\if :{?v24_checksum}
\else
\set v24_checksum 12af93b9b9d91d4016065748dcb90049e82580f55994081d03dc4bd3523a44d9
\endif
BEGIN;
SET LOCAL lock_timeout = '5s';
SELECT :'v24_checksum' ~ '^[0-9a-f]{64}$' AS valid_checksum,
 coalesce((SELECT s FROM unnest(current_schemas(false)) WITH ORDINALITY u(s, i)
 WHERE left(s, 8) <> 'pg_temp_' AND to_regclass(format('%I.schema_versions', s)) IS NOT NULL
 ORDER BY i LIMIT 1), '') AS tables_schema,
 current_setting('server_version_num')::int >= 180000 AS parent_key \gset
\if :valid_checksum
\else
DO $$BEGIN RAISE EXCEPTION 'refused: v24_checksum must be 64 lowercase hex digits: nothing was '
 'changed'; END$$;
\endif
SELECT :'tables_schema' <> '' AS found_schema \gset
\if :found_schema
\else
DO $$BEGIN RAISE EXCEPTION 'refused: no schema_versions table on the search path: nothing was '
 'changed'; END$$;
\endif
SET LOCAL search_path = :"tables_schema", pg_temp;
-- 2: one record, version 25, and neither table nor key.
SELECT coalesce(string_agg(version || ' ' || checksum, ', ' ORDER BY version), 'none') AS found,
 count(*) = 1 AND min(version) = 25 AND to_regclass('pool_ips') IS NULL
 AND to_regclass('scope_ips') IS NULL AND NOT EXISTS (SELECT FROM pg_constraint o
  JOIN pg_partition_tree('ip_observations') t ON t.relid = o.conrelid
  WHERE o.contype = 'f' AND o.confrelid = 'ip_addresses'::regclass) AS at_v25
FROM schema_versions \gset
\echo schema_versions holds: :found
\if :at_v25
\else
DO $$BEGIN RAISE EXCEPTION 'refused: not a v25 database (schema_versions must hold one record, '
 'version 25, and pool_ips, scope_ips and the ip_observations key must be absent): nothing was '
 'changed'; END$$;
\endif
-- 3: no calculation, no import, and the tables locked within lock_timeout.
DO $$BEGIN
 IF NOT (pg_try_advisory_xact_lock(817452908) AND pg_try_advisory_xact_lock(817452902)) THEN
  RAISE EXCEPTION 'refused: a calculation holds its lock (advisory lock 817452908, run_lock.KEY, '
   'or 817452902, rollups.LOCK): nothing was changed; run this again once it has finished';
 END IF;
 IF NOT pg_try_advisory_xact_lock(817452901) THEN
  RAISE EXCEPTION 'refused: the ingest lock (advisory 817452901) is held: is the orchestrator '
   'still running? nothing was changed';
 END IF;
 IF NOT pg_try_advisory_xact_lock(817452907) THEN
  RAISE EXCEPTION 'refused: the planner lock (advisory 817452907, batches.PLAN_LOCK) is held: is '
   'the orchestrator still running? nothing was changed';
 END IF;
END$$;
DO $$BEGIN
 LOCK TABLE ip_observations, ip_addresses, pool_stats, scope_stats IN SHARE ROW EXCLUSIVE MODE;
 LOCK TABLE product_ips, ip_enrichment IN SHARE UPDATE EXCLUSIVE MODE;
EXCEPTION WHEN lock_not_available THEN
 RAISE EXCEPTION 'refused: ip_observations, ip_addresses, pool_stats, scope_stats, product_ips or '
  'ip_enrichment is in use (not locked within lock_timeout %; is the orchestrator or a '
  'calculation still running?): nothing was changed', current_setting('lock_timeout');
END$$;
-- 4: v24's two tables, empty.
CREATE TABLE pool_ips (
 pool_id bigint REFERENCES pool_stats(pool_id), ip_id bigint REFERENCES ip_addresses(ip_id),
 PRIMARY KEY(pool_id,ip_id)
);
CREATE TABLE scope_ips (
 scope_id bigint REFERENCES scope_stats(scope_id), ip_id bigint REFERENCES ip_addresses(ip_id),
 PRIMARY KEY(scope_id,ip_id)
);
DO $$DECLARE r record;
BEGIN
 FOR r IN SELECT pg_get_userbyid(a.grantee) AS role,
   bool_or(a.privilege_type = 'INSERT') AS adds
  FROM pg_class c, aclexplode(c.relacl) a
  WHERE c.oid = 'ip_observations'::regclass AND a.grantee <> 0 AND a.grantee <> c.relowner
   AND a.privilege_type IN ('SELECT', 'INSERT')
  GROUP BY 1 ORDER BY 1
 LOOP
  EXECUTE format('GRANT %s ON pool_ips, scope_ips TO %I',
   CASE WHEN r.adds THEN 'SELECT, INSERT' ELSE 'SELECT' END, r.role);
  RAISE NOTICE 'pool_ips and scope_ips: % to %',
   CASE WHEN r.adds THEN 'SELECT, INSERT' ELSE 'SELECT' END, r.role;
 END LOOP;
END$$;
-- 5: the key, NOT VALID: the parent on 18 or newer, else each leaf partition.
\if :parent_key
ALTER TABLE ip_observations ADD CONSTRAINT ip_observations_ip_id_fkey
 FOREIGN KEY (ip_id) REFERENCES ip_addresses(ip_id) NOT VALID;
\else
DO $$DECLARE leaf regclass;
BEGIN
 FOR leaf IN SELECT relid FROM pg_partition_tree('ip_observations') WHERE isleaf ORDER BY 1 LOOP
  EXECUTE format('ALTER TABLE %s ADD CONSTRAINT ip_observations_ip_id_fkey FOREIGN KEY (ip_id) '
   'REFERENCES ip_addresses(ip_id) NOT VALID', leaf);
 END LOOP;
END$$;
\endif
SELECT count(*) AS keyed FROM pg_constraint
WHERE contype = 'f' AND confrelid = 'ip_addresses'::regclass AND NOT convalidated
 AND conrelid IN (SELECT relid FROM pg_partition_tree('ip_observations')) \gset
\echo ip_observations tables given the key NOT VALID: :keyed
-- 6: the frozen counters' setting and comments, the autovacuum factors, the version.
DELETE FROM settings WHERE key = 'lifetime_counters.frozen_at';
COMMENT ON COLUMN pool_details.unique_ips IS NULL;
COMMENT ON COLUMN scope_details.metrics IS NULL;
ALTER TABLE product_ips RESET (autovacuum_vacuum_scale_factor);
ALTER TABLE ip_enrichment RESET (autovacuum_vacuum_scale_factor);
ALTER TABLE ip_addresses RESET (autovacuum_vacuum_scale_factor);
DELETE FROM schema_versions WHERE version = 25;
INSERT INTO schema_versions(version, checksum) VALUES (24, :'v24_checksum');
-- 7: the v24 record alone, both tables, the key on the parent (18+) or on every leaf (17), and
-- nothing of the frozen counters left.
SELECT coalesce((SELECT array_agg(ROW(version, checksum)::text) FROM schema_versions)
 = ARRAY[ROW(24, :'v24_checksum')::text], false)
 AND to_regclass('pool_ips') IS NOT NULL AND to_regclass('scope_ips') IS NOT NULL
 AND NOT EXISTS (SELECT FROM settings WHERE key = 'lifetime_counters.frozen_at')
 AND NOT EXISTS (SELECT FROM pg_partition_tree('ip_observations') t
  WHERE CASE WHEN :'parent_key'::boolean THEN t.parentrelid IS NULL ELSE t.isleaf END
   AND NOT EXISTS (SELECT FROM pg_constraint o WHERE o.conrelid = t.relid AND o.contype = 'f'
    AND o.confrelid = 'ip_addresses'::regclass)) AS at_v24 \gset
\if :at_v24
\else
DO $$BEGIN RAISE EXCEPTION 'the down step did not reach v24: nothing was changed'; END$$;
\endif
\if :apply
COMMIT;
\echo applied: the schema is v24 ( :v24_checksum ); install the v24 release next, then start
\else
ROLLBACK;
\echo dry run: rolled back, nothing changed; run again with -v apply=1 to keep it
\endif
