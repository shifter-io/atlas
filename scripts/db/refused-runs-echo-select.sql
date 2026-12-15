-- ECHO-REFUSED-FIX-1 (#1578): the selection of refused-runs-correction.sql under -v cause=echo_403
-- (\ir); not run on its own. A gateway that refuses our account the IP-check host answers a bare
-- 403 (ECHO-REFUSED-1, 11 Dec 2026): a plain-leg 403 (errors.http_status) or a CONNECT 403
-- (errors.proxy_connect), both counted in the run summary's status_codes "403". So a run's refused
-- count is status_codes "403" alone (never plus errors.proxy_auth: a network whose grammar marks
-- the answer counts it in both). It takes the product's runs on an echo target (generic_http,
-- generic_https) started in [from, until): pulse, census and load batch runs (never browser) and
-- daily runs (no batch, summary test_kind 'daily'). A run is removed when its 403s are MORE than
-- -v min_share (default 0.10) of its requests: an ordinary run carries up to 10 target 403s per
-- 100. It prints per kind the share histogram in 10% steps and mostly (>= 0.5), partly (> min_share,
-- with the successes they lose), low_403_left_out (> 0, <= min_share) and clean_left_out (0), then
-- backs up and deletes the removed daily runs' country_verdicts rows (each country keeps its
-- previous verdict) and prints what the fleet IP memos folded while they held.
CREATE TEMP TABLE fix_runs ON COMMIT DROP AS
SELECT br.batch_id, br.product_id, br.run_key, b.kind, br.requests, br.successes,
 coalesce((r.summary->'status_codes'->>'403')::bigint, 0) AS refused, r.started_at, r.finished_at
FROM batch_runs br JOIN test_batches b USING(batch_id) JOIN test_runs r ON r.run_key = br.run_key
WHERE br.product_id = :'product'::integer AND b.kind IN ('pulse', 'census', 'load')
 AND b.target_id IN ('generic_http', 'generic_https')
 AND br.started_at >= :'from'::timestamptz AND br.started_at < :'until'::timestamptz
UNION ALL
SELECT NULL::bigint, s.product_id, r.run_key, 'daily', coalesce((r.summary->>'completed')::bigint, 0),
 coalesce((r.summary->>'successes')::bigint, 0),
 coalesce((r.summary->'status_codes'->>'403')::bigint, 0), r.started_at, r.finished_at
FROM test_runs r JOIN scope_stats s USING(scope_id)
WHERE r.batch_id IS NULL AND s.product_id = :'product'::integer
 AND r.summary->>'test_kind' = 'daily' AND s.target IN ('generic_http', 'generic_https')
 AND r.started_at >= :'from'::timestamptz AND r.started_at < :'until'::timestamptz;
ALTER TABLE fix_runs ADD COLUMN removed boolean;
UPDATE fix_runs SET removed = requests > 0 AND refused > :'min_share'::numeric * requests;
SELECT kind, CASE WHEN requests = 0 THEN 'no requests' ELSE to_char(10 * least(floor(10.0 * refused
 / requests), 9), 'FM990') || '-' || to_char(10 * least(floor(10.0 * refused / requests), 9) + 10,
 'FM9990') || '%' END AS share_403, count(*) AS runs
FROM fix_runs GROUP BY 1, 2 ORDER BY 1, 2;
SELECT kind, count(*) FILTER (WHERE removed AND refused >= 0.5 * requests) AS mostly_refused,
 count(*) FILTER (WHERE removed AND refused < 0.5 * requests) AS partly_refused,
 coalesce(sum(successes) FILTER (WHERE removed AND refused < 0.5 * requests), 0)
 AS partly_successes_removed,
 count(*) FILTER (WHERE NOT removed AND refused > 0) AS low_403_left_out,
 count(*) FILTER (WHERE refused = 0) AS clean_left_out
FROM fix_runs GROUP BY kind ORDER BY kind;
DELETE FROM fix_runs WHERE NOT removed;
ALTER TABLE fix_runs DROP COLUMN removed;
CREATE TABLE :"backup_ns".country_verdicts AS
SELECT v.* FROM country_verdicts v WHERE v.run_key IN (SELECT run_key FROM fix_runs);
DELETE FROM country_verdicts WHERE run_key IN (SELECT run_key FROM fix_runs);
-- The fleet IP memos folded the buckets from the first removed verdict on with those verdicts
-- (calculated/fleet_verdicts.py): beside removed_observed_ips below, it decides ip_refresh.
-- memo_buckets_fed counts the fleet-wide calculated_bucket_ips rows of that time: an upper bound
-- of what the verdicts fed (the memo has no network column).
SELECT count(*) AS verdicts_removed, count(*) FILTER (WHERE unique_ips = 0) AS zero_ip_verdicts,
 count(DISTINCT country_code) AS verdict_countries,
 count(DISTINCT (country_code, (decided_at AT TIME ZONE 'UTC')::date)) AS verdict_country_days,
 (SELECT count(*) FROM calculated_bucket_ips m WHERE m.bucket_start >= (SELECT min(decided_at)
  FROM :"backup_ns".country_verdicts) AND m.bucket_start < :'until'::timestamptz)
 AS memo_buckets_fed
FROM :"backup_ns".country_verdicts;
