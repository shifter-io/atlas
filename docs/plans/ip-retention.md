# IP retention (IP-RETENTION-1): 30 days for the per-IP tables

Status: **plan only**, accepted by the architect with recommendation (b) on 9 Dec. The owner
chooses the lifetime-figure option (section 3, question in section 8). Then the architect files
the code cards (section 7). This page changes no code, schema or database.

## Summary

- `product_ips`, `ip_enrichment`, `scope_ips`, `pool_ips` and `ip_addresses` keep every IP ever
  seen. Operator baseline on 9 Dec, about 25 days after the first production data (14 Nov 17:29Z):
  **54.1 GB**, 17% of the 326 GB database. They grow by about **2.2 GB a day** (65 GB a month),
  and nothing deletes from them.
- **The site reads one thing from these tables:** `product_ips.first_seen`. It sets a window's
  *new IPs*, and so `pool.churnRate`. Every other published figure reads only raw rows (30 days)
  or the calculator's own per-IP state, which already keeps 31 days. The lifetime counters
  (`pool_stats.unique_ips`, `scope_stats.metrics.unique_ips`, `provider_overlap.shared_ips`) are
  read only by `atlas db-status` and the operator views.
- **The site change is the same under every option:** an IP that comes back after more than
  31 days counts as new again, in churn only. A 30-day memory cannot avoid this.
- **Recommended: option (b), freeze the lifetime counters.** They stop growing. `pool_ips` and
  `scope_ips` are dropped, which frees 16.8 GB on disk at once. The other three tables are
  swept daily and level off at about 46 GB (estimate below) instead of growing about 1.5 GB a
  day.
- **Three findings the code card must handle:**
  1. Today a delete from `ip_addresses` cannot run at all. Each deleted row's foreign-key check
     must look the IP up in `ip_observations`, `pool_ips` and `scope_ips`, and none of them has
     an index that starts with `ip_id`. So the foreign key from `ip_observations` goes in a
     schema change.
  2. An import can see an existing address, and the sweep can then delete it before the import
     joins it. The import would silently lose that IP. The sweeps of `ip_addresses` and
     `ip_enrichment` take the ingest lock exclusively, one short batch at a time.
  3. An IP that comes back after its address was deleted gets a new `ip_id`. Restoring an
     archived day into the **production** database is then refused for that IP. Restoring into
     an empty database still works.
- **No calculator id changes.** No hashed module needs a code change (section 5).
- **15 Dec day-31 check:** these five tables will still hold everything. That is expected, and
  this card tracks it. The proof queries in section 6 apply from the first full sweep after the
  code ships.

## 1. What reads each table

| Table | Written by | Read by | What the reader needs |
|---|---|---|---|
| `product_ips` (19.0 GB, 113 M) | every import, census and pulse (`storage._network`: upsert of `first_seen`, `last_seen`, `observation_count`, `run_count`) | **calculator**: `first_seen` gives the new IPs of each window (`hourly_windows` FIRST_SEEN, `sqlwindow` per_ip, `releases.OBSERVATIONS` → `poolfig`), so `new_ips` and `churn_rate` (site `pool.churnRate`, the 7d/30d `windowStats.churnRate`, `calculated_windows.new_ips`, list `first_seen` histograms); the late-run rule (`hourly.LATE`: `first_seen`, `run_count`); `releases.OBSERVATIONS` inner-joins it for every observation. **Ingest**: `new_provider_ips`, first-ever presence at a provider, feeds `provider_overlap`. **Batch report** (`report_data`): a batch's new IPs (`first_seen` ≥ run start). **Operator**: `db-status` row count, the `product_ip_details` view, `scripts/db/overlap-combos.sql`, the `daily pulse-backfill` report | a row for every IP observed in a window (≤ 30 days); `first_seen` = the network's first sighting |
| `pool_ips` (8.3 GB, 100 M) | `storage_ingest.add_pool_ips`: insert-if-new, `pool_stats.unique_ips` += the new rows | only that insert | nothing beyond the lifetime counter |
| `scope_ips` (8.5 GB, 101 M) | `storage_ingest.add_scope_ips`: the same for `scope_stats.metrics.unique_ips` | only that insert | the same |
| `ip_enrichment` (14.4 GB, 128 M) | every enriched import, one row per (IP, DB-IP release), daily releases (DBIP-DAILY-1) | **calculator**: `releases.OBSERVATIONS` and `sqlwindow`, through `ip_enrichment_fields`, for each run's newest release in `run_enrichments`; **archive export**: the day's IPs × the day's releases; **ingest**: the conflict check on a replay; the batch report's places | rows of IPs in retained observations, for the releases their runs used |
| `ip_addresses` (3.9 GB, 38 M) | every import (`INSERT … ON CONFLICT DO NOTHING`, then a join) | every join that needs the address text; archive export; restore | an id for every IP still referenced |

