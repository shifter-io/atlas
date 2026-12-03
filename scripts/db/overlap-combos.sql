-- OVERLAP-EST-2: the residential networks that showed each exit IP in one time range, counted by
-- combination; `atlas overlap reference` and `atlas overlap backtest` read its output
-- (src/atlas/overlap/reference.py), and the orchestrator's overlap_reference job runs its one query
-- (src/atlas/overlap/auto.py: keep exactly one query besides the SET lines). Read-only; one statement; no IP address leaves the database
-- (the output is one row per combination of networks, a few thousand rows).
--
-- Variables (psql -v):
--   label       a name for the range, copied into every row (e.g. day-2026-11-15)
--   since/until the half-open range of 5-minute buckets, ISO timestamps with +00
--   age_nets    networks whose "older" addresses are flagged, as a text array literal, e.g.
--               '{net-c,net-d}'; '{}' for none
--   old_before  an address of an age network is "older" when that network first showed it
--               (product_ips.first_seen) before this time
--
-- Output columns: label, since, until, nets (the networks that showed the IP in the range, a
-- sorted text array), old_nets (those of nets in age_nets that showed it before old_before),
-- ips (how many IPs have exactly this combination).
--
-- Example (one early day; no age flags needed there):
--   psql -X -q --csv -v label=day-2026-11-15 -v since='2026-11-15 00:00+00' \
--     -v until='2026-11-16 00:00+00' -v age_nets='{}' -v old_before='2026-11-19 00:00+00' \
--     -f scripts/db/overlap-combos.sql -o combos-day-2026-11-15.csv
-- The files `reference` reads: combos-day-<day>.csv (one per full early day), combos-early.csv
-- (the whole early period) and combos-recent.csv (a recent range, with the age networks).
SET default_transaction_read_only = on;
SET statement_timeout = '60min';

WITH net AS (
  -- Every residential run that can hold a bucket in the range; browser runs never enter a
  -- network-level figure (calculated/browser.py), so they are left out here too.
  SELECT r.run_key, p.provider
  FROM test_runs r
  JOIN scope_stats s ON s.scope_id = r.scope_id
  JOIN products p ON p.product_id = s.product_id
  LEFT JOIN test_batches b ON b.batch_id = r.batch_id
  WHERE p.name = 'residential'
    AND b.kind IS DISTINCT FROM 'browser'
    AND r.started_at < :'until'::timestamptz
    AND r.finished_at >= :'since'::timestamptz
), seen AS (
  -- Each (network, IP) of the range once.
  SELECT n.provider, o.ip_id
  FROM ip_observations o
  JOIN net n ON n.run_key = o.run_key
  WHERE o.bucket_start >= :'since'::timestamptz
    AND o.bucket_start < :'until'::timestamptz
  GROUP BY 1, 2
), aged AS (
  -- Only an age network's rows look up product_ips (its primary key: product_id, ip_id).
  SELECT seen.provider, seen.ip_id,
    CASE WHEN seen.provider = ANY (:'age_nets'::text[]) THEN EXISTS (
      SELECT 1 FROM products p
      JOIN product_ips m ON m.product_id = p.product_id
      WHERE p.provider = seen.provider AND p.name = 'residential'
        AND m.ip_id = seen.ip_id AND m.first_seen < :'old_before'::timestamptz
    ) ELSE false END AS old
  FROM seen
), ip AS (
  SELECT array_agg(provider ORDER BY provider) AS nets,
    coalesce(array_agg(provider ORDER BY provider) FILTER (WHERE old), '{}') AS old_nets
  FROM aged
  GROUP BY ip_id
)
SELECT :'label' AS label, :'since' AS since, :'until' AS until,
  nets::text AS nets, old_nets::text AS old_nets, count(*) AS ips
FROM ip
GROUP BY nets, old_nets
ORDER BY ips DESC;
