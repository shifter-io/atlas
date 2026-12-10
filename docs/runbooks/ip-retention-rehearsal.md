# IP retention: the staging rehearsal (RETENTION-REHEARSAL-1)

This runbook rehearses on staging what production will get from the IP retention cards:
schema v25 (IP-RETENTION-2) and the first real sweep (IP-RETENTION-3). Staging runs it on more
than 31 days of real data. It compares every API endpoint before and after, in two layers taken
together (API-DATA-FINGERPRINT-1), and rehearses the rollback:

- **HTTP** (ENDPOINT-COMPARE-1, `scripts/api/endpoint_snapshot.py --max-pages 3`): every route
  and every value of its parameters, field by field, with the first 3 pages of each paged list
  and its paging metadata. Every page of every list would be 80-150 k requests, 12-20 h at the
  rate the shared host allows, for each of S1 … S4.
- **Data** (`scripts/api/data_fingerprint.py`): a count and an order-independent hash of every
  row the API can read: the tables of `src/atlas/dbserver/api_tables.txt` and schema `site`,
  the API's login reading nothing else (`db-server check`, `TestAPIRoleIsRefused`), and of the
  build tables the served build, its 30-day rank history and its network lists. The API's code
  is the same in S1 … S4 (`api/` has no Go change between `$V24` and v25), so at the same T
  equal readable rows mean equal answers on every deeper page too.

The owner's condition (10 Dec): "tested properly on STAGING … test every single endpoint before and after and compare results". **Nothing of v25 or the sweep
reaches production before this rehearsal passes.**