The lifetime counters, all **operator-only**:

- `pool_stats.unique_ips` is read by `db-status` (`cached_pools`) and the `pool_details` view.
- `scope_stats.metrics.unique_ips` is read by `db-status` (`cached_scopes`) and
  `scope_details.metrics`. The calculator reads `scope_details.scope` but never `metrics`.
- `provider_overlap.shared_ips` is read only by `db-status`. The site's overlap comes from the
  calculated windows.
- `product_ips.observation_count` is read only by the view. `run_count` is read by the late-run
  rule, which compares it with the window's runs.

None of them reaches the API, the site, a score, a value or a price.

**Does a 30-day figure depend on rows older than 30 days?** One does: **new IPs and churn** of
every window (24h, 7d, 30d). An IP counts as new when its network's first sighting *ever*
(`first_seen`) falls inside the window. So an IP first seen 40 days ago and seen again today is
not new, and that reads a row more than 30 days old.

Nothing else does:

- The raw rows are kept 30 days (`partitions.RAW_DAYS`, the archive).
- The calculator's per-IP state already drops sightings after 31 days (`ipstate.KEEP`:
  `calculated_scope_ip_last_seen`, `calculated_ip_last_seen`).
- Unique IPs, the rolling 30 days and the month to date come from that state.
- Churn feeds no score: it is display only.

## 2. Retention rule per table, with cost

The growth rates below are the 9 Dec sizes divided by 25 days. That is an upper bound: the
dictionary-like tables grow more slowly once a network's pool has been seen. The operator's daily
size series would refine it.

| Table | Now | Growth / day | Rule | Level-off (estimate) |
|---|---|---|---|---|
| `product_ips` | 19.0 GB | 0.76 GB, 4.5 M rows | delete `last_seen` < **cutoff** | ≈ 23.6 GB |
| `ip_enrichment` | 14.4 GB | 0.58 GB, 5.1 M rows | E1: delete every release older than the oldest one a stored run uses; E2: delete rows whose IP has no `product_ips` row | ≈ 17.9 GB |
| `ip_addresses` | 3.9 GB | 0.16 GB, 1.5 M rows | delete addresses with no `product_ips` and no `ip_enrichment` row, after the two above | ≤ 4.8 GB |
| `pool_ips`, `scope_ips` | 16.8 GB | 0.67 GB, 8 M rows | option (b): drop both. Option (a): a `last_seen` column, swept like `product_ips` | (b): 0. (a): ≈ 20.8 GB |

**Cutoff** = the earliest of now − 31 days, the start of the oldest UTC day still holding raw
rows (`archive.job.oldest_day`), and the oldest `ip_observations.bucket_start` (one index read
per partition). Each import adds or updates the `product_ips` row of every IP it observes, with
`last_seen` = the greatest sighting, which is at or after the observation's bucket. So while the
archive keeps a day, every IP of that day keeps its `product_ips` row, and through it its
address and enrichment. A stalled or disabled archive therefore holds the sweep back instead of
losing rows the archive still has to export.

**Invariant: every `ip_id` in `ip_observations` has a `product_ips` row, so it is never
swept.** This is what makes it safe to drop the `ip_observations` → `ip_addresses` foreign key
(section 4).

- An observation at bucket B has a `product_ips` row with `last_seen` ≥ B ≥ the cutoff, and only
  rows with `last_seen` < cutoff are deleted.
- An address is deleted only without a `product_ips` row.

The sweep checks it in three places:

1. Before each step it computes the cutoff again. If the oldest `ip_observations.bucket_start` is
   before the cutoff, it stops and raises `job_failed:ip_retention`.
2. Every `product_ips` batch re-checks `last_seen` < cutoff, under the network's lock.
3. Every address chunk re-checks "no `product_ips` row", under the ingest lock.

The proof queries (section 6) also check the invariant over the whole table.

The widest window is 30 days, so no window ever reads a deleted row. This also keeps the
calculator's memos valid (section 5).

`ip_enrichment` rules:

- **E1** removes whole releases. A release is clustered on disk because it is written on its own
  day, and it is found through the index `ip_enrichment_location (release_id, …)`. This is the
  main lever, about one release a day.
