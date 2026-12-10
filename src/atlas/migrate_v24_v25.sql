-- Transactional v24 → v25 migration, applied by storage.migrate() (atlas db-migrate), alone from
-- v24 or after the earlier steps (IP-RETENTION-2, docs/plans/ip-retention.md option b). The per-IP
-- tables keep 30 days (IP-RETENTION-3's sweep), so:
--   - pool_ips and scope_ips go: they only fed the lifetime counters pool_stats.unique_ips and
--     scope_stats.metrics.unique_ips, which stay as they are, frozen since now (the setting below;
--     schema.sql's column comments name the date). A DROP returns their space at COMMIT.
--   - the ip_observations → ip_addresses foreign key goes, the parent's and any one a down step
--     left on a partition (scripts/db/down-v25-to-v24.sql), so this step is idempotent: every
--     observed IP keeps its product_ips row and so its address (the plan's invariant).
--   - autovacuum runs at 1% of product_ips, ip_enrichment and ip_addresses.
-- No row is read or rewritten. Locks, each held to the commit: ACCESS EXCLUSIVE on the two tables,
-- ip_observations and each of its partitions, and on the tables their dropped keys reference
-- (ip_addresses, pool_stats, scope_stats: their key triggers go), SHARE UPDATE EXCLUSIVE on the
-- three tables; db-migrate runs with the orchestrator stopped (server-setup.sh
-- --migrate-only: lock_timeout 3s, up to 3 tries, a timeout changes nothing).
DROP TABLE IF EXISTS pool_ips, scope_ips;
DO $$DECLARE fk record;
BEGIN
 FOR fk IN SELECT o.conrelid::regclass AS rel, o.conname FROM pg_constraint o
  JOIN pg_partition_tree('ip_observations') t ON t.relid = o.conrelid
  WHERE o.contype = 'f' AND o.confrelid = 'ip_addresses'::regclass AND o.conparentid = 0
  ORDER BY t.level, 1, 2
 LOOP
  EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', fk.rel, fk.conname);
 END LOOP;
END$$;
ALTER TABLE product_ips SET (autovacuum_vacuum_scale_factor = 0.01);
ALTER TABLE ip_enrichment SET (autovacuum_vacuum_scale_factor = 0.01);
ALTER TABLE ip_addresses SET (autovacuum_vacuum_scale_factor = 0.01);
INSERT INTO settings(key,value) VALUES ('lifetime_counters.frozen_at',
 to_jsonb(to_char(now() AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI"Z"'))) ON CONFLICT DO NOTHING;