- **Who runs it:** the operator, on the server that hosts staging (production's manager). The
  steps that write go to the staging database `proxy_reviews_staging` only.
- **Who reads the result:** the architect rules PASS or STOP from the results file (section 6).
  The owner gets a plain summary before production gate 2 (section 8).
- **When:** once Spaces holds 35 days of raw files for the chosen networks. Production's first
  data is from 14 Nov 17:29Z, so that is about 19 Dec. The code cards must be merged first:
  #1564 (v25), #1565 (the sweep and its by-hand run) and #1566 (the endpoint tool).
- **Plan:** `docs/plans/ip-retention.md` (the rules, the locks, the proof queries in section 6).

## 1. What must hold, and why

**Expected difference: NONE**, apart from the fields in `scripts/api/volatile-fields.txt`
and the paths in `scripts/api/fingerprint-volatile.txt`.

- The sweep deletes only `product_ips` rows whose `last_seen` is before the cutoff, then the
  `ip_enrichment` and `ip_addresses` rows nothing refers to any more. Such an IP was last seen
  more than 31 days ago. It is in no 24h, 7d or 30d window, so no served figure moves when the
  sweep runs.
- The new churn definition ("new" = not seen in the previous 31 days) shows only **later**,
  when a swept IP returns. A static staging database has no returning IPs, so the rehearsal
  cannot show it, and must not.
- So **any** difference in any comparison is a STOP (section 7), never "probably fine".

The sweep's cutoff is the earliest of now − 31 days, the start of the oldest UTC day still
holding raw rows, and the oldest observation bucket (plan, section 2). Because the cutoff never passes
the oldest raw day kept, a slow rehearsal cannot sweep an IP that a window at T reads: every IP
observed in the retained raw days keeps its row. Still keep steps 2 to 6 within about a day of
T, so the 30-day window at T stays nearly whole. Staging's orchestrator,
and with it the daily archive job, stays off. Without step 2 below, the 35 loaded days would
all keep their raw rows, the cutoff would stay at day 0 and the real sweep would delete
nothing. So step 2 purges the raw days older than 30 days, as production's archive does.

## 2. Safety rules (every step)

1. **Staging's orchestrator stays OFF** for the whole rehearsal. It can launch droplets on the
   shared DigitalOcean account. Check before every step:
   `systemctl --user is-active atlas-staging-orchestrator.service` prints `inactive`, and
   `systemctl --user list-timers 'atlas-staging-*'` lists nothing active. The sweep runs by hand
   (`atlas db ip-retention --apply`), never as the orchestrator's job.
2. **Staging database only.** Every write names staging's database file
   (`~/.config/atlas/staging/database.toml`, database `proxy_reviews_staging`). Check its
   `dbname` before each step. `scripts/retention_rehearsal.py purge` refuses any other database
   by itself, and so does `atlas db ip-retention --apply --expect-dbname proxy_reviews_staging`
   (#1570: `--apply` needs the flag, and a different `current_database()` exits 2 with nothing
   changed).
3. **No production database access**, not even read-only, by any step here. Production's build
   durations come from the operator's normal monitoring.
4. **Spaces is read-only here.** Only `retention_rehearsal.py fetch` (that is,
   `atlas archive raw`) reads the bucket. Nothing here uploads: the purge exports its day files
   to a local folder and removes them. Never run `atlas archive run` against staging: it
   uploads day files into production's bucket.
5. **The server is production's manager.** Run the fetch, the rebuild and the builds under
   `nice -n 10 ionice -c2 -n7`, and never start one in HH:55–HH:15 (the hour starts: uploads and
   the hourly build). Pause the load while production's calculation scope
   (`atlas-calculate.scope`) is active, if you can see it. Compare production's build durations
   on the load days with the 7 days before (the daily build-trend lines). If they grow more
   than 10%, pause the load and report.
6. **Disk.** Before the load, free space on the database volume must be at least twice the
   estimate of step 0. Re-check after each loaded day; stop the load if the estimate was wrong
   by more than 25%.
7. **Private results.** Snapshots, reports and the results file go to
   `~/atlas-rehearsal/<YYYY-MM-DD>/` on the server (mode 0700), never into the repository or an
   issue. They hold full API answers.

## 3. The dataset

**Source: the raw hour files in Spaces, replayed through the real ingest path.**
`atlas archive raw --hour H --network N --out ROOT` extracts one network-hour (sha256-checked)
into a spool layout, and `atlas archive rebuild --spool ROOT` imports it with `storage.ingest`,
run by run, as production's uploads did. `scripts/retention_rehearsal.py fetch` loops the first
over the chosen networks and hours.

Not used, and why:

- **Day files** (`atlas archive restore`): a day file holds no `product_ips` rows (archive
  `tables.py`), so a restored day has observations without their `product_ips` row. The sweep's
  invariant check then fails, and there is nothing of `product_ips` to sweep. A day file also
  holds every network.
- **The scale replay** (`scripts/scale/replay.py`): it replays simulated days built from hour
  slices, not the stored 35 days.
- **A copy of production's database:** 326 GB, too big for the shared server.
- **Synthetic aged rows:** they exercise no real data.

**Networks: 4 or 5**, from the operator's inventory (`notes/retention-rehearsal-inventory.md`):

- the busiest network (the most raw bytes in Spaces over the period);
- the network with the heaviest churn (the highest 30d `pool.churnRate` on the site);
- 2 or 3 more, one of them with a small pool.

Use the network folder names of the bucket (`raw-files/YYYY/MM/DD/HH/<network>.tar.zst`).

**Days: at least 35**, from the first day with raw files (14 Nov) to the last whole hour before
the load starts. **T** is the end of the last loaded hour (`YYYY-MM-DDTHH:00:00Z`).
Start the rehearsal within a few hours of the load's end: the purge's due rule uses the real
clock, so a late start shortens the 30-day window at T (equally in every snapshot).

**DB-IP releases.** The raw files are spooled before enrichment, and the rebuild enriches daily
and pulse runs with the `--mmdb` file it is given. Rebuild **day by day with that day's release**
(`dbip-full-YYYY-MM-DD.mmdb`; the inventory says which old releases can still be had), so the
database holds several releases, as production does, and the sweep's E1 rule (whole releases
no stored run uses) has real work. The minimum is **two different releases, the older one used
only by days that step 2 purges**. Record which file each day used.

**Known limits of this dataset.** They are the same in every snapshot and independent of the
per-IP tables. The results file lists them, so nobody reads "no difference" as "covered":

- **No estimates.** The rebuild does not run the hour formula, so no hour is released. Windows
  have no `estimated` block. The IP counts that API-ESTIMATES-1 serves from the estimate
  (`pool.uniqueIps24h`/`uniqueIps30d`, window `uniqueIps`, `geo[].ips`, `asns[].ips`, place
  `ipsSum`) are served as the measured counts instead. The 24h IP chart
  (`series.uniqueIps24h`, one point per released hour) and the `hour_released` tape events are
  empty.
- **Pulse runs without their batch.** The batch rows are not in the raw files. The rebuild
  imports such a run unlinked (its `unlinked` list), as any rebuild into an empty database
  does. Figures that read batches (batch-based uptime and outages, batch tape events) may be
  empty or N/A.