- **E2** is the backstop for a month without a new DB-IP release, when one release would span
  more than 31 days.
- Both rules are archive-safe. The archive deletes `run_enrichments` with their runs, after their
  day file is verified, and E2 follows the cutoff above.
- Pulse IPs have enrichment but no observations. They follow `product_ips` (counters,
  PULSE-COUNTERS-1).

The ways to retire `pool_ips` and `scope_ips`, which the issue lists:

1. **Drop them**, recommended with (b). The counters stop and nothing needs them.
2. **Add `last_seen`**, for (a):
   - `ADD COLUMN last_seen timestamptz NOT NULL DEFAULT now()` changes only the table's
     definition in PostgreSQL 17, so existing rows age out 31 days after the migration.
   - The cost is in ingest: the insert-if-new of every pair becomes an update on every sighting
     (more WAL, dead rows and vacuum on two 100 M-row tables), inside the network lock.
   - Each table needs its own daily full scan, about 17 GB together.
   - Each also needs an index that starts with `ip_id`, about 2–3 GB each, or no foreign key to
     `ip_addresses`. Without one of them, `ip_addresses` cannot be deleted from.
3. **Derive membership from the 30-day observations**, or replace the counters by the windows'
   own counts. That already exists: `calculated_unique_ips` (rolling 30 days, months) is on the
   site. As a "lifetime" counter it would also count a returning IP again. It adds nothing over
   way 1, so it is not proposed.

## 3. The lifetime figures: options for the owner

**Common to every option.** The definition of "new" changes. A new IP becomes **"not seen in the
previous 31 days"** instead of **"never seen"**. For a 30-day index that is the better-defined
figure: it no longer depends on how long Atlas has been measuring a network. So an IP seen again
after more than 31 days counts as **new again** in
the site's `pool.churnRate` (and the 7d/30d `windowStats.churnRate`), in `calculated_windows.new_ips`,
in the lists' `first_seen` histograms and in a batch report's new IPs.

Nothing else on the site changes: unique IPs (24h, 30d, months), countries, regions, cities,
ASNs, recurring share, overlap, scores, value and prices all keep their values.

There is no difference before mid-December, because the history is shorter than 31 days. After
that, the size depends on how many of a network's IPs return after a gap of a month or more.
The calculator's own per-IP state already uses this 31-day memory.

`product_ips.first_seen`, `observation_count` and `run_count` then mean "since the IP's latest
return". This is optional and not proposed: a read-only query can size the effect after 15 Dec.
Count the IPs observed in the last 24 h whose `first_seen` is older than 31 days and that have no
observation by the same network in the 30 days before. Pulse sightings have no observations, so
the count is approximate.

| | (a) accept: everything keeps counting | **(b) freeze the lifetime counters** (recommended) | (c) estimates without per-IP rows |
|---|---|---|---|
| Site, API, calculator | the common change only | the common change only | the common change only |
| `pool_stats.unique_ips`, `scope_stats.metrics.unique_ips` | keep growing, counting a returning IP again: "first sightings plus returns after 31 days", drifting above the true lifetime count | frozen at the switch; `db-status` shows them as "lifetime until <date>" | HyperLogLog sketches per pool and scope: a returning IP never counts twice; about 1–2 % error |
| `provider_overlap.shared_ips` | keeps growing, with returns counted again | frozen the same way | a sketch per provider; small overlaps between two providers are estimated poorly (inclusion–exclusion) |
| `pool_ips`, `scope_ips` | kept, with `last_seen`, swept daily | **dropped**: 16.8 GB back on disk at once | dropped |
| Schema | `last_seen` on both tables, plus `ip_id` indexes or the foreign keys dropped | drop two tables; drop the `ip_observations` → `ip_addresses` foreign key | a new extension (`postgresql-hll`) on the production server, sketch columns; the same drops as (b) |
| Ingest | heavier: an update per sighting on two more tables; the global overlap lock stays | lighter: two inserts fewer per import, and no global overlap lock (`_overlap`) | about as (b), plus a sketch update per import |
| Level-off of the five tables | ≈ 67 GB plus update bloat | **≈ 46 GB** | ≈ 46 GB plus a few MB of sketches |
| Risk | figures that look exact but are not | the operator loses growing lifetime totals; they cannot be restarted with true values later | a new component on production, tied to PostgreSQL upgrades |

**Why (b):** nobody but the operator's status report reads the counters. Two reasons decide it:

