-- ECHO-REFUSED-FIX-1 (#1578): the outages and tape events of refused-runs-correction.sql under
-- -v cause=echo_403 (\ir); not run on its own. Most outages of such a span have no batch link:
-- the pulse evaluator's network outages are per-country rows with batch_id NULL, opened by a
-- pulse_down and ended by a pulse_recovered (country NULL) that name them in data.outage_ids. So:
--   - <backup>.outages: the product's outages that STARTED in [from, until), whatever their batch
--     link, and those the removed runs opened from from on; the correction deletes them;
--   - <backup>.outages_cut: the product's outages that started before from and ended after it;
--     each now ends at from, end_reason 'not_measured' (as PROXY-AUTH-PAUSE-2 ends them), so its
--     time inside the span is not counted. No tape event is written: after the apply the
--     operator runs scripts/tape_end_not_measured.py and checks its ends against the cut list;
--   - <backup>.test_events: the removed runs' events, the 'recovered' of each removed outage (as
--     cause=proxy_auth), every pulse_down, pulse_recovered, pulse_end_not_measured and
--     end_not_measured naming a removed outage, and the end event of each cut outage (named, or
--     per country at its old end); the correction deletes them and takes them off the tape.
-- It refuses while an outage of the product that started before until is open, when one the
-- removed runs opened started at or after until, and when a removed event names an outage that
-- is neither removed nor cut (or is a pulse_down that a cut outage keeps). It prints linked and
-- unlinked outages, the cut list (its new end is from; ran_past_until marks one that ended after
-- the span: a person checks it was not a real outage that outlasted the refusals) and the events
-- per kind.
CREATE TABLE :"backup_ns".outages AS
SELECT o.* FROM outages o WHERE o.product_id = :'product'::integer
 AND o.started_at >= :'from'::timestamptz AND (o.started_at < :'until'::timestamptz
  OR o.batch_id IN (SELECT batch_id FROM fix_runs));
CREATE TABLE :"backup_ns".outages_cut AS
SELECT o.* FROM outages o WHERE o.product_id = :'product'::integer
 AND o.started_at < :'from'::timestamptz AND (o.ended_at IS NULL OR o.ended_at > :'from'::timestamptz);
SELECT count(*) FILTER (WHERE o.batch_id IN (SELECT batch_id FROM fix_runs)) AS linked_outages,
 count(*) FILTER (WHERE o.batch_id IS NULL OR o.batch_id NOT IN (SELECT batch_id FROM fix_runs
  WHERE batch_id IS NOT NULL)) AS unlinked_outages,
 (SELECT count(*) FROM :"backup_ns".outages_cut) AS outages_cut_at_from
FROM :"backup_ns".outages o;
SELECT set_config('refused_fix.open', (SELECT count(*) FROM outages
 WHERE product_id = :'product'::integer AND started_at < :'until'::timestamptz
  AND ended_at IS NULL)::text, true) IS NULL AS unset \gset
SELECT set_config('refused_fix.outside', coalesce((SELECT min(started_at)
 FROM :"backup_ns".outages WHERE started_at >= :'until'::timestamptz)::text, ''), true) IS NULL
 AS unset \gset
DO $$BEGIN
 IF current_setting('refused_fix.open') <> '0' THEN
  RAISE EXCEPTION 'an outage of this network that started before until is still open: a person '
   'judges it first; nothing was changed';
 END IF;
 IF current_setting('refused_fix.outside') <> '' THEN
  RAISE EXCEPTION 'an outage these runs opened started at %, outside [from, until): a person '
   'judges it; nothing was changed', current_setting('refused_fix.outside');
 END IF;
END$$;
CREATE TEMP TABLE fix_event_outages ON COMMIT DROP AS
SELECT e.event_id, e.at, e.kind, i.id::bigint AS outage_id FROM test_events e,
 jsonb_array_elements_text(CASE WHEN jsonb_typeof(e.data->'outage_ids') = 'array'
  THEN e.data->'outage_ids' END) i(id)
WHERE e.product_id = :'product'::integer AND e.kind IN ('pulse_down', 'pulse_recovered',
 'pulse_end_not_measured', 'end_not_measured') AND e.at >= (SELECT coalesce(min(started_at),
 :'from'::timestamptz) FROM (SELECT started_at FROM :"backup_ns".outages UNION ALL
 SELECT started_at FROM :"backup_ns".outages_cut) s);
CREATE TABLE :"backup_ns".test_events AS
SELECT e.* FROM test_events e WHERE e.product_id = :'product'::integer
 AND (e.batch_id IN (SELECT batch_id FROM fix_runs) OR e.kind = 'recovered' AND EXISTS (
  SELECT FROM :"backup_ns".outages o WHERE o.country_code = e.country_code AND o.ended_at = e.at
   AND o.end_reason IS NULL) OR e.kind IN ('recovered', 'end_not_measured') AND EXISTS (
  SELECT FROM :"backup_ns".outages_cut o WHERE o.country_code = e.country_code
   AND o.ended_at = e.at) OR EXISTS (SELECT FROM fix_event_outages p
  WHERE p.event_id = e.event_id AND p.at = e.at AND (p.outage_id IN (SELECT outage_id
   FROM :"backup_ns".outages) OR p.kind <> 'pulse_down' AND p.outage_id IN (SELECT outage_id
   FROM :"backup_ns".outages_cut))));
SELECT set_config('refused_fix.mixed', (SELECT count(DISTINCT p.event_id) FROM fix_event_outages p
 JOIN :"backup_ns".test_events k USING(event_id, at) WHERE p.outage_id NOT IN (
  SELECT outage_id FROM :"backup_ns".outages UNION ALL
  SELECT outage_id FROM :"backup_ns".outages_cut) OR p.kind = 'pulse_down'
  AND p.outage_id IN (SELECT outage_id FROM :"backup_ns".outages_cut))::text, true) IS NULL
 AS unset \gset
DO $$BEGIN
 IF current_setting('refused_fix.mixed') <> '0' THEN
  RAISE EXCEPTION '% event(s) to remove also name an outage that is neither removed nor cut '
   '(or a pulse_down a cut outage keeps): a person judges them; nothing was changed',
   current_setting('refused_fix.mixed');
 END IF;
END$$;
DROP TABLE fix_event_outages;
SELECT kind, count(*) AS events_removed FROM :"backup_ns".test_events GROUP BY 1 ORDER BY 1;
SELECT outage_id, country_code, region_id, source, batch_id, started_at, ended_at AS old_end,
 :'from'::timestamptz AS new_end, ended_at >= :'until'::timestamptz AS ran_past_until
FROM :"backup_ns".outages_cut ORDER BY started_at, outage_id;
UPDATE outages o SET ended_at = :'from'::timestamptz, end_reason = 'not_measured'
FROM :"backup_ns".outages_cut k WHERE o.outage_id = k.outage_id;