- **No browser runs.** The browser bundles are not loaded (no `--spaces-file` on the rebuild).
  The `w.targets.<id>.browser` blocks and the browser scores are absent.
- **No import beside the sweep.** Nothing uploads to staging, so the race between an import
  and a sweep batch is not exercised. It is covered by #1565's two-session race test, #1588's
  session-lock tests and the watched first production run (gate 5).
- Every other field: S1 itself shows which answers are N/A or empty. Step 3 lists them.

## 4. The steps

Shell set-up, on the server, as the user staging runs as:

```sh
export STAGING_DB=~/.config/atlas/staging/database.toml
export ATLAS=~/atlas/staging/venv/bin/atlas      # the installed staging code (v24, later v25)
export SRC=~/atlas/staging/src                    # its checkout: scripts/, configs/
export PY=~/atlas/staging/venv/bin/python         # its interpreter: the helpers import atlas
umask 077                                         # every folder and file below: owner only
export OUT=~/atlas-rehearsal/$(date -u +%F); mkdir -p "$OUT"
export NICE="nice -n 10 ionice -c2 -n7"
export V24=9af7da99   # schema v24, the first commit with `siteapi routes`, the one before v25
export V25=<the main commit with #1564, #1565 and #1566>
export SETUP=<the operator's usual deploy checkout, at $V25>/scripts/server-setup.sh
export API_DIR=~/atlas/staging/api   # server-setup.sh's API folder: blue, green, serving
export API_DB=<the staging API's own database file; without one, a read-only login's>
```