1. **It frees 16.8 GB at once.** The tables `pool_ips` and `scope_ips` are dropped.
2. **Every import gets lighter.** Stopping `_overlap` takes the global overlap lock (817452905)
   out of every import, and with it two inserts per import. This also lightens the hour-start
   upload load that LOOP-IO-1 is working on.

(b) is also the cheapest to run, and it states plainly what the numbers are. (a) pays the most
for figures that slowly become wrong. (c) adds a production component for figures nobody
publishes.

**Frozen means labelled frozen.** Under (b), the switch date is stored once, as the setting
`lifetime_counters.frozen_at` written by the v25 migration.

- `atlas db-status` prints `cached_pools`, `cached_scopes` and `provider_overlaps` with
  `"frozen": true, "as_of": "<switch date>"`, and `provider_overlaps` changes `window` from
  `lifetime` to `lifetime until <switch date>`.
- The operator views name it too. `pool_details` and `scope_details` get a column comment
  (`COMMENT ON COLUMN … 'frozen as of <date>'`). The views' column lists stay the same, so no
  reader breaks.
- Nobody can then read the counters as live.

Rejected outright:

- Keeping `product_ips` forever. It is the largest of the five tables and breaks the owner's rule.
- An index on `product_ips(last_seen)`. Every sighting would update an indexed column, so no
  update could stay on its own page, and the index adds about 3 GB.
- An index on `ip_observations(ip_id)`. It would add one more index to the busiest table.

## 4. How the deletion runs

**Job.** A new orchestrator job, `ip_retention`, lives in a new module `archive/ip_retention.py`.
Like `archive`, it is off until the setting `ip_retention.enabled` is turned on. The operator
starts it by hand with `atlas db ip-retention --dry-run`, which prints the counts and
deletes nothing (as built, IP-RETENTION-3: `--apply` runs one gap by hand). The first production
run is a dry run that the operator reads.

As built, IP-RETENTION-4 (#1570):

- `--apply` requires `--expect-dbname <name>`. Before any other statement the tool compares it
  with `current_database()`; a different name is refused (exit 2, nothing changed). So a hand run
  with the wrong credentials file cannot sweep the wrong database. The orchestrator's job is
  unchanged: it sweeps its own database.
- The dry run keeps to the gap like `--apply`: it is refused outside HH:30–HH:55, and each heavy
  statement (the invariant check, the scan, the candidates, each count) runs under a
  `statement_timeout` that ends with the gap, without the sweep's pauses. It prints each
  statement's seconds. A statement that did not finish is named in `not_finished` with its
  reason (`cancelled`, `gap_ended` or `needs:<statement>`), and its count is null. If the dry
  run's scan cannot finish inside one gap, the sweep's own scan would stall too: that is a
  finding to report, not something to work around.
- The dry run also counts the monthly address walk. The walk deletes every address with no
  `product_ips` row, together with its enrichment: it runs E2 before the address delete. (The
  card's wording, "no `product_ips` and no `ip_enrichment` row", is narrower than what the code
  does.) `ip_addresses_walk` counts those addresses, minus the candidates;
  `ip_enrichment_e2_walk` counts their enrichment rows of used or newer releases (the older ones
  are in E1). No row is counted twice.

**When.** It starts daily at 01:30 UTC, after `archive` (00:40) and `overlap_limits` (00:50).

- It works only in each hour's gap, HH:30–HH:55. Builds start at least 6 minutes past the hour
  and take 15–24 minutes, and the pulse hour starts at :00 with its uploads around it.
- As built (architect, 10 Dec): builds now run back to back, so the sweep does not wait for the
  calculation's run lock. Its batches never conflict with a build (snapshots; the deleted rows are
  in no window), so it runs beside one, paced: after each batch it pauses as long again
  (`ip_retention.duty` 0.5), and its summary counts the batches started beside a build.
- It stops at a daily budget (60 minutes of work) and goes on in the next gap.
- Each step is idempotent and can be restarted.
- `job_failed:ip_retention` fires when the oldest `product_ips.last_seen` left is older than
  now − 33 days, the same idea as the archive's stall alert. As built: not when the run stopped at
  its budget (a first run catching up), but always past now − 38 days or after 3 runs in a row
  stopped at the budget.
- As built, IP-RETENTION-4: that oldest row is known only from a run's own scan. A run whose scan
  never completes (the invariant check or the scan is cancelled at the gap's end, every gap)
  therefore adds 1 to the setting `ip_retention.unscanned_runs`, whatever stopped it (never a
  switched-off run). A completed scan sets it back to 0. At 3 the alert fires and names the cause:
  "the sweep's scan did not complete in 3 runs in a row (<stop reason>, the longest cancelled
  statement <s> s)". It uses a counter rather than an independent `min(last_seen)` read, because
  that read would need an index on `product_ips(last_seen)` (rejected in section 3).
- As built, IP-RETENTION-4: the summary line gives each step's batch count, p50, p99 and longest
  (`batch_seconds`, from a sample of at most 4,096 durations per step). It lists apart the long
  statements cancelled at a gap's end (`cancelled`), which still count against the budget. This
  measures the "< 0.5 s per batch" in the table below.
- As built, the invariant check before the first delete reads only the observations older than
  30 days (a held or a restored day): newer ones are imported with their `product_ips` row.

**Steps and locks.** The table lock in every step is `ROW EXCLUSIVE`, which never conflicts with
a build's `ACCESS SHARE`. The job uses the orchestrator's own login: `atlas_ingest` has no
DELETE.