`$V24` is not production's release: that one (ff828fee) has no `siteapi routes` command, which
the snapshots need. 9af7da99 (#1590) is the only commit at or after the command's arrival and
before v25 (#1591, d52d1f1f), and its API answers match ff828fee's but for ENDPOINT-COMPARE-1's
route list.

Run `server-setup.sh` from the operator's usual deploy checkout (`docs/release-checklist.md`),
never from `$SRC`: the deploy moves that checkout while the script runs.

Three names come from cards merged after this runbook was written: `atlas db ip-retention` and
its flags (#1565; the sweep's one command name, in every page), `scripts/api/endpoint_snapshot.py`
with `scripts/api/volatile-fields.txt` (#1566), and `scripts/db/down-v25-to-v24.sql` with its
checksum variable (#1564). Check each against its `--help` or header before the rehearsal, and
correct this page if they differ.

The builds (S1 … S4) all use one command, so they differ only by the code and the data. Each is
a full recount at the fixed time T (no stored list is reused, so S3 really reads `product_ips`
again), in the staging calculation scope that `--migrate-only` checks:

```sh
build() {  # build <label>: one full build at T, published; its JSON and duration go to $OUT
  /usr/bin/time -f "%e s" -o "$OUT/$1.build-time" \
  systemd-run --user --scope --quiet --unit=atlas-staging-calculate \
    -p MemoryMax=8G -p CollectMode=inactive-or-failed -- \
  $NICE "$ATLAS" calculate --database-file "$STAGING_DB" \
    --methodology "$SRC/configs/methodology.toml" --as-of "$T" --publish --full \
    > "$OUT/$1.build.json"
}
```

After each build, wait until staging's API serves it: the live colour's admin `/healthz`
(blue `localhost:9190`, green `localhost:9191`) shows `status` ok and a `fingerprint` whose
`build_id` is the `snapshot_id` in `$OUT/<label>.build.json` (every build gets a new id, even
at the same T). A
deploy switches the colour, so read which one is live after each `server-setup.sh`. Then take the
snapshot from the live colour's public listener (blue 9090, green 9091):

```sh
snap() {  # snap <label> <API base>; PLAN=1 snap ... prints the plan first
  local bin="$API_DIR/$(cat "$API_DIR/serving")/siteapi" es="$SRC/scripts/api/endpoint_snapshot.py"
  if ! "$bin" routes --json > "$OUT/routes-$1.json"; then
    cp "${ROUTES_BUILT:?the live siteapi has no routes command: set ROUTES_BUILT}" "$OUT/routes-$1.json"
    echo "$1: routes from $ROUTES_BUILT" >> "$OUT/routes-source.txt"
  fi
  cmp "$OUT/routes-S1.json" "$OUT/routes-$1.json" || { echo "STOP: routes differ from S1"; return 1; }
  [ -z "$PLAN" ] || "$PY" "$es" snapshot --base "$2" --routes "$OUT/routes-$1.json" --max-pages 3 --plan
  "$PY" "$es" snapshot --base "$2" --routes "$OUT/routes-$1.json" --max-pages 3 \
    --allow-status 404 --out "$OUT/$1" \
    || { echo "STOP: $1 has a 5xx, no answer or an unasked route (run snap $1 again to resume)"; return 1; }
  "$PY" -c 'import json, sys; from datetime import datetime as d; a = json.load(open(sys.argv[1]))["asOf"]
sys.exit(a is None or d.fromisoformat(a) != d.fromisoformat(sys.argv[2]))' "$OUT/$1/snapshot.json" "$T" \
    || { echo "STOP: $1 is not at T"; return 1; }
}

fp() {  # fp <label>: the data fingerprint of the build the API serves, after its snap
  $NICE "$PY" "$SRC/scripts/api/data_fingerprint.py" fingerprint --database-file "$API_DB" \
    --expect-dbname proxy_reviews_staging --out "$OUT/$1.fingerprint.json" \
    || { echo "STOP: $1's fingerprint failed (run fp $1 again to resume)"; return 1; }
  "$PY" -c 'import json, sys; from datetime import datetime as d; a = json.load(open(sys.argv[1]))["build"]["asOf"]
sys.exit(d.fromisoformat(a) != d.fromisoformat(sys.argv[2]))' "$OUT/$1.fingerprint.json" "$T" \
    || { echo "STOP: $1's fingerprint is not at T"; return 1; }
}

both() {  # both <A> <B>: both layers compared, always both; fails unless each exits 0
  local http=0 data=0
  "$PY" "$SRC/scripts/api/endpoint_snapshot.py" compare "$OUT/$1" "$OUT/$2" \
    --allow-status 404 || http=$?
  "$PY" "$SRC/scripts/api/data_fingerprint.py" compare \
    "$OUT/$1.fingerprint.json" "$OUT/$2.fingerprint.json" || data=$?
  [ "$http" = 0 ] && [ "$data" = 0 ] || { echo "STOP: $1/$2 HTTP $http, data $data"; return 1; }
}
```

- **Routes.** Each snapshot passes `--routes`, so the tool never runs `go run` (there is no Go
  toolchain to use on a manager). The file is the live colour's own `siteapi routes --json`.
  If that binary has no `routes` command (a siteapi older than 9af7da99), `ROUTES_BUILT` names
  a file built from the same commit on a disposable server (`go run ./cmd/siteapi routes --json`
  in `api/`; one was built at d52d1f1f on 10 Dec), copied to the server; `routes-source.txt`
  records it, and the results file names its commit. The file must
  be the same for S1 … S4 (`cmp`): v25 changes no route.
- **The plan** (`PLAN=1 snap …`, optional, for S1 at least): the request count per route and the
  time at the rate, before the snapshot starts.
- **The same options in every Sx:** `--max-pages 3 --allow-status 404` and nothing else (never
  `--max-values`), so every snapshot asks the same requests; `both` compares with
  `--allow-status 404` every time. **404 is decided up front** (the variants the data has
  nothing for, such as an unknown `/v1/methodology/{name}` or `/v1/places/{dimension}/{key}`,
  asked here for the first time): it is an answer in `snapshot` and `compare`, never a 5xx,
  no answer or any other status. `compare` still fails when a 404 appears or disappears
  between two snapshots (a status change). Each `$OUT/<label>/snapshot.json` lists the 404s in
  `allowedNon2xx`: per route a count and the first 5 request ids. A 404 already in S1 is a
  pre-existing finding for a card of its own, not a STOP.
- **The fingerprint** (`fp`) is taken after `snap`, of the build the API serves then, with the
  staging API's own login (`$API_DB`): what that login cannot read is not part of any answer.
  It is read only (a read-only session, `--expect-dbname`), waits in HH:53–HH:15 between
  tables (rule 5), prints each table's rows and seconds, and resumes: run `fp <label>` again
  with the same file. It refuses a served build that is not a v4 build. A build published while
  it runs makes it exit 1 and start again from nothing. Record each table's seconds: the first
  run is the measure of its cost. `--statement-timeout` stays at its default (1800 s, 30
  minutes): the option is for diagnosis only, and the rehearsal never passes it. A table that
  reaches the timeout is named in the results file and goes to the architect, who decides.
- **Schema `site`** has no volatile path: nothing in the rehearsal writes it. The deploy's
  catalog step (`atlas db-seed --only targets`) writes only missing or differing rows, so an
  unchanged catalog leaves `site.revision` and every `updated_at` as they were. A `site`
  difference is a finding like any other.
- **The as-of.** `**.asOf` is a volatile field, so no comparison would show a build at the
  wrong time. The snapshot records `/v1/meta`'s `snapshot.asOf`, asked before and after the
  run, in its `snapshot.json` (null when the two differ or a resume mixes builds). `snap` stops
  unless it is T, and `compare` fails when the two snapshots' as-of differ. The fingerprint's
  `compare` does the same: it exits 1 (a failed comparison, not 2, bad use) when the two as-ofs
  differ, and that is accepted as it is. Never pass `--allow-asof-change` to either tool in this
  rehearsal: S1 … S4 are all at T.

### Step 0. Preflight

1. The inventory is there: networks, Spaces bytes per network for the period, the DB-IP release
   files per day, staging's database state and its endpoint list.
2. The orchestrator and the staging timers are off (rule 1). `$STAGING_DB` names
   `proxy_reviews_staging`.
3. Staging's database is **empty, on v24**: staging deployed at `$V24`
   (`bash "$SETUP" staging --ref $V24`), its database recreated empty by the
   database owner, then `$ATLAS db-init --database-file "$STAGING_DB"` and the deploy run again
   (its catalog step seeds the targets). `SELECT count(*) FROM test_runs` prints 0.
4. **Disk and time estimate.** Fetch and rebuild day 1 alone (step 1 for one day). Ratio =
   growth of `pg_database_size` ÷ that day's raw bytes. Estimate = ratio × the subset's raw
   bytes for the whole period. Free space ≥ 2 × estimate (rule 6). Time = day 1's duration ×
   days. Write both in the results file.

### Step 1. Load the days

One day at a time, fetched, rebuilt with that day's DB-IP release, then its spool removed (the
spool never holds more than a day):

```sh
NETWORKS=<a,b,c,d>
for D in $(seq <first index> <days-1>); do   # 0 at the start; a resume starts at the failed day
  DAY=$(date -u -d "<first day> + $D day" +%F)
  $NICE "$PY" "$SRC/scripts/retention_rehearsal.py" fetch --spaces-file <staging's spaces.toml> \
    --networks "$NETWORKS" --from "$DAY" --to "$DAY" --out "$OUT/spool" >> "$OUT/fetch.jsonl" \
    || { echo "fetch failed on $DAY"; break; }
  $NICE "$ATLAS" archive rebuild --spool "$OUT/spool" --from "$DAY" --to "$DAY" \
    --database-file "$STAGING_DB" --mmdb <the release file for $DAY> > "$OUT/rebuild-$DAY.json" \
    || { echo "rebuild failed on $DAY: its spool is kept"; break; }
  cat "$OUT/rebuild-$DAY.json" >> "$OUT/rebuild.jsonl"
  rm -rf "$OUT/spool/${DAY//-//}"
done
```

- Respect rule 5 between days: a day that would start in HH:55–HH:15 waits.
- `fetch` lists the network-hours with no object as `missing`. A network may have quiet hours;
  a missing day is a STOP for the dataset (choose another network).
- `rebuild` reports `runs`, `imported`, `unlinked` and `not_enriched`. Record them per day.
  `not_enriched` above a handful is a STOP: the release file is wrong for that day.
- A failed day stops the loop and keeps its spool. Resume from that day: fetch skips what
  `fetched.txt` lists (the spool still holds it) and the rebuild skips runs already stored.
  Read each day's `not_enriched` before going on.
- Set `T` from the last loaded hour: `export T=<YYYY-MM-DDTHH:00:00Z>`.

### Step 2. Purge the raw days older than 30 days

As production's daily archive does, without Spaces:

```sh
$NICE "$PY" "$SRC/scripts/retention_rehearsal.py" purge --database-file "$STAGING_DB" \
  --work-dir "$OUT/purge" > "$OUT/purge-dry.json"          # the dry run: days and rows
$NICE "$PY" "$SRC/scripts/retention_rehearsal.py" purge --database-file "$STAGING_DB" \
  --work-dir "$OUT/purge" --apply > "$OUT/purge.json"
```

The dry run prints each due day with its rows per table and deletes nothing. The apply exports
each due day to `$OUT/purge` (local, removed after) and deletes it with the archive's own
`purge_day`: the due rule, the manifest's row counts, one transaction under the ingest lock. It
stops at the first day that is not due (`not_due`). A day that fails ends the run with exit 1 and
`failed`: the days before it are purged and listed, that day is not; read the error before
running it again. Expect about 5 days purged, and the oldest
raw day about 30 days before now.

Then take **the counts before** (section 5, "Rows and sizes").

### Step 3. S1 on v24, and S1b (determinism)

```sh
build S1; <wait for /healthz>; snap S1 <API base>; fp S1
build S1b; <wait>; snap S1b <API base>; fp S1b
both S1 S1b
```

S1b is a control: two builds of the same code at the same T must not differ. If they do, the
later comparisons cannot be read; STOP and send the difference to the architect.

From S1, list in the results file the 404 variants per route (a count and the first 5 examples,
from `allowedNon2xx`; no other non-2xx is allowed) and the fields that read N/A or are empty,
beside the known limits of section 3.

### Step 4. v25: migrate first, then the full setup; S2 and S2b

```sh
systemctl --user is-active atlas-staging-orchestrator.service atlas-staging-calculate.scope
bash "$SETUP" staging --ref $V25 --migrate-only   # always this, never a bare `atlas db-migrate`
bash "$SETUP" staging --ref $V25
snap S2 <API base>; fp S2                        # v25 code serving the current build (S1b)
build S2b; <wait>; snap S2b <API base>; fp S2b   # v25 at T, before the sweep
```

Record the migration's output and duration. `pool_ips` and `scope_ips` are gone and the
version is 25. S2 shows that v25 serves the same answers from the v24 build (S1b, equal to S1). S2b is the diagnostic: v25 code at T
before the sweep, so a difference is pinned to the migration or to the sweep.

### Step 5. The sweep

The command and flag names are those #1565 ships (`atlas db ip-retention --help`); adjust
them here if they differ.

1. **Dry run**, in an HH:30–HH:55 gap between builds (since #1570 it is refused outside one,
   exit 2): `$ATLAS db ip-retention --dry-run --expect-dbname proxy_reviews_staging
   --database-file "$STAGING_DB" > "$OUT/sweep-dry.json"`. It prints the database's name, the
   cutoff, `held_by_archive` and the rows per table it would delete. The cutoff must be about
   now − 31 days (not held at day 0); `product_ips` must have rows to delete (the IPs seen only
   in the purged days); `ip_enrichment` should show at least one whole release (E1).
   `ip_addresses_walk` and `ip_enrichment_e2_walk` are what the 1st of a month's address walk
   would delete too. `not_finished` must be empty. A statement listed there as `cancelled` ran
   into the gap's end: record it and its `statement_seconds`, because the sweep's own scan would
   stall the same way. That is a finding for the architect; do not work around it.
2. **The lock sampler**, in a second terminal, for the whole real run:

   ```sh
   psql "<staging connection>" -X -o "$OUT/sweep-locks.txt" <<'SQL'
   SELECT now()::time(0) AS at, a.pid, a.application_name, a.state,
          round(extract(epoch FROM now() - a.xact_start)) AS xact_s,
          a.wait_event_type, a.wait_event, pg_blocking_pids(a.pid) AS blockers,
          (SELECT string_agg(l.locktype || ':' || l.mode, ',') FROM pg_locks l
            WHERE l.pid = a.pid AND NOT l.granted) AS waiting_for,
          left(a.query, 80) AS query
   FROM pg_stat_activity a
   WHERE a.datname = current_database() AND a.pid <> pg_backend_pid() AND a.state <> 'idle'
   \watch 5
   SQL
   ```

   (The orchestrator's INGEST-LOCK-LOG-3 sampler cannot run: the orchestrator is off.)
3. **The real sweep**, by hand, in an HH:30–HH:55 gap between builds (the sweep's own gap
   rule, #1565, refuses outside it):
   `/usr/bin/time -f "%e s" -o "$OUT/sweep.time" $ATLAS db ip-retention --apply
   --expect-dbname proxy_reviews_staging --database-file "$STAGING_DB" > "$OUT/sweep.json"`.
   It may stop at its budget or at the gap's end: run it again in the next gap (a new
   `sweep-<n>.json`) until it reports nothing left. Record each run's summary line, with its
   `batch_seconds` (each step's batches, p50, p99 and longest) and `cancelled`. Stop the sampler
   after the last run.
4. **After:** the proof queries of `docs/plans/ip-retention.md` section 6 (all of them,
   including the invariant: both counts 0), then a **second dry run** (in a gap, with
   `--expect-dbname proxy_reviews_staging`, as in step 1): it must show 0 rows for
   every table. Then take **the counts after** (section 5).

### Step 6. S3, and the comparisons

```sh
build S3; <wait>; snap S3 <API base>; fp S3
for X in S2 S2b S3; do both S1 "$X"; done
both S2 S3
```

`both S2 S3` is the comparison that isolates the sweep, in both layers: v25 code serving the
same build at T, before and after it. It is offline and asks nothing. It is not implied by
the S1 comparisons: if one of them showed a listed (allowed) difference, the two would no longer
equal each other.

Each comparison must exit 0, in both layers (no difference, no 5xx or other non-2xx than the
404s of S1 in either snapshot, no table whose count or hash differs). Keep each report.

### Step 7. The rollback: v24 again, and S4

```sh
systemctl --user is-active atlas-staging-orchestrator.service atlas-staging-calculate.scope
psql "<staging connection>" -X -v v24_checksum=<v24 schema checksum> \
  -f "$SRC/scripts/db/down-v25-to-v24.sql"                       # dry run: read its output
psql "<staging connection>" -X -v v24_checksum=<v24 schema checksum> -v apply=1 \
  -f "$SRC/scripts/db/down-v25-to-v24.sql"
bash "$SETUP" staging --ref $V24
build S4; <wait>; snap S4 <API base>; fp S4
both S1 S4
```

Run the down step only with the orchestrator stopped (the check above; it also refuses while the
ingest or planner lock is held), from the v25 checkout, before the deploy of `$V24` (a full
deploy of the older commit stops first, naming the down step). Use the variable name the
script's header gives; compute the checksum from `$V24` as that header says. S4 shows that the
v24 code builds on the swept, rolled-back database and serves the same answers. Record the down
step's output and duration.
CI runs PostgreSQL 17; the down step picks its foreign-key path from `server_version_num` (17:
per leaf partition; 18 and newer: the parent). Staging runs 17.12 (read 9 Dec); production's
version is recorded in the rehearsal inventory. The parent path (18+) is untested in CI: if
either database is on 18, the rehearsal's S4 rollback step is its real test.

Staging then stays on v24 with the rehearsal's data. The next staging deploy of v25 migrates it
up again, which also checks up → down → up on real data.

## 5. What to record

Everything goes to `$OUT/results.md`, from these files:

| What | Where it comes from |
|---|---|
| Networks, days, T, the DB-IP release of each day | the step 1 loop |
| Load: per day fetched, missing, runs, imported, unlinked, not_enriched, duration | `fetch.jsonl`, `rebuild.jsonl` |
| Purge: days, rows per table | `purge-dry.json`, `purge.json` |
| Migration v24 → v25 and the down step: output, duration | the commands' output |
| Sweep dry run: cutoff, `held_by_archive`, rows per table, the walk's rows, `statement_seconds`, `not_finished` | `sweep-dry.json` |
| Sweep: duration, each run's summary line, rows deleted per table and step, budget or gap stops | `sweep.json`, `sweep.time` |
| Sweep batches: each `--apply` run's p50, p99 and longest per step, and any cancelled statement | `batch_seconds`, `cancelled` in each `sweep*.json` |
| Locks and waits during the sweep: the longest transaction, every wait and blocker | `sweep-locks.txt` |
| Build durations S1, S1b, S2b, S3, S4 | `*.build-time` |
| Rows and sizes before and after the sweep | the queries below |
| Proof queries, second dry run | step 5.4 |
| Each comparison's summary line and report, both layers | `both` |
| Each fingerprint's tables, rows and seconds, and its `scope` (builds, lists); a table that reached the statement timeout | `*.fingerprint.json`, `fp`'s output |
| The 404 variants per route in each snapshot (a count and the first 5 examples) | `allowedNon2xx` in `<label>/snapshot.json` |
| The coverage statement (below) | this page |
| The answers that are N/A or empty in S1 (the coverage list) | step 3 |
| Production's build durations on the load days against the 7 days before | the build-trend lines |

**The coverage statement**, copied into the results file: "Every endpoint" means every route
and every value of its parameters, answered and compared field by field over HTTP (the first 3
pages of each paged list, with its paging metadata), plus every row the API can read, compared
by count and hash (the tables of `api_tables.txt` and schema `site`; of the build tables the
served build, its 30-day rank history and its network lists). The API reads nothing else and its
code is the same in every snapshot, so the deeper pages are covered by construction.

**Rows and sizes**, before (after step 2) and after (after step 5). Rows are what matter: a
delete frees space for reuse, it does not return it to the disk.

```sql
SELECT 'product_ips' AS t, count(*) FROM product_ips
UNION ALL SELECT 'ip_enrichment', count(*) FROM ip_enrichment
UNION ALL SELECT 'ip_addresses', count(*) FROM ip_addresses;
SELECT relname, n_live_tup, n_dead_tup, pg_total_relation_size(relid) AS bytes, last_autovacuum
FROM pg_stat_user_tables
WHERE relname IN ('product_ips', 'ip_enrichment', 'ip_addresses', 'pool_ips', 'scope_ips')
ORDER BY relname;
SELECT pg_database_size(current_database()) AS database_bytes;
```

## 6. Who reads it

The operator sends the results file's summary to the architect: the PASS/STOP line, the table
of section 5 and each comparison's summary line. Full snapshots stay on the server. The
architect rules PASS or STOP and writes the owner's summary in plain words.

## 7. Pass and fail

**PASS** needs all of these:

1. S1 = S1b, S1 = S2, S1 = S2b, S1 = S3, S2 = S3 and S1 = S4 in both layers: every `compare`
   exits 0, apart from the volatile fields and paths, with no `--allow-asof-change`; every
   snapshot's and every fingerprint's as-of is T, and every snapshot used the same routes file
   and `--max-pages 3 --allow-status 404`.
2. No non-2xx answer in any snapshot except a 404 that S1 has too (same variants, so no 404
   appeared or disappeared); never a 5xx. S1's 404s are listed in the results file.
3. The sweep deleted rows from `product_ips` (and from `ip_enrichment` by E1 when the dataset
   has two releases), all with `last_seen` before the cutoff, and raised no invariant alert.
4. The proof queries hold, and the second dry run shows 0 for every table.
5. No sweep batch waited on a lock for more than its `lock_timeout`, and no build ran during
   the sweep.
6. The migration and the down step ran without a refusal or a retry beyond their own rules, and
   v24 builds after the down step.
7. Production's builds stayed within 10% of the 7 days before while the load ran.

**STOP** on any other result: any difference, a 5xx or any non-2xx but S1's 404s, a 404 that
appears or disappears, an as-of that is not T, an invariant alert, a second dry run
above 0, a refused step. Nothing is retried "to see if it passes". The difference goes to the
architect with its report; a fix goes through a card, and the rehearsal runs again from the
step the fix touches (from step 0 when it touches the data).

## 8. The go/no-go checklist for production

Each gate needs the one before it.

1. **Staging passes** (section 7), and the architect has ruled PASS on the results file.
2. **Production gets v25 with the sweep OFF.** `server-setup.sh production --ref <v25>
   --migrate-only` in the pre-approved one-build-skip gap (orchestrator stopped, no
   calculation running), then the full setup, then the orchestrator started and the next build
   checked. Never in the same deploy as another migration. The site check and the key-set check
   as for any release (`docs/release-checklist.md`). `ip_retention.enabled` stays off.
3. **Dry-run counts for a few days.** `atlas db ip-retention --dry-run` once a day, in an
   HH:30–HH:55 gap (it is refused outside one), its cutoff, rows per table (with the walk's) and
   `statement_seconds` logged and shown to the owner with this rehearsal's summary. A
   `not_finished` entry `cancelled` means the scan does not fit in one gap: report it before the
   sweep is switched on.
4. **The sweep ON**, with the owner's go: the setting `ip_retention.enabled`.
5. **The first real run watched:** database sessions and locks, the API's error rate, the next
   builds' durations, the job's summary line and `job_runs` row; then the proof queries.
   Rollback of the sweep: the setting off. Rollback of v25: the down step, then the v24 release
   (`docs/release-checklist.md`, "Rolling back over a migration").