| Step | Batch | Advisory locks per batch transaction (in the imports' order) | Who waits |
|---|---|---|---|
| 1. `product_ips` | one sequential scan writes the keys with `last_seen` < cutoff into an unlogged work table; deletes of 10 k rows in key order, per network, re-checking `last_seen` < cutoff; `RETURNING ip_id` collects the candidate addresses | the ingest lock (817452901) shared, then that network's lock (817452906, hashtext(provider)) with `lock_timeout` 5 s: on timeout it skips to the next network | that network's imports, for at most one batch (< 0.5 s); none of its imports interleaves with a batch, so there is no deadlock on row order and no overlap race |
| 2. `ip_enrichment` E1 | 50 k rows of the oldest release with no `run_enrichments` row, rechecked in the batch | the ingest lock **exclusive**, tried (`pg_try_advisory_xact_lock`, no queueing): busy → retry later | every import, for at most one batch (< 0.5 s): a late upload enriched with an old release cannot lose rows half-way |
| 3. Candidate addresses | per chunk of candidate ids (sized to under 0.5 s): E2 (`ip_enrichment` rows of ids with no `product_ips` row), then `ip_addresses` with no `product_ips` and no `ip_enrichment` row | the ingest lock exclusive, tried | every import, for at most one chunk. This closes the race in which an import's `ON CONFLICT DO NOTHING` sees an address that the sweep then deletes before the import joins it |
| Monthly | step 3 over all ids (≈ 40 M, two index lookups each, a few minutes), for leftovers such as uncounted pulse IPs | as step 3 | as step 3 |

**Cost per day once level.** Daily deletes equal the daily inflow: about 4.5 M `product_ips`
rows, one release of about 5 M `ip_enrichment` rows, and 1.5 M addresses or fewer.

- **Reads.** The `product_ips` scan reads about 20–24 GB in 1–4 minutes. Sequential scans use a
  small buffer ring, so the cache is not flushed. The rest are index lookups.
- **Writes.** Deletes take about 3–7 minutes in total, so about 10–20 minutes of database work a
  day.
- **WAL.** A few GB a day, mostly full-page images of the pages touched since the last
  checkpoint. A whole release is clustered, so about 0.5 GB. Scattered `product_ips` rows could
  reach several GB on a bad day. If the server archives WAL for backups, that is added to the
  backups. The operator should watch the WAL rate in the first week.

**First run.** If the code ships around day 36–40, the first sweeps delete 5–9 days' worth: about
20–40 M `product_ips` rows and 5–9 releases. The daily budget spreads this over 2–3 days. The
tables level off at about their size on that day, so **each day earlier lowers the level by
about 1.5 GB**.

**Autovacuum.**

- **Schema setting.** `autovacuum_vacuum_scale_factor = 0.01` on `product_ips`, `ip_enrichment`
  and `ip_addresses`, the repo's precedent for the calculated tables, as part of the schema
  change.
- **Why.** With the default of 0.2, `product_ips` would be vacuumed only after about 5 days of
  deletes, and the freed space would not be reused before then.
- **Timing.** The sweep runs outside builds, so no long read transaction holds back the cleanup.
  Autovacuum removes the dead rows within minutes after each sweep, and a sweep outside builds
  lets it do so at once.
- **What vacuum does.** It frees space for **reuse**. On-disk size does not shrink: a repack is
  not proposed.
- **Indexes.** Old `ip_id` ranges empty whole index pages, which vacuum recycles. Half-empty
  pages remain, so indexes may settle at about 1.2–1.5× their compact size. A later
  `REINDEX CONCURRENTLY` (index only, writes go on) is possible but not proposed.
- **Dropping tables.** `DROP TABLE` of `pool_ips` and `scope_ips` in (b) returns their 16.8 GB to
  the disk at once. That is not a repack.

**Schema change v24 → v25 (option b), one time.**

- It drops `pool_ips` and `scope_ips`, drops the `ip_observations` → `ip_addresses` foreign key,
  and sets the autovacuum factors.
- `db-migrate` already takes the ingest, calculation and planner locks. The drops need short
  `ACCESS EXCLUSIVE` locks (`ip_observations`, the two tables) and `SHARE ROW EXCLUSIVE` locks
  on `ip_addresses`, `pool_stats` and `scope_stats`, so the migration runs in a gap between
  builds with a lock timeout.
- **Order.** v25 ships after the pending v24 release, never in the same deploy. The sweep job
  ships off and runs as a dry run first.
- **Rollback over v25.** The migration drops tables and a foreign key, so it cannot be undone by
  itself. IP-RETENTION-2 therefore ships a reviewed, tested down step, as DB-DOWN-24-1 did for
  v24 (#1570): `scripts/db/down-v25-to-v24.sql`, psql with `ON_ERROR_STOP`, a dry run by
  default, one transaction. It:
  - recreates `pool_ips` and `scope_ips` empty, with their keys and foreign keys;
  - removes the frozen setting and the comments;
  - puts the version back to 24;
  - recreates the `ip_observations → ip_addresses` foreign key as `NOT VALID`, so nothing is
    scanned and uploads do not wait. One limit: PostgreSQL 17 refuses `NOT VALID` on a
    partitioned parent (18 allows it). On 17 the script adds the key `NOT VALID` to each existing
    leaf partition, which are plain tables; partitions created after the rollback have none until
    the next up step. The script reads `server_version_num` and takes the parent path on 18 or
    newer.
  - The v24 code never relies on that key.
  - The down step's header says that partitions created after a rollback carry no key until the
    next up step. That affects integrity only: no reader depends on it.
- **Going up again after a rollback.** The v25 up step also drops any leaf-level
  `ip_observations → ip_addresses` keys an earlier down step left, so it is clean and
  idempotent. IP-RETENTION-2 tests up → down → up on a scratch database.
- **After a down step.** v24 code writing into the empty tables would count every IP as new
  again, so the frozen counters would jump. The down step's notes say so.
- **Grants.** `scripts/db/ingest-role.sql` and `dbserver/ingest.py` lose the two tables.

## 5. Calculator ids

- **Hashed modules.** No module in `calculator.SOURCES`, nor `detect`, `traffic`, `browser`,
  `verdicts` or `no_exit_answers`, needs a code change under (a), (b) or (c). The changes live in
  modules that are not hashed: `storage.py`, `storage_ingest.py`, `storage_batch.py`,
  `storage_status.py`, `dbserver/ingest.py`, `schema.sql` and the migration,
  `archive/ip_retention.py`, `orchestrator/jobs.py` and `job_table.py`. `releases.py` is not
  hashed and stays as it is.
- **The ids.** `IMPLEMENTATION_ID` and `LISTS_ID` stay the same, so no list is measured again and
  no snapshot head changes because of the code.
- **Wording.** The docstrings and comments that say "the product's first sighting" should say "the
  first sighting within the 31-day memory": `hourly.py`, `hourly_windows.py`, `sqlwindow.py`,
  `list_write.py` and `poolfig.py`. `implementation.code()` drops docstrings, and comments are
  not in the syntax tree, so the ids stay the same. The reviewer compares `implementation.ids()`
  on main and on the branch once.
- **Memos.** A deleted row was last seen before the cutoff, more than 31 days ago, so it belongs
  to no run inside any window. The memos keyed by run-set digests (slots, `calculated_distinct`)
  therefore stay valid.
- **Returning IPs.** A returning IP's new row appears only in new slices. The late-run rule
  handles a late upload as it does today: `first_seen` is lowered and `run_count` > the window's
  runs.

## 6. Day-31 proof queries (read-only, after the first full sweep)

Run them as the orchestrator's login, outside builds, with `SET statement_timeout = '15min'`.
Each one reads a whole table once.

```sql
-- product_ips: nothing last seen before the cutoff. Right after a sweep, oldest >= now - 31 d;
-- at any time >= now - 32 d (daily job). Earlier only while the archive holds older raw days.
SELECT count(*) AS rows, min(last_seen) AS oldest,
       min(last_seen) >= now() - interval '32 days' AS ok
FROM product_ips;

-- ip_enrichment E1: only releases a stored run still uses, plus newer ones (used = false is
-- allowed only above the oldest used release).
SELECT r.release_id,
       (SELECT count(*) FROM ip_enrichment e WHERE e.release_id = r.release_id) AS rows,
       EXISTS (SELECT 1 FROM run_enrichments x WHERE x.release_id = r.release_id) AS used
FROM dbip_releases r ORDER BY r.release_id;
SELECT min(t.started_at) AS oldest_run_with_kept_release
FROM run_enrichments x JOIN test_runs t USING (run_key);      -- follows the archive: >= now - 32 d

-- ip_enrichment E2: no enrichment of an IP that no network has seen since the cutoff (0, or a
-- handful from imports in flight).
SELECT count(*) AS stale FROM ip_enrichment e
WHERE NOT EXISTS (SELECT 1 FROM product_ips m WHERE m.ip_id = e.ip_id);

-- ip_addresses: every address still referenced (unreferenced = 0, or a handful in flight).
SELECT count(*) AS rows,
       count(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM product_ips m WHERE m.ip_id = a.ip_id)
                          AND NOT EXISTS (SELECT 1 FROM ip_enrichment e WHERE e.ip_id = a.ip_id))
         AS unreferenced
FROM ip_addresses a;

-- The invariant behind the dropped foreign key: every IP of the retained observations still has
-- its address and its network's product_ips row (both counts 0). Reads all ip_observations once.
SELECT count(*) FILTER (WHERE a.ip_id IS NULL) AS observed_without_address,
       count(*) FILTER (WHERE m.ip_id IS NULL) AS observed_without_product_row
FROM (SELECT DISTINCT s.product_id, o.ip_id FROM ip_observations o
      JOIN test_runs t USING (run_key) JOIN scope_stats s USING (scope_id)) x
LEFT JOIN ip_addresses a ON a.ip_id = x.ip_id
LEFT JOIN product_ips m ON m.product_id = x.product_id AND m.ip_id = x.ip_id;

-- pool_ips, scope_ips. Option (b): gone.
SELECT to_regclass('pool_ips') IS NULL AND to_regclass('scope_ips') IS NULL AS dropped;
-- Option (a) instead: SELECT count(*), min(last_seen) >= now() - interval '32 days' FROM pool_ips;
--                     (and the same for scope_ips)

-- Level-off: run daily for a week; total size flat after the first sweeps, dead rows back
-- near 0 after each autovacuum.
SELECT relname, pg_size_pretty(pg_total_relation_size(relid)) AS size, n_live_tup, n_dead_tup,
       last_autovacuum
FROM pg_stat_user_tables
WHERE relname IN ('product_ips', 'ip_enrichment', 'ip_addresses', 'pool_ips', 'scope_ips')
ORDER BY relname;
```

The job's own `job_runs` rows (deleted rows per table and step, the cutoff, `held_by_archive`)
are the daily record, to compare with the inflow.

## 7. Code cards (after the owner's choice; careful lane)

For (b), two cards. **Card 1** must merge before card 2 enables the `ip_addresses` step.

1. **IP-RETENTION-2, schema v25 and ingest.** About 150–250 production lines.
   - Stop `add_pool_ips`, `add_scope_ips` and `_overlap`, and leave `metrics.unique_ips`,
     `pool_stats.unique_ips` and `provider_overlap` as they are.
   - Migration v24 → v25 and its down step.
   - `db-status` shows the frozen counters with the v25 date.
   - Grants (`ingest-role.sql`, `dbserver/ingest.py`, the API role test's list).
   - `scripts/rebuild_verification.py` and `scripts/scale/*`.
   - Tests, and the docs paragraphs under `docs/paragraphs/index-storage`.
2. **IP-RETENTION-3, the sweep.** About 250–350 production lines.
   - `archive/ip_retention.py` (cutoff, the three steps, dry run, budget, gap and run-lock
     checks).
   - The CLI.
   - The orchestrator job, its setting, and its stall alert.
   - Tests on a scratch database: the archive guard, the invariant check, the import race under
     the locks, and a returning IP counted as new.
   - Docs: the new definition of churn ("new" = not seen in the previous 31 days), in
     - `api/fields/measurement-blocks-top-level-and-each.md`, the `pool.churnRate` row, from
       which the generated `api/FIELDS.md` is built;
     - an `api/CHANGES.md` entry, as the definition changes, not the field;
     - `docs/index.html`, section `calculated`, the paragraph "Cutoff values from memos
       (CALC-INC-2)" (new IPs);
     - the comment and docstring wording in section 5, which is not hashed.

Order: IP-RETENTION-2 after the pending v24 release, in its own deploy, with its down step.
IP-RETENTION-3 after it, its job off, then a dry run, then on. Neither reaches production before
the staging rehearsal passes: `docs/runbooks/ip-retention-rehearsal.md` (RETENTION-REHEARSAL-1).

**15 Dec, day-31 check:** `product_ips`, `ip_enrichment`, `scope_ips`, `pool_ips` and
`ip_addresses` will still hold everything since 14 Nov. That is expected, and this card is the
answer. The raw tables (`ip_observations`, `run_buckets`, `run_geo_buckets`, runs and batches)
are the archive's, and they are checked as planned. These five pass the section 6 queries from
the first full sweep of IP-RETENTION-3 on.

Restoring an archived day into production stops working for IPs that later came back under a new
`ip_id`. `archive/restore.py` refuses them by design. The archive docs should say to restore into
an empty database.

## 8. Draft of the owner's question

**Question 1: What should happen to the "ever seen" address totals when the database remembers
only the last 30 days of addresses?**

**What it's about:**

- **Today.** Atlas records every internet address (IP address: the number a computer uses on the
  internet) through which a tested network answers. It keeps every one of them forever. That
  part of the database grows by about 2 GB a day (65 GB a month), and you asked that it keep only
  the last 30 days.
- **An example.** Network "Nova" answers through Ben's home router on 1 December, then not again
  until 10 January. With a 30-day memory, Atlas has forgotten Ben's address by 10 January and
  counts it as new that day.
- **On the website,** this changes only the "churn" figure (the share of a network's addresses
  that are new in the period). Today "new" means "never seen before". With the change, it means
  "not seen in the previous 31 days". A network whose addresses come back after more than a
  month will show a little more churn. Every other figure stays the same. This happens with
  every option below; only keeping every address forever would avoid it. We think the new
  meaning is the better one for an index of the last 30 days: it no longer depends on how long
  Atlas has been measuring a network.
- **For the operators,** a status report shows three "ever seen" totals: addresses per test
  setup, per test setup with its speed settings, and addresses shared by two networks. No user
  sees them. They are correct only while every address is remembered.

**Your options:**
1. **Freeze the three totals on the switch day and delete the two address lists behind them** (recommended)
   - Users: only the churn change above.
   - Operators: the totals stop growing, and the report marks them "frozen, as of <date>". The
     30-day totals on the website stay.
   - Cost: frees about 17 GB at once. The address tables stay at about 46 GB instead of growing
     2 GB a day. Uploads also get lighter: each one no longer waits its turn to update the
     shared-address totals, which helps at the start of each hour, when most uploads arrive.
   - Risk: the totals cannot later be restarted with true "ever seen" values.
2. **Keep the totals counting, accepting that a returning address counts twice**
   - Users: only the churn change above.
   - Operators: the totals keep growing but slowly overstate "ever seen".
   - Cost: about 21 GB more disk than option 1, more database work on every upload, and a
     slower daily clean-up.
   - Risk: the totals look exact but are not.
3. **Replace the totals by close estimates kept in a compact form**
   - Users: only the churn change above.
   - Operators: the totals keep growing and never count a returning address twice, but they are
     off by 1–2 %. Small shared-address totals become unreliable.
   - Cost: a new add-on for the production database (installing and maintaining it) and more
     code.
   - Risk: a new component on production that must follow every database upgrade.

**Why we recommend 1:**

- **Now:** it is the cheapest and frees the most space at once.
- **Later:** every upload does less work, and the totals say plainly what they are.
- Option 2 pays more every day for numbers that slowly become wrong. Option 3 adds a
  production component for numbers no user sees.

**Hard to undo:**

- Addresses older than 30 days leave the database for good. The daily archive files keep each
  day's raw tests, so old data can still be loaded into a separate database.
- With option 1, the two deleted lists cannot be rebuilt from the database.

**If you don't decide:** these tables keep growing by about 2 GB a day (65 GB a month), and the
30-day rule is not met for them.

**Your answer:** one line, for example `Q1: 1`.
