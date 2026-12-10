# siteapi

A Go service that returns every piece of data the Atlas website needs from the
`proxy_reviews` Postgres database. The website lives in its own repository and reads
nothing else: it fetches the dataset once per static build (`/v1/dataset` redirects
to the build's dataset file, a static file named by its hash; a long-lived site
process revalidates it every few seconds with `If-None-Match`), and its pages reach
`/v1/version`, `/v1/events` and the per-page
answers (`/v1/rankings`, `/v1/networks…`, `/v1/countries…`) through a same-origin
passthrough. Open pages poll `/v1/version` to update in place when the data changes.
`api/fixtures/` holds test input only.

- Its main output is the website's `Dataset` type (`src/lib/types.ts` in the website
  repository); `internal/model` is that contract in Go.
- Missing data is explicit. Every field is always present. A value the API does not
  have is JSON `null`, and every entity carries an `na` array listing the paths of its
  missing fields. `/v1/coverage` reports every gap with a reason code and the table
  or column that would fill it (`source`); the page answers added from Phase 3 give each path
  a reason code beside it (`naReason`, `naReasons`: api/answers/README.md, "Missing
  data"). `api/FIELDS.md` maps every field to its source. Each of its sections is one file
  in `api/fields/`, in the order of `api/fields/order.txt`: to edit a section, edit its file;
  a new section is a new file and its line there. Never edit the combined file
  `api/FIELDS.md`: `scripts/api_fields.py --write` writes it from those files, and CI fails
  a hand edit (`api/fields/README.md`).
- `api/CHANGES.md` lists every served field added, changed or removed, by contract date.
  To add a line, add a file in the folder `api/changes/<contract date>/`
  (`<issue number>-<short name>.md`); never edit the combined file `api/CHANGES.md`:
  `scripts/api_changes.py --write` writes it from those files, and CI fails a hand edit
  (`api/changes/README.md`).
- There are no demo networks. Every network comes from the framework (its published
  snapshot and provider list) or from a catalog row in `site.providers`. Rows an earlier
  build loaded as `is_demo = true` (the four design networks) are never read; `seed-demo`
  and `unseed-demo` are gone.
- Every response is precomputed and precompressed in memory, except the dataset,
  which is a precompressed file on disk (`--files-dir`). Requests never touch the
  database (except an uncommon `/v1/events` filter, see below).

Module: `github.com/shifter-io/atlas/api`, Go 1.27.4.

## Commands

All commands find the database the same way: `DATABASE_URL`, else
`--database-file <toml>` (a `[postgres]` section like `.secrets/database.toml`),
else `.secrets/database.toml` in the repository root: the working directory or its
nearest parent that holds the framework tree `src/atlas/`. The file must be a
regular file owned by the user that runs the command, mode 600. A database host that is
not this machine must use TLS: without `sslmode` it gets `sslmode=require`, and
`disable`, `allow` or `prefer` is an error (in `DATABASE_URL` and `PGSSLMODE` too);
`sslrootcert` names a CA file for `verify-ca` or `verify-full`.

```sh
cd api && go build -o /tmp/siteapi ./cmd/siteapi && cd ..   # always build from the current checkout

/tmp/siteapi migrate                        # create/upgrade the "site" schema
/tmp/siteapi serve --listen 127.0.0.1:8090  # the cached API (read-only DB sessions)
/tmp/siteapi dump --out dataset.json        # write /v1/dataset to a file (an offline website build)
/tmp/siteapi dump --endpoint /v1/coverage --out coverage.json --pretty
/tmp/siteapi explain --database-file .secrets/database.toml --out /tmp/explain   # time every API statement
/tmp/siteapi bench --base-url http://127.0.0.1:8090 --out /tmp/bench             # time every page's requests
/tmp/siteapi bench --base-url http://127.0.0.1:8090 --out /tmp/bench --gaps ../docs/api-web-map-gaps.json  # and check every map gap
/tmp/siteapi cdn-purge --cdn-purge-url <url> --cdn-key-file <file>           # purge the CDN's data answers once (exit 0 or 1)
/tmp/siteapi routes --json > routes.json      # every GET route, its parameters and their values (docs/endpoint-snapshot.md)
```

Never run a prebuilt or older binary (`api/bin/` is ignored by git and nothing
rebuilds it): build from the current checkout first. An old binary serves only the routes it was built
with (other paths answer 404) and writes its own migration checksums. `/healthz`
`revision` and the `siteapi starting` log line name the commit it was built from.

| Flag / env | Default | Used by |
|---|---|---|
| `--listen`, `SITEAPI_LISTEN` | `127.0.0.1:8090` | serve |
| `--database-file`, `SITEAPI_DATABASE_FILE`; `DATABASE_URL` wins | `.secrets/database.toml` in the repository root | all |
| `--interval` | `10s` | serve: change-detection poll |
| `--data-period` | `1h` | serve: data update schedule (must divide 24h); data answers are cached until the published snapshot's next period (see Caching) |
| `--cache-floor` | `30s` | serve: data answer TTL while the next update is unknown or overdue |
| `--row-cache` | `512` | serve: MiB of network list rows kept in memory; a rebuild fills it before it serves, each list's smallest part first (Caching: the warm step) |
| `--uncached-limit` | half the processors (`GOMAXPROCS`), at least 1 | serve: answers computed on request at once; a request that gets no slot within 100 ms answers 503 `busy` (Caching: the guard on uncached work) |
| `--db-requests` | `2` | serve: database connections for reads made for a request (the events fallback); the refresh's reads never wait for them, and one that gets none within 100 ms answers 503 `busy`. The pool holds 8 more (Caching: the guard on uncached work) |
| `--per-client-rate` | `5` | serve: answers computed on request (those `--uncached-limit` bounds) one visitor may start a second; past its budget a request answers 429 `rate_limited`. `0` is off (Caching: the per-visitor budget) |
| `--per-client-burst` | `20` | serve: with `--per-client-rate`, how many such answers one visitor may start at once |
| `--client-header` | `X-Atlas-Client-Ip` | serve: the header Caddy names the visitor's address in, read only on requests from `--trusted-proxies`; empty: none is read |
| `--trusted-proxies` | `127.0.0.1,::1` | serve: comma-separated addresses and ranges (CIDR) whose `--client-header` is read; a request from them without it has no per-visitor budget |
| `--mem-trace` | none | serve: a directory for a memory trace: the RSS every 200 ms (`rss.tsv`), each rebuild phase's start and the previous one's peak in the log (`memory phase`), and Go's heap profile at the peak (`heap.pprof`) (Caching: Memory) |
| `--pprof` | none | serve: a loopback address (`127.0.0.1:6060`) serving Go's profiles (`/debug/pprof/`); any other address is refused |
| `--admin-listen`, `SITEAPI_ADMIN_LISTEN` | none | serve: a loopback address (`127.0.0.1:8190`) serving only `GET /healthz` with the full report (see `/healthz` below); any other address is refused |
| `--hold-file`, `SITEAPI_HOLD_FILE` | none | serve: while this file exists, the public `/healthz` answers 503 `held` instead of 200 (a 503 of its own is kept), so the proxy's health check sends the process no traffic; the admin `/healthz` and every other route are unchanged. The deploy creates it before it starts a colour and removes it once the colour's checks pass (the deploy runbook, The switch); a file that cannot be checked does not hold |
| `GOMEMLIMIT` | 90% of the unit's `MemoryMax` | serve: Go's soft memory limit; unset, it is read from the process's cgroup (`memory.max`), so the GC works harder before the kernel would kill (Caching: Memory) |
| `--cdn-ttl`, `SITEAPI_CDN_TTL` | `0` (off) | serve: with a CDN in front, how long it keeps a data answer (`1h`; at least `1s`); browsers keep it 60 s and it carries `CDN-Tag` (Caching: Cache lifetime) |
| `--cdn-tag`, `SITEAPI_CDN_TAG` | `atlas-data` | serve: with `--cdn-ttl`, the data answers' `CDN-Tag`, the tag a CDN purge names (1 to 64 letters, digits, `.`, `_`, `-`); cdn-purge: the tag it purges |
| `--cdn-purge-url`, `SITEAPI_CDN_PURGE_URL` | none | serve, cdn-purge: the CDN's purge endpoint for the pull zone (https; plain http only to a loopback host). With `--cdn-key-file`, every full rebuild purges `--cdn-tag` before `/v1/version` names it (Caching: CDN purge) |
| `--cdn-key-file`, `SITEAPI_CDN_KEY_FILE` | none | serve, cdn-purge: a private file (no access for group or others, mode 600) holding only the CDN's API key, sent in the `AccessKey` header; the key is never logged, printed or shown in `/healthz`. Goes with `--cdn-purge-url` |
| `--files-dir`, `SITEAPI_FILES_DIR` | `/var/lib/atlas-api/files` | serve: where the dataset file is written and served from (created if missing; in production inside the unit's only writable path) |
| `--endpoint`, `--pretty` | `/v1/dataset` | dump |
| `--out` | (required) | dump: the output file; explain, bench: the output directory |
| `--base-url` | (required) | bench: the running siteapi |
| `--admin-url` | none | bench: its admin listener (`serve --admin-listen`), where the build timings are read; without it they are 0 |
| `--warm`, `--concurrency`, `--budgets` | `200`, `8`, none | bench: warm requests per request, workers, a budgets file |

### Timing the API's statements: `siteapi explain`

`siteapi explain --out <dir>` runs every SQL statement shape the API runs against the
database with `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`, in one REPEATABLE READ read-only
transaction. Run it as the API's read-only role: a role that can write (a superuser, or
one with `INSERT`, `UPDATE`, `DELETE` or `TRUNCATE` on a `public` or `site` table) is
refused. The statements are the registry `store.Statements()`, built from the same SQL the
call sites run: the poll (site layout, fingerprint), the full rebuild in `LoadLists`
(site tables, framework tables, snapshot head, network list counts), the v4 network-list
row and label reads of a row-cache miss, and the events reads (the load's window and
notable reads, `LoadEvents`, and the `/v1/events` database fallback for the default,
product, groups, events and since filters), then each page answer's own statements
(`store.RegisterStatement`, `api/answers/`). The API reads no build before v4, so
there is no statement shape for one.

The arguments come from the current build: the network list with the most rows (and its
network's provider for the product filter), its largest dimension's rows, the label ids
of those rows and of its city and ASN rows, and the oldest of the 2,000 newest events
(the notable read's cursor and the since filter). The largest place, country and a
city in it are reported with them.

- `explain.json`: the parameters, then per statement its registry name, call site, SQL,
  planning and execution time, rows, shared buffers hit and read, and the top plan nodes
  (the root and its children); `skipped` or `error` when it did not run.
- `explain.md`: the timed statements slowest first; every one over 100 ms is flagged, and
  every one over 3 s (10% of the API's 30 s `statement_timeout`) is flagged as such; then
  the skipped and failed ones.

A statement that fails runs in a savepoint and is reported; the others still run.

### Timing every page's requests: `siteapi bench`

`siteapi bench --base-url <url> [--admin-url <url>] --out <dir> [--warm 200] [--concurrency 8] [--budgets <file>] [--gaps <file>]`
measures a running siteapi from the outside, the way the website calls it. It reads
`/healthz` (the version's age; with `--admin-url`, the admin `/healthz`'s load, assemble, render and total times),
`/v1/version` (the revision) and `/v1/networks` and `/v1/countries` (the real slugs, kinds
and a country code for the list search), then expands every page's request list.

The pages are `bench.Specs` (`internal/bench/pages.go`), the "After section 11" column of
`docs/api-web-map.md` section 10: each page's existing routes, plus the `Samples` of every
registered answer (`api/answers/`) whose path the page draws (`/v1/home`, `/v1/targets`,
`/v1/meta`, `/v1/overlap`, `/v1/events/stats`, `/v1/networks/{slug}/...`). The network
page is one page per network and kind. A sample's `{slug}` segment (by its `Route`) is set
to the page's network, its `kind=` to the page's kind, and a sample with `range=` is
requested once per range of the page; a sample no page draws goes to the page "other
registered answers". The same specs are what PAGE-LATENCY-1's CI test expands, so the two
never disagree. The dataset file is not requested: no page needs it after section 11.

Every distinct request is sent once cold (in order, on one keep-alive connection, after
`/v1/version`: the first request since the current version appeared, unless someone else
asked first, hence the version's age in the report), once with `Accept-Encoding: identity`
for its size, then `--warm` times over `--concurrency` workers, each with its own
keep-alive transport, with `Accept-Encoding: br`. It records the status, the identity and
encoded bytes, the cold time and the warm p50, p95, p99 (nearest rank) and max, each time
including reading the whole body. A page's figures are the sums over its requests.

Budgets (ms) are the staging budgets (`bench.StagingBudgets`, PAGE-LATENCY-1's targets over
loopback) plus 20 ms of network time per request. They are the strict targets: the bench
measures them on the staging siteapi (#716) and the final report gives each endpoint's pass
or fail against them (#720); CI checks only a guard 5 times looser (see "Tests"):

| Class | Requests | Cold | p99 |
|---|---|---|---|
| `answer` | a precomputed answer (every other route) | 22 | 22 |
| `events` | `/v1/events` | 22 | 22 |
| `search` | `/v1/search?q=` | 25 | 25 |
| `list` | a long-list page (`/v1/networks/{slug}/places` and `/coverage`, `/v1/countries/{cc}/cities` and `/regions`, `/v1/places/...`): cold is its first render | 70 | 22 |
| `list-search` | the same with `q=` | 70 | 70 |

A page's p99 sum may be 10 ms plus 20 ms per request. A `--budgets` JSON file is laid over
the defaults; a class or request it names replaces that budget whole, and a 0 (or missing)
limit is not checked:

```json
{"classes": {"answer": {"coldMs": 30, "p99Ms": 25}},
 "requests": {"/v1/events?limit=200": {"coldMs": 40, "p99Ms": 30}},
 "pageMs": 10, "pageRequestMs": 20}
```

- `bench.json`: the run (base URL, revision, whether the version changed during the run),
  the build timings, every page and every request with its budget and why it failed.
- `bench.md`: the build timings, every request or page over its budget, the pages slowest
  first, then every request.

Both are written to `<dir>` (created mode 700), mode 600. The command exits 1 when a
request or page is over its budget or a request does not answer 200 (a 404 or 500 fails),
0 otherwise.

#### Every map gap, pass or fail: `--gaps`

`siteapi bench ... --gaps docs/api-web-map-gaps.json` also checks every gap of
`docs/api-web-map.md`, after the bench (its requests would otherwise warm the list pages the
bench times cold). The manifest has one entry per gap ID of the map's "Gaps summary"
lists (`tests/test_api_web_map_gaps.py` keeps it in step with the map): its `page` (section),
its `class` and how it is closed:

- `api`: the work item (`work`, `W1` to `W12`) and its `issue`, and `checks`, each a `request`
  template over `{slug}`, `{kind}`, `{range}` and `{cc}` and the `paths` its answer must have;
- `website`, `owner`: the section 12 row and its recommendation, as the `reason`;
- `withdrawn`: the section 13 line that withdrew it, as the `reason`.

A check's request is expanded as the bench expands page requests: `{slug}` for every network
(with `{kind}`, every kind of it), `{kind}` alone for every kind once, `{range}` for each range,
`{cc}` for the first country of `/v1/countries`. Every request is sent once. A path uses dots
for keys, `[]` for every element of a list and `*` for every key of an object (but `na`, `naReason` and `naReasons`), such
as `networks[].cells.*.engines.*.scores.success.status`. It passes in an answer when it reaches
a value at least once (a list element or key without it is skipped, an empty list reaches
nothing) and every null it reaches is explained: listed in the `na` of an object around it
(by its path from that object, list positions and `[<id>]` keys compared as `[]`), or null by
contract, which the path marks with a trailing `?`. A path that reaches nothing passes when
every place it stops is an empty list or object listed in such an `na` (such as `profiles`
without catalog profiles, or a network's `reviews` before its first review); otherwise it is
`missing`, naming the first unlisted empty list. `match` gives a regexp every value at a
path must match (a number as its JSON text), such as `^residential$` for a `kind=` filter.

A gap passes when every path passes in every answer of its checks; it fails with the first
failing request of each path and why (`missing`, `missing (empty at <path>, not listed in na)`, `null at <path>, not listed in na`, a value
that does not match, or a request that does not answer 200). `gaps.json` and `gaps.md` are
written beside `bench.json` and `bench.md`: the counts, then every gap with its verdict and
evidence; `website`, `owner` and `withdrawn` gaps are listed with their reason and no verdict.
The command also exits 1 when a gap fails. An issue whose PR names a field differently from
the manifest updates its entries in the same PR.

### Where the site schema comes from

The `site` schema is created and upgraded only by `siteapi migrate`, from the
migrations embedded in the binary (`internal/store/migrations`). In production run it
with the new binary, as a role that may create tables in the database (the framework's
owner role), before starting `serve`; it is idempotent and takes an advisory lock.
Catalog rows are then written with SQL (`api/scripts/*.sql`, see "Site schema").

`serve` and `dump` need only the framework's schema. The site schema is read through the
catalog (`pg_class`/`pg_attribute`): a site table is read only when it and every column
the API selects exist (a column of a later migration is read as null instead, listed as
`missing columns ... (read as null)`). A missing schema, table or column is served as no rows, logged
once (`site tables missing; serving them empty`, again only when the set changes) and
listed in `/healthz` `siteGaps`; the status stays `ok`. Creating the schema under a
running server is picked up by the next fingerprint poll. Applied migration checksums
are checked by `migrate`, not by `serve`.

## Endpoints

All `GET` (and `HEAD`), JSON, `Access-Control-Allow-Origin: *` on every answer, errors included.

Every 4xx and 5xx body is `{"error": {"code": ..., "params": {...}}}` (TYPED-ERRORS-1), `no-store`:
a code of the `error` set in [CODES.md](CODES.md) and its parameters, never a sentence, so a site
in any language writes its own message. For example `?range=99d` answers 400
`{"error": {"code": "invalid_parameter", "params": {"name": "range", "value": "99d", "allowed": ["24h", "7d", "30d"]}}}`.
The codes: `not_found` (`path`: an unknown route, network, country, place or file, 404),
`method_not_allowed` (`method`, 405), `unknown_parameter` (`name`), `invalid_parameter` (`name`,
`value`, and `allowed` or `format`: `country`, `event_id`, `positive_integer`, `iso_time`, `slug`,
`kind`, `text`), `out_of_range` (`name`, `value`, `min`, `max`: `limit`, `page`), `too_long` (`name`,
`max`: `q`, a place `key`), `unknown_cursor` (`name`, `value`), `conflicting_parameters` (`names`),
all 400; `unavailable` (`reason`: `payload_before_v4`, `cache_not_built`, `dataset_file_missing`,
`events_query_failed`, 503), `busy` (503 with `Retry-After: 1`: an answer computed on request while
the server computes as many as it may, Caching: the guard on uncached work), `rate_limited` (429
with `Retry-After` in seconds: an answer computed on request from a visitor past its budget,
Caching: the per-visitor budget) and `internal_error`
(500, the cause in the log). A path parameter is
named as in its route (`slug`, `cc`, `dimension`, `key`).

Every request is checked before any work (SEC-PARAMS-1, `server/params.go`): every route answers
a query parameter it does not take with 400 `unknown_parameter`, the routes without parameters
(`/v1/dataset`, `/v1/files/...`, `/v1/version`, `/v1/coverage`, `/v1/coverage/{slug}`, `/healthz`
and the others) included, so made-up parameters never become cached copies of one answer. A path,
parameter name or value with a control character (U+0000 to U+001F, U+007F) or invalid UTF-8, or a
query that does not parse (a bad `%` escape, a `;`), answers 400 `invalid_parameter` with format
`text` (`name` is the parameter, or `path` or `query`). A path that is not clean (a `.` or `..`
segment, `//`, a trailing `/`) answers 404. Every answer carries `X-Content-Type-Options: nosniff`.

Every request has one canonical form (`server/params.go`, `canonical`), so each answer has exactly
one URL and a cache keyed on the URL keeps one copy of it: each path segment escaped as Go's
`url.PathEscape` does (letters, digits and `-._~$&+:=@` as they are, every other byte `%XX` in
capitals, so `/v1/files/...` and never `/v1/%66iles/...`), and the query's parameters sorted by
name, each given once, encoded as Go's `url.Values.Encode` does (`a=1&b=x+y`, a space as `+`,
`:` and `,` as `%3A` and `%2C`; no empty pair, no bare `?`). A request in another form answers
`308 Permanent Redirect` to its canonical form, before any work: an empty body, `Location`
relative (`./../../v1/files/<name>` for `/v1/%66iles/<name>`, so it also resolves under a proxy's path prefix),
`Cache-Control: no-store` (a cache whose key does not tell parameter orders or escapes apart
holds the canonical URL under the same key, so a stored redirect would be answered for the
canonical URL too) and `Access-Control-Allow-Origin: *`. Browsers and `fetch` follow it;
a client saves the hop by sending the canonical form (for example
`/v1/rankings?kind=residential&range=7d`, not `?range=7d&kind=residential`). A parameter given
twice has no canonical form: 400 `too_many_values` (`max` 1).

| Path | Body |
|---|---|
| `/v1/dataset` | `302 Found` to the current dataset file, `Location: files/dataset-<sha256>.json` (relative, so it also resolves under a proxy's path prefix), `public, max-age=5, s-maxage=5`. Browsers and `fetch` follow it; `If-None-Match` travels with the redirect and the file answers `304`. |
| `/v1/files/dataset-<sha256>.json` | The data the site's pages use, so a download regenerates them: the `Dataset` (types.ts) plus `snapshot` and `na` (see FIELDS.md, "Additions"), `pages`, the body of every page answer the site draws by its request, the country answers included (FIELDS.md, "Page answers in the dataset file"), and `lists`: of every network list (country, region, city, ASN and City × ASN) its first page as compact arrays, its exact `total` and its page count; every further page, search and cross-network list is read from the API (DATASET-SIZE-2; FIELDS.md, "The dataset file of a v4 build"). At 18 networks × 249 countries it is about 9.2 MB, gzip 0.5 MB (at most 15 MB, `TestTheRunADatasetFileIsSmallAndQuickToWrite`). The raw snapshot product (`measurement`) and the place ranks (`placeRanks`), which no page uses, are not in it (DATASET-SIZE-1). It is a static file on disk with its `.gz` and `.br` (see "The dataset file"), named by the SHA-256 of its bytes and cached for good (`public, max-age=31536000, immutable`). Every answer of it (GET and HEAD, each coding, and a `304`) carries `Content-Disposition: attachment; filename="shifter-atlas-dataset.json"`, so a link from the website (cross-origin, where the HTML `download` attribute is ignored) downloads it instead of opening the JSON in a tab; the `304` carries it too, so a revalidating CDN updates its stored copy (DATASET-DOWNLOAD-1). The current file and, for 10 minutes after it was replaced, the one before are served as they are (a client may hold the old redirect for 5 s or race a replacement); any other `dataset-<sha256>.json` name answers an uncached `302` to the current file, so a download or a build never gets a 404 because the data changed. Other names are 404. Not an answer: a download (the whole dataset) read in one piece. The website's old `/api/site/*` passthrough did not forward the redirect. |
| `/v1/events?product=&network=&kind=&event=&country=&target=&q=&proxyKind=&since=&after=&before=&limit=` | `{events, cursor, updatedAt, more}`: the test events in the live tape row's shape (#993): `kind` the group, `event` the code, the live tape's `values`, `targets`, `providerSlug` and `providerName`, no stored data (`limit` 1-500, default 100; `since` an exclusive ISO time; `kind=` takes groups, census, pulse, incident or audit, `event=` codes; `q` matches network names and slugs, codes, country and target), and an id cursor: `after=<event_id>` gives the rows past it oldest first, `before=<event_id>` the rows below it newest first (400 `unknown_cursor` for an id that names no event; not with `after`: 400 `conflicting_parameters`); `more` tells rows beyond the page (older ones on a newest-first page). Without a cursor, `kind` or `event` the pick is prioritized (routine rows never push the others off the page). See [answers/events.md](answers/events.md). |
| `/v1/search?q=` | `{query, total, items: [{type, id, name}]}`: the networks of the 30-day residential ranking and the card targets that match every word of `q`, best first. `type` is `network` or `target` (the `search_item_type` codes, `api/CODES.md`); `id` is the network's slug or the target id; `name` is the network's name and null for a target (the website writes its own words). Ranked like the website's palette (`pi-palette.tsx`) on the network's name, its slug and the target id's words (`amazon_pdp` matches `amazon`): the name at its start 120, further along 90 less its position, a word start 55, a dropped-letter name match spanning under twice the word 18, plus 6 for a network and 2 for a target; no cap. An empty `q` gives the ranking's first 5 networks. The website's palette is its own (`search.json.ts`); `/v1/search-index` was removed (SEARCH-NEUTRAL-1, #981) and answers 404. |
| `/v1/coverage` | The N/A report index: summary counts (`summary`: `providers`, `providersBySource`, `naFields`, `naFieldsBySource`, `snapshotPublished`; api/FIELDS.md), dataset-level gaps, per-target/scope/profile gaps (each named by its `id`), record counts, a per-field index of which providers lack it (`fields.<path>`: `providers`, `reason`, `source`), and one entry (`id`, `name`, `source`, `naCount`) per provider. Each gap is `{path, reason, source}`: `reason` a code of the `na_reason` set (api/answers/README.md, "Missing data"), `source` the `na_source` code of what would fill it (a `site.*` table or column, `public.targets`, `snapshot` for the framework's published calculation) or null (api/CODES.md). |
| `/v1/coverage/{slug}` | One provider's gaps grouped by section, each `{path, reason, source}` as in `/v1/coverage`. |
| `/v1/networks` | The overview: one row per network (`slug`, `name`, `kind`, `kinds`, `rank`, `score`, `uniqueIps` (the headline group's distinct IPs), `countries`, `latencyP50`, `successRate`), in rank order. |
| `/v1/networks/{slug}?kind=` | One network and category (default its headline one), summed over all its product groups: `productGroups`, `requestedCountries`, `days` (the 30d window per UTC day: requests, successes, success rate, `ipsSum`, `uniqueIps`) and per range the totals (`requests`, `successes`, `successRate`, `ipsSum`, `uniqueIps`, `latencyP50/P90/P99`), the top 50 `countries` and the full length of each place list (`lists`). Distinct IPs and latency cannot be added up: they are the group's own when the network has one product group in that category, else null. It is also the network page's answer (it replaces `/v1/providers/{slug}`): `profile` (the provider's presentation, score and that category's measured blocks, without the geo and ASN lists, the place ranks, the histories and the raw snapshot product), `stats` (`windowStats` per range without its histories); on a browser target's entry of `profile.targets`, `scores` (`success`, `challenge`, `block`, each `{score, rank, rankedOf, status}`: a 1-10 score, the rank among the `rankedOf` ranked networks (M), and `status` `ranked` (a tie is a shared first place, 10), `not_enough_data` or `too_few_networks`; null for a snapshot without them) and `engines.<engine>.scores`, and on `profile` the network's `browserOverall.<engine>.success` (`{score, rank, rankedOf, status, targets, weights}`, not written when the snapshot has none; FIELDS.md, "Browser scores") and the network's newest published `reviews`, `communityRuns`, `changelog` and `tape` rows (at most 20 each, with their full counts in `records`). 404 for an unknown network or category. |
| `/v1/networks/{slug}/chart?kind=&range=` | That category's histories for one range (default `30d`): `success`, `availability`, `latency` (p50/p90/p99), `pool` (distinct IPs) and outage `bands` (`from`, `to`, `severity` code, `country` ISO code), as `windowStats` draws them (5-minute points for 24h, days otherwise; `t` in minutes before the build; no text labels). For `all`, the every-group fleet series (success, light-load latency, distinct IPs per bucket; no availability or bands, which are per product). |
| `/v1/networks/all` | Every network together, in the same shape (`slug` and `kind` `all`, `name` null with `not_applicable`, plus `networks`): requests, successes and place lists over every product group; `uniqueIps` (each exit IP once, however many networks or requested countries saw it, per range and per day) and the light-load latency percentiles from the snapshot's every-group `fleet` entry (cohort `*`, atlas `fleet_totals`); null when the snapshot has none, never a sum. Its `ipsSum` totals are null. `/v1/networks/all/places` pages its place lists like a network's. The slug `all` is reserved: a network named `all` would hide it. |
| `/v1/rankings?range=&kind=` | Every network in its final list order for one range (default `30d`), or with `kind` (`residential`, `datacenter`, `mobile`, `isp`) only that kind's networks with that kind's product group: `position`, `rank`, `peers` and `standing` (within its kind, "#1 of 1" for a scored network alone in it), `score`, `grade`, `previousRank`, the sub-score `breakdown` (profile `balanced`), the range's window figures, the list prices and trial, trust signals, the 8-target bill and its rank `valueRankAllTargets` (within the kind), a 26-point `trend` with `trendT`, and `browserOverall`; the answer adds `targets`, `weights`, `profiles`, `fleet` and the `cost` summary. Measured networks by their score for that range, highest first; unscored ones after, by name. Every field: `FIELDS.md`. |
| `/v1/changelog?range=` | Every network's changes in one range (default `30d`), newest first, in the website's `ChangeRecord` shape (`changelog-data.ts`): `generatedAt`, `runId`, `weekSeconds`, `entries[]` (incidents from the outages, performance, pool, coverage and authenticity moves, list price changes and the `site.changelog` rows, each title and detail a fixed sentence template with its values) and `movers[]` (networks whose 30d balanced rank differs from its previous rank, with the id of the entry that explains it). At most 300 entries and 176 KB of them, the oldest cut first. `/v1/networks/{slug}` `changelog[]` is the same entries of that network (30d). Sources, thresholds and every template: `api/answers/changelog.md`. |
| `/v1/networks/{slug}/places?kind=&dimension=&range=&q=&country=&page=` | One page (50 rows) of that network's `country`, `region`, `city` or `asn` list (default `country`, `30d`), most IPs first, with `total` and `pages`. `q` keeps rows whose code, region, city or ASN name or `AS<number>` contain every word (no country names: a country is its code); `country=XX` keeps that country's rows. |
| `/v1/countries` | Every country any network was seen in (30d), by its code: networks and `ipsSum`. |
| `/v1/countries/{cc}` | That country's row of every network and category per range, with `ipsSumRank` and `latencyRank` among the networks of the same category, and the city count per range. |
| `/v1/countries/{cc}/cities?range=&q=&page=` | One page of that country's cities across networks (each row names its network and category). |
| `/v1/countries/{cc}/regions?range=&q=&page=` | A v4 build only: one page of that country's regions across networks, as `/cities`. |
| `/v1/networks/{slug}/coverage?kind=&range=&q=&country=&page=` | A v4 build only: one page (50 rows) of the network's City × ASN rows with IPs, most IPs first, with `total`, `pages`, `columns` (the names of the row positions) and, with `q` or `country`, `totals` (FIELDS.md, "Payload v4 list answers"). |
| `/v1/places/region/{key}?range=` and `/v1/places/city/{key}?range=` | A v4 build only: every network's row in that region or city, ranked among the networks of the same kind; 404 for an unknown key. |
| `/v1/version` | `{revision, builtAt, contract}`: what open pages poll (through the website's passthrough) to learn that the data changed. `revision` is the hex SHA-256 of the dataset file (its ETag without quotes, and the hash in its name), so it changes exactly when a new dataset file is written (see "The dataset file"; a rebuild with identical bytes keeps it) and a build from a `siteapi dump` file can compute it from the bytes. `contract` is the date of the last breaking change (`build.Contract`, as `/v1/codes`; `api/CHANGES.md`). `public, max-age=5, s-maxage=5`; answer `If-None-Match` with `304`. |
| `/v1/codes` | Every code the API sends, in one catalog: each set, the fields that hold it, each code's parameters (type and unit) and one English sentence for documentation only; `contract` and `currency`. `api/answers/codes.md`; the same list with the conventions every answer follows is `api/CODES.md`. |
| `/v1/methodology/<methodologyId>.json` | The rules a published methodology id stands for: the bytes whose SHA-256 is the id, so `sha256sum` of the body prints the id (see "Methodology files" below). `application/json`, `public, max-age=31536000, immutable`, ETag the id. An id the API holds no rules for answers 404 `not_found`; any query parameter 400 `unknown_parameter`. `/v1/meta` and the dataset file's `snapshot.methodologyUrl` name the current one. |
| Page answers added from Phase 3 | See `api/answers/`: each one's route, query and body in `api/answers/<name>.md`. |
| `/healthz` | `no-store`, `nosniff`; any query parameter answers 400 `unknown_parameter`. Public: only `status`, `version`, `builtAt`, `revision` (the git revision the binary was built from, null outside a checkout) and `reason`, with the statuses below (200 `ok` or `degraded`, 503 `starting` or `unavailable`, and 503 `held` instead of a 200 while `--hold-file` exists); nothing else, so no error text, fingerprint, timings or cache state reaches the internet (SEC-HEALTH-1). The full report below is served only on the admin listener (`serve --admin-listen`, loopback only), which serves `GET /healthz` and nothing else; the deploy, the server alerts and the scale driver read it there. Full report: `status` (`ok`, `degraded` after a failed rebuild or while `unserved` is not empty, `starting`, `unavailable` while the current build is older than payload v4), version, build timings, fingerprint, `lastError`, `lastErrorAt`, `reason`, cache sizes, `unserved`, `unservedMore`, `siteGaps`, `coldLists`, `binary`, `failedFingerprint`, `failedError`, `failedAt`, `retryAt`, `busy` (the requests answered 503 `busy` since the process started), `limited` (the requests answered 429 `rate_limited` since then) and, only with a CDN purge configured, `cdn`. `fingerprint` is the serving version's source fingerprint as an object (`build_id`, `build_created_at`, `max_event_id`, `site_revision`, `site_updated_at`, `site_tables`, `framework_products`, `framework_targets_digest`; null before the first build). `reason` is null unless nothing serves because the current build is older than payload v4: then it is the code `payload_before_v4`, `/healthz` answers 503 like every data route (each with the error `unavailable` and that `reason`), and the answers of an earlier v4 build are no longer served; `serve` starts anyway, and the next v4 build serves again. `unserved` lists, after every build, each page that does not answer 200 among `/v1/networks`, `/v1/countries`, `/v1/rankings`, `/v1/networks/all` and, for every product group of the published snapshot, its network's `/v1/networks/{slug}`, `/chart` and `/places` (with and without `?kind=`); a product whose provider has no network is listed too, unless a catalog row hides it (`listed = false`). Each entry is `{path, code, status, product}`: the page's path (null for a product without a network), a code of the `unserved` set (`build_failed`: its answer was left out of the build; `not_found`: it answers 404; `no_network_page`: the product has no network; `not_served`: another status), the status it answers (null when it could not be asked) and the published product it belongs to (null for an index page or an answer's sample). At most 50 entries; `unservedMore` counts the rest. The same list is logged as a warning (`published products without their network pages`), with the build errors of the answers left out. `siteGaps` lists the site tables (or columns) the database lacks and that are served empty (see "Where the site schema comes from"); informational, it does not degrade the status. `coldLists` is the network list dimensions the last build's warm step left out of the row cache (`count`, `rows`, and the `largest` as `list`, `dimension`, `rows`; null when none; see Caching: the warm step); informational, it does not degrade the status. `binary` is the git `revision`, `time` and `modified` flag the running siteapi was built from (null when built outside a checkout); `serve` logs it at start. `failedFingerprint` is the build id of the last build that failed (null when none failed), `failedError` its error and `failedAt` when; `retryAt` is when the same fingerprint is built again, null for a refused build, which is not retried (see Caching: change detection). While they are set the status is `degraded` and the older version keeps serving; they clear after a build succeeds or once the serving version answers the fingerprint again. `cdn` is `{lastPurgeAt, lastError}`: when the last CDN purge after a rebuild ended (null before one) and its error (null when the CDN confirmed it); an error makes the status `degraded` until a purge succeeds (Caching: CDN purge). It never holds the key. |

Every answer is at most 200 KB (`build.MaxAnswerBytes`): `TestEveryAnswerFitsTheCap` renders the QA-1
build as payload v4 (`internal/testscale`: 21 framework providers, 18 networks each one summary over 40
requested countries, the framework targets and 559 test events) and fails when any answer or page is larger. It has no
exemptions: the dataset is not an answer but the file `/v1/dataset` redirects to. That file must stay at most
12 MiB, gzip at most 2 MiB, at the QA-1 scale (about 10.8 MB, gzip 0.6 MB, with 2,000 City × ASN rows per network
and range; the test logs its identity, gzip and brotli sizes). The bound was raised from 12 MiB to 13 MiB on
2026-11-12 for the success scores (#898) and is back at 12 MiB since #900 removed the success-rate % fields
(2026-11-14). It holds each list's first page only, so real
networks' longer lists do not make it larger. `/v1/overview`, `/v1/providers`, `/v1/providers/{slug}` and `/v1/snapshot` are gone:
`/v1/rankings`, `/v1/networks/{slug}` and `/v1/networks/{slug}/chart` answer what a page needs. A place row adds the requests of every network list that saw the place and keeps the latency
p50 of the row with the most successes; `ipsSum` adds each list's distinct IPs, so an IP seen by two
networks counts twice (an upper bound, not a distinct count). Lists are read whole from the network
lists. Network, country and coverage answers are computed and compressed once per build;
a long-list page is cut from a precomputed list on first request and kept in a 1,024-entry LRU per version.

The API reads only payload v4 builds (`internal/store/parts.go`, below). The
framework (atlas `calculated/parts.py`, contract K1) keeps a build's head in
`calculated_snapshots.payload` and its product groups in `calculated_snapshot_parts`;
the API reads the head and never the product rows. A current build before v4 (one
`calculated_snapshots.payload` row, or a head with `schema_version` below 4 or without
`networks`) fails the load with `store.ErrBeforeV4` before its payload, product parts or
lists are read. The API then serves nothing: every data route answers 503 and
`/healthz` gives the reason `payload_before_v4` (see
`/healthz` above) until a v4 build is current. The website reads v4 dataset files only.

The long lists are typed rows (`internal/store/lists.go`): from calculated schema v9
(contract K2), the shared `calculated_list_rows` (by `list_id`). One query per set of
ids filters `list_id = ANY($1) AND dimension = ANY($2)` on the stored dimension code, by
the primary key, and the rows' JSON is written in Go. Lists are deleted, never dropped,
so a read's snapshot keeps seeing the rows of the build it read.

A payload v4 build (contract K9: `schema_version` 4 and the head's `networks`, one
summary per provider and proxy kind over all its product groups) is read from two
things only (`internal/store/network.go`): its head without the `parts` count, every
`overlap` row and the per-cohort `fleet` rows (it keeps the every-group `*` entries and
the per-kind `*:<kind>` ones, `/v1/overlap`'s `market.distinctIps`),
and the network lists its windows name (contract
K10, `store.NetLists`: each list's row counts, held between rebuilds like the group
lists, which a v4 read drops; the rows stay in the database). That head is
`calculated_snapshots.api_head`, which the framework stores when it publishes a build
(calculated v14, atlas `calculated/api_head.sql`), read as it is stored; for a
build published before v14 the API builds the same head from the stored one with that
SQL projection (`networkHeadSQL`), 250 ms on the 7-day staging data. No product part and no group list is read. Each network is then given to the
build as one product group (`cohort` `network`, `id` `<provider>:<kind>:network`),
so every answer is made by the build's product-group code. Each window gets from its list its `breakdowns.country` and
`pool.countries_breakdown` (every country), `breakdowns.city_asn` (every City × ASN
row), `pool.asns_breakdown` (the 50 ASNs with most IPs) and
`breakdown_entries`; the snapshot's overlap rows are made from its `overlap.peers`; a network with one
requested country gets it as `criteria.country`. The build serves its place,
country and Coverage lists from the compact rows (`build/placelists.go`).

`source` is `"measured"` on providers, tape rows, changelog, reviews and community
runs. On targets it is `"measured"` for framework targets and `"catalog"` for
editorial ones.

### Methodology files

A snapshot's `methodologyId` (`/v1/meta` `snapshot.methodologyId`, the dataset file's
`snapshot.methodologyId`) is the framework's `policy.load()` digest of the methodology file
it was calculated with (`configs/methodology.toml`; `src/atlas/calculated/policy.py`):

1. read the TOML file; a file with `extends = "<other>.toml"` (staging's) is that file's
   settings with its own merged over them, table by table (`policy.read`);
2. drop the `[events]` table (the live tape's detection thresholds, which change no score);
3. write the rest as JSON with `json.dumps(rules, sort_keys=True, separators=(",", ":"),
   allow_nan=False)`: keys sorted, no spaces, every non-ASCII character escaped as `\uXXXX`,
   numbers as Python writes them (`30`, `0.15`, `1e-05`);
4. the id is the lowercase hex SHA-256 of those UTF-8 bytes.

`GET /v1/methodology/<methodologyId>.json` serves exactly those bytes (METHODOLOGY-FILE-1,
#1179). The calculator stores each id's rules in `public.methodologies` (one row per distinct
id, never deleted, so every id ever published is there); the API rebuilds the bytes from that
row (`internal/pyjson`, Python's encoding in Go) and serves a file only when its SHA-256 is
the id. A row it cannot give back byte for byte (a float the database prints in another form,
such as one written as `1e+16`) has no file. `snapshot.methodologyUrl` is then null with
`na` reason `methodology_file_unknown`; it is null too while nothing is published. The API
role needs `SELECT` on `public.methodologies` (`dbserver/api_tables.txt`): without it every
build serves no file and `/healthz` `siteGaps` says so.

Check a file against its id, then compute the id of a methodology file yourself:

```sh
curl -s https://<api origin>/v1/methodology/<methodologyId>.json | sha256sum
```

```python
import hashlib, json, tomllib

rules = tomllib.load(open("configs/methodology.toml", "rb"))  # a file without `extends`
rules.pop("events", None)
body = json.dumps(rules, sort_keys=True, separators=(",", ":"), allow_nan=False)
print(hashlib.sha256(body.encode()).hexdigest())  # the methodologyId
```

`tests/test_methodology_file.py` holds this recipe to `policy.load()`.

## Caching

- **Versions.** A build reads everything in one `REPEATABLE READ, READ ONLY`
  transaction (`store.Load`), assembles every response (`build.Build`), then renders
  each one to immutable bytes. The snapshot head and the network list counts are read
  as the framework stored them (`calculated_snapshots.api_head`, written at
  publication, and `calculated_lists.entries`), so neither read grows with the build. Each body is stored three ways: identity, gzip
  (level 9) and brotli (quality 11, or quality 10 with a 16 MB window above 512 KB),
  the brotli window no larger than the body, and at most 8 bodies (`server.RenderWorkers`:
  the CPUs, at most 8) at once (see Memory).
  The new version is swapped in through an atomic pointer. Requests only look up
  bytes.
- **Headers.** `ETag` is a strong sha256 of the identity body. Each coding has its
  own tag (`"<sha>"`, `"<sha>-gz"`, `"<sha>-br"`), because the bytes differ. The
  headers also carry `Vary: Accept-Encoding`, `Content-Length`,
  `X-Content-Type-Options: nosniff`, and `X-Site-Version`. `If-None-Match` uses the
  weak comparison and matches any coding's tag (or `*`), returning `304` with no
  body (a data answer while its update is late excepted: see Cache lifetime).
- **Cache lifetime.** Data answers (search, coverage and every page answer, `304`s
  included) are cached by browsers and the CDN until the next data update:
  `Cache-Control: public, max-age=N, s-maxage=N` and `Expires`, where N is the whole
  seconds until the update after the published snapshot is due. That is the end of the
  snapshot cutoff's (`as_of`) period on the UTC grid of `--data-period` (default `1h`,
  which must divide 24 h: a cutoff of 13:00 or 13:05 means the next update is due at
  14:00). While no snapshot is published, or once that time has passed and the new
  snapshot has not been loaded yet (the update is late), N is `--cache-floor` (default
  30 s), so the new snapshot shows within about 30 s plus the 10 s change detection.
  While the update is late, a data answer never answers `304`: a request whose
  `If-None-Match` names its current ETag gets the full `200` (same body and ETag) with
  that short lifetime (CDN-REVALIDATE-1, `server.setDataCache`). A CDN tier that
  revalidates its copy keeps the copy's own lifetime on a `304`, whatever the `304`'s
  `max-age` (Bunny's second tier did, keeping the hour's long lifetime until 10 to 35
  minutes after the new snapshot was published); a `200` replaces the copy, so the new
  snapshot reaches every edge within about 30 s. The cost is a full answer (about 16 KB
  for `/v1/home`) instead of a `304` for each revalidation in that window. Before the
  update is due, and before the first snapshot (every copy already has the floor's
  lifetime), `If-None-Match` answers `304` as above.
  The CDN's copy never outlives the update; a browser that got its copy from the CDN
  late in that copy's life can keep it up to N more unless the CDN sends `Age`.
  Not everything in a data answer comes from the snapshot: the network answers' tape
  and changelog are built from test events and site rows, and catalog edits change
  names and texts. A catalog edit rebuilds the cache at once, but cached copies of the
  data answers show it only after they expire, at most at the next update. A new test
  event refreshes only `/v1/events` (see Change detection): the network answers'
  tapes keep the events of the last full build until the next one, the dataset
  file's those of the build that last wrote it.
  `/v1/version` and the `/v1/dataset` redirect stay `public, max-age=5, s-maxage=5`, so
  open pages notice every data change within seconds and always get the current
  dataset file; the live tape follows events through `/v1/events`.
  `/v1/events` (the live tape) is `public, max-age=15, s-maxage=15`; the dataset file
  is `public, max-age=31536000, immutable` (its name changes with its bytes);
  `/healthz` and errors are `no-store`.
  With a CDN configured (`--cdn-ttl`, for example `1h`), data answers (the same
  classes, `304`s included) instead send `Cache-Control: public, max-age=60,
  s-maxage=<ttl in seconds>`, `Expires` 60 s ahead and `CDN-Tag: <--cdn-tag>`
  (default `atlas-data`): the CDN keeps them for the whole TTL whatever the data
  schedule, browsers for a minute, and a new build reaches readers through a purge of
  that tag rather than through expiry (so their `304`s stay while the update is late); every other class keeps the lifetime above, and
  without `--cdn-ttl` every header is as above. With or without a CDN, the routes that
  take no parameter (`/v1/version`, `/v1/dataset`, the dataset file, `/v1/coverage` and
  `/v1/coverage/{slug}`) answer `400` to any query string (SEC-PARAMS-1, see
  "Endpoints"), so a made-up parameter cannot make a CDN that keeps one copy per query
  string fetch a fresh copy from the API; and every request is redirected to its one
  canonical form first (`?&` to the bare path, reordered or differently escaped
  parameters and paths to the canonical spelling, see "Endpoints"), so other spellings
  of one URL never become copies of its answer either.
- **CDN purge.** With `--cdn-purge-url` and `--cdn-key-file`, a full rebuild that
  replaces a serving build (not an events-only refresh, not the first build after a
  start) switches the data answers at once, then `POST`s `{"CacheTag": "<--cdn-tag>"}`
  to the purge URL with the key in the `AccessKey` header (a redirect is not followed).
  Until the CDN answers 2xx, plus 2 s, `/v1/version` and the `/v1/dataset` redirect keep
  naming the previous build, so the website, which re-reads every answer once per new
  revision, never does so while the CDN still holds the old answers. Then they name the
  new build. A purge that fails is tried 3 times within 60 s (each try at most 20 s,
  started 20 s apart); then the new build is announced anyway, one
  `CDN purge failed; announcing the new version anyway` line is logged and the admin
  `/healthz` `cdn.lastError` holds the error (the status `degraded`) until a purge
  succeeds. Serving never waits on the CDN; the next change check does (at most 62 s).
  `siteapi cdn-purge` sends one purge with the same flags and exits 0 when the CDN
  confirmed it, 1 otherwise; a deploy runs it after its proxy switch
  (the deploy runbook).
- **Change detection.** Every 10 s one cheap query reads a fingerprint:
  - `current_calculation.build_id` and that build's `created_at`
  - `max(test_events.event_id)`
  - `site.revision`, which statement triggers on every site table bump, so deletes
    count too
  - the max `updated_at` across the site tables the API reads
  - which of those site tables exist (so a `siteapi migrate` is noticed)
  - the framework product count
  - a digest of `public.targets`

  A full rebuild only happens when the fingerprint's data part (everything but
  `max(test_events.event_id)`) changed. When only the newest event id changed, the
  events alone are read (one read-only transaction, the same 2,000 + 500 + 500 rows as a
  full read) and a new version is swapped in that shares every other rendered answer
  with the serving one: the dataset file, the network and page answers, search and
  coverage are not read, built, rendered or compressed again, and `/v1/events` (its
  default query pre-rendered) answers from the new events. A full rebuild re-renders
  every answer but keeps the serving version's precompressed body wherever the new
  bytes are identical (same SHA-256 and bytes, same `Cache-Control` and status), so
  only changed bodies are compressed again; the dataset file is written only when its
  marker changed (see "The dataset file"). Refreshes are single-flight: one at a
  time, and waiters re-check rather than rebuild. The previous version keeps serving
  during a refresh. A failed one keeps it serving, is logged, and shows in the admin `/healthz`
  (`status: degraded`, `lastError`, `failedFingerprint`, `retryAt`). The server remembers
  the fingerprint of the last failed build and does not build it again at every poll
  (`api/internal/server/retry.go`): a **refused** build, whose inputs fail the same way
  every time (an answer above the 204,800-byte cap, a content check of the build that
  fails, a build older than payload v4, or one of `/v1/networks` and the 24h, 7d and 30d
  home, rankings, targets and overlap answers missing or carrying another `generatedAt`
  than the build's: every range serves one build, API-SNAPSHOT-CONSISTENCY-1,
  `server.ConsistencyRequests`), is not retried while the fingerprint's data part
  is unchanged (`retryAt` null). Any other error (the database unreachable, a timeout) is
  retried at the next poll, then after a wait that doubles from one poll interval (1, 2,
  4 and so on) up to 30 min. A new fingerprint (a new build, a catalog change) is built
  at once and starts over; so does a restart (`serve`'s first build always runs).
  Each refresh's database reads (fingerprint, load, events) have 2 min
  (`server.ReadTimeout`); the build after the load has no deadline.
- **Shutdown.** On SIGTERM, `serve` stops taking requests (open ones get up to
  10 s), and a rebuild in progress stops within seconds: the load's reads, the
  assembly (between its steps and its networks), the rendering and the dataset file
  write all check the shutdown, and the stopped rebuild is discarded (its `.tmp`
  files removed, nothing renamed into place, no failure recorded). `serve` waits at
  most 5 s for it before closing the database pool and exiting.
- **Search.** `/v1/search` normalises the query (lowercase, collapsed whitespace),
  scores it against the in-memory index, and keeps the rendered response in a
  bounded LRU of 1,024 entries. The LRU is per version, so a rebuild cannot serve
  stale results.
- **The guard on uncached work** (SEC-COST-1, `server/uncached.go`). Most answers are
  bodies a version holds or an LRU kept, and are served without waiting. The others
  are computed per request: a list page past the first or with `q=` or `country=`, a
  place page, a `/v1/search`, an events answer that is not in the events LRU, a
  registered answer cut on request. Every new parameter value is a new computation
  that no cache answers, so at most `--uncached-limit` of them (half the processors
  by default, so the others serve the cached answers: on 4 processors flooded by 64
  clients, two per processor let cached answers wait 89 ms at p99, half of them 1 ms)
  run at once; a request that gets no slot within 100 ms answers 503 `busy`
  with `Retry-After: 1` and `no-store`, and the admin `/healthz` counts it in `busy`.
  A request that waited takes the body another request added meanwhile. The events
  fallback's database reads (the reads made for requests) use at most `--db-requests`
  connections (default 2), each waiting 100 ms at most, and the pool
  (`store.OpenReadOnlyFor`) holds the refresh's reads beside them: the load's
  transaction, its 6 network list reads and one request's list read (they read one at
  a time), so the refresh never waits for a connection. With the default the pool
  holds 10 connections, half the API role's `CONNECTION LIMIT` (20), so a restart's
  old and new processes fit. A place key that no network list of its range and
  dimension holds answers 404 from the place keys the build gathers, without reading a
  row (`build.Pages.Place`). `TestFloodKeepsCachedAnswersFast` floods a production week
  with 64 clients on 4 processors and checks that cached answers keep a p99 under 50 ms
  and that a forced refresh finishes.
- **The per-visitor budget** (SEC-RATE-1, `server/perclient.go`). The guard above
  bounds what runs at once, so one visitor could still take all of it. Each visitor
  has a token bucket of `--per-client-burst` answers computed on request (default 20)
  that refills at `--per-client-rate` a second (default 5); past it a request answers
  429 `rate_limited` with `Retry-After` (whole seconds until the next token, at least
  1) and `no-store`, and the admin `/healthz` counts it in `limited`. Cached answers
  and the page check after a build spend nothing. The buckets are an LRU of at most
  100,000 visitors; a new one drops the visitor seen longest ago. The visitor is the
  address in `--client-header` on a request from `--trusted-proxies` (Caddy on the
  loopback), else the request's own address; an IPv6 visitor stands for its /64. Caddy
  names the visitor from the CDN's `X-Forwarded-For` only on requests from the CDN's
  edge servers (its configuration and the daily edge list: `scripts/server-setup/`). A
  request from a trusted proxy without a usable address (`unknown`, a check on the
  loopback, `siteapi bench`) has no per-visitor budget; the guard above still bounds it.
- **Events.** The newest 2,000 events are held in memory, and past them the newest
  500 non-routine events (so a burst of hourly estimate releases never evicts a
  pulse down or an incident), and up to 500 late events: rows with an id above the
  window's smallest but stamped older than it (every writer stamps an event with the time
  it happened, TAPE-TIME-1: a test's own finish, an outage's start or end), so an `after`
  poll sees them. The default query is pre-rendered. Other filters are
  answered from memory when the window provably contains the whole answer:
  - `limit` matches and one more (which tells `more`) were found, below the
    `before` row when one is given (the window must hold that row),
  - or the table has no more rows,
  - or `since` is newer than the window's oldest event;
  - or `after` is at least the window's smallest event id minus one, and every late
    event is held;
  - and for a prioritized filter (no `kind`, `event`, `since` or cursor), also
    the newest half-`limit` non-routine matches were found (or all of them are held).

  Otherwise a single read-only query runs. Either way the rendered response is kept
  in a 256-entry LRU for that version (a new event starts a new one). No cursor
  passes an id that may still have a smaller one behind it: the bound of the reads
  whose every running transaction has ended (`answers/events.md`, "Settled rows").
  While the window holds ids above it, each refresh reads the events again.
- **Network lists** (contracts K10, K11; read for a payload v4 build; API-MEM-1).
  `store.NetLists` holds only each network window's list id and row count per
  dimension, reading the counts only of list ids it does not hold, from
  `calculated_lists.entries` (the rows per breakdown name, which the framework writes
  with the rows and which is NOT NULL since calculated v9): one row a list by the
  primary key, whatever the lists' length, not a count of their rows. A dimension's rows
  are read from `calculated_list_rows` (by list id, in position order, in a read-only
  transaction of their own) when the build, a page or a search needs them, as 28-byte rows (IPs, completed, successes, p50, the IP rank and peers and indexes into place
  and ASN names shared by every list; at most 40 MB per million rows,
  `TestNetListsMemory`), and the rows read last stay in a row cache of `--row-cache`
  MiB (default 512; least recently used first out). Most-IPs-first order, every-word search and totals run over those
  rows, so answers are as before. A list keeps its rows while its build is retained
  (contract K2 deletes lists, never changes them), so a page of the build being served
  during a rebuild reads its own rows; a read that finds fewer rows than the list had
  at its load fails, and the page answers 500. A full rebuild reads every row of its
  lists, so its load reads each dimension of each list once, over 6 read-only
  transactions at a time (`store.NetReadConns`; the pool has more connections for
  the load and requests, see the guard on uncached work), largest first (lists of fewer than 50,000 rows in all are
  read in the load's transaction), and the load and the build take their rows
  from that set (`store.SnapshotRow.NetRows`), dropped with the load's inputs. On the
  7-day staging data (54 lists, 4.85M rows) that is about 9 s, where one read at a
  time through the row cache took 69 s: each connection carries about 4 MB/s, and
  the build read 173 dimensions (1.5M rows) again once they had left the cache
  (SITEAPI-REBUILD-1, `TestTheBuildReadsTheRowsItsLoadRead`).
- **The warm step** (COVERAGE-SEARCH-1). A `q=` search (a network's coverage, place
  and country lists) needs every row of its list; read from the database at request
  time, the first search after a build took 380 to 1,071 ms on staging. So once a
  build is assembled and rendered, before its version is swapped in, the rebuild puts
  the rows its load read (`store.NetRowSet.Warm`: every dimension is searchable) in
  the row cache while `--row-cache` holds them, and logs `row cache warmed` with the
  dimensions, rows and bytes. The cache takes the load's rows, no copy, and holds at
  most its limit. A dimension left out is cold: its first search reads it from the
  database, and that misses the 50 ms budget however small the list, as a read's
  round trips cost more than its rows (ROW-CACHE-1: Proxy-cheap's first `q=`
  searches took 58 to 76 ms). So the warm step puts each list's smallest dimension
  first, the smallest lists first, then the other dimensions, the smallest first: a
  list is left wholly cold only when its smallest dimension does not fit
  (`TestRowCacheWarmsEveryListsSmallestPartFirst`). The dimensions left out are
  logged as a warning (`row cache too small`, each as `list/dimension:rows`) and
  counted in `/healthz` `coldLists` (with their rows and the largest of them;
  `TestHealthNamesTheColdLists`). The default is sized from production: the two real
  days on `proxy_reviews` have 265 dimensions, 311 MB of rows. 256 MiB left 177 of
  them (1.77M rows) cold, the smallest networks' among them; 512 MiB holds them all,
  the first search took 2 ms, and the siteapi's peak memory was 2.18 GB, within
  `TestPeakRSS`'s 3 GB. `testscale.Week` (54 lists, 3.79M rows, 91 MB) is all warm
  under the default (`TestPageLatency`).
- **A broad search** (COVERAGE-SEARCH-2). A search's work grows with the rows it
  matches: Proxy-cheap's `q=us` on the two-day real data took 74 ms on its first
  request with 8 bench workers, far below a cold read's 380 ms: its list was warm,
  the search slow. So a search looks up each place and
  ASN name's words once, not once per row (`store.matcher`), counts the distinct
  countries, cities and ASNs by name index, sums the IPs in stored order, and of
  the rows it matched keeps only the page's and those before it, most IPs first,
  by one number a row (IPs and position, `NetRows.TopByIps`). A search matching all 150,000 rows of a list went from
  174 ms to 11 ms (`BenchmarkBroadCoverageSearch`, IPs not in stored order, 4 CPUs);
  its first search after a build answers within the staging budget, 50 ms
  (`TestFirstCoverageSearchAfterABuild`).
- **Memory** (SITEAPI-MEM-1). Production's unit allows the siteapi 7 GB (`MemoryMax=7G`); at
  the 7-day volume a build, first or rebuild, peaks at most 3 GB, the rebuild while the
  serving version stays in memory, leaving room for 30 days of data and growth. Unless
  `GOMEMLIMIT` is set, `serve` sets Go's soft limit to 90% of the unit's `memory.max` (6.3 GB
  of 7 GB). On the 7-day staging data (54 lists, 4.73M rows,
  32 CPUs) the first build peaked at 3.96 GB and a rebuild that compresses every answer
  again, the previous version serving, at 5.96 GB, when every answer was compressed by a
  goroutine of its own: each brotli encoder at quality 11 holds 8 bytes per position of
  its 4 MB window (32 MB) whatever the body's size, 3.2 GB of the heap at the peak. With
  the window fitted to the body and at most 8 bodies at once, the first build peaks at
  0.90 GB and the rebuild at 1.25 GB, and under `MemoryMax=3G` at 0.95 and 1.26 GB; the
  largest parts left are the list reads (0.5 GB) and the assembly (0.4 GB). On
  `testscale.Week` (3.8M rows, 4 CPUs): 2.29 and 2.88 GB before, 1.17 and 1.32 GB after. `TestPeakRSS` (`internal/build/rss_db_test.go`)
  measures it in a child process, the serve path's phases sampled every 200 ms
  (`internal/memtrace`), and fails either build above 3 GB; CI runs it in its own
  process. `serve --mem-trace DIR` takes the same measurement on a real database.
- **The dataset file** (contract K4). `/v1/dataset` redirects to a file in
  `--files-dir`, written with its `.gz` and `.br` only when its marker changed: the
  published build's `created_at`, the site tables' newest `updated_at`,
  `site.revision` (which also counts deletes), and the framework product count and
  targets digest (the dataset's targets and providers' products come from them). A
  rebuild for anything else (a new event) keeps the file, and so the `/v1/version`
  revision. The marker is part of the fingerprint, so it is checked every poll. The
  file is never held whole in memory: its JSON is written one provider at a time
  (`build.WriteDataset`, byte for byte what encoding the whole `Dataset` gives; a v4
  build's `lists` one list's first page at a time, from the pages the build keeps,
  so no list row is read), then compressed from disk (gzip level 6, brotli quality 5
  with a 4 MB window, in parallel; at 18 networks × 249 countries the whole write
  takes about 0.3 s, at most 2 s). Each file is written as a `.tmp` (mode 0644), fsynced and renamed. A
  replaced file is still served for 10 minutes after its replacement, then deleted
  (checked every poll). `dataset.meta.json` records the marker, the code that wrote
  the file (the binary's git revision) and the files, so a restart reuses a file whose
  marker and code match (after checking its three sizes); a new binary, or one built
  from a modified tree or without git information, writes the file again, so a deploy
  that changes the dataset's encoding takes effect at once. A restart also removes
  what an interrupted write left, so run one `serve` per files directory. A failed
  write fails the whole refresh: every answer stays at the serving version (so
  `/v1/version` always names the served file) until a write succeeds, and `/healthz`
  shows it like a failed rebuild. `TestWritingTheDatasetFileHasBoundedMemory` builds
  a small synthetic shape with QA-1's per-network content (240 exit countries per
  window) and repeats its providers to at least 90 MB, a stand-in for 18 networks x
  249 countries, which the synthetic generator cannot build within a test machine's
  memory: encoding its JSON adds at most 32 MB of heap (holding the file would take
  all of it), and the whole write adds at most 160 MB (most of it brotli's state).
  `TestWritingAV4DatasetFileHasBoundedMemory` does the same for a v4 file: QA-1's v4
  build with its lists repeated (as more networks) to at least 90 MB of rows, within
  the same two bounds; it logs the seconds per MB of the JSON write and of each coding.
- **Measured (Apple Silicon, localhost).** `BenchmarkCachedDataset` measures serving
  the dataset file through the handler (not measured since the file moved to disk).
  Over loopback HTTP with
  keep-alive and brotli bodies, p50 is about 0.15-0.2 ms and p99 about 0.5-0.7 ms
  for the dataset, rankings, a network, search and events (`TestServeFromDatabase`
  asserts p99 < 2 ms; CI runs it alone, see `AGENTS.md`). A full rebuild with the measured snapshot published took
  about 1 s, mostly brotli on the 1.9 MB dataset, before the dataset became a file
  written only on a new marker.

## Database: the `site` schema

`siteapi migrate` applies the embedded `internal/store/migrations/NNNN_*.sql` in
one transaction under an advisory lock and records `site.schema_versions(version,
name, checksum)`. An applied migration whose checksum no longer matches the embedded
file is refused. Write a new migration instead of editing one, as the framework does;
`TestAppliedMigrationsAreNeverEdited` fails when an embedded file's checksum changes.
`serve` and `dump` do not check checksums: they read whatever site tables and
columns exist (see "Where the site schema comes from"); a column a later migration added
(0004's and 0005's, `laterColumn` in `internal/store/load_lists.go`) is read as null on a database
without it, and its table's other columns are served. One exception: `0001_site_schema.sql` changed twice in its header comment
only (the Go module path, 2026-10-24 and 2026-10-27), so its two earlier checksums
(`commentOnlyEdits` in `migrate.go`) are accepted as the same schema, and `migrate`
rewrites them to the current one (`rechecked` in its output).

| Table | Holds |
|---|---|
| `site.datasets` | Unused: metadata of the removed demo fixtures. Not read. |
| `site.targets` | Target presentation (label, category, pass condition, difficulty, order). Framework targets appear even without a row. Every deploy seeds every framework target's category and difficulty (`atlas db-seed --only targets`, the deploy runbook's "The target catalog"); `api/scripts/catalog-targets.sql` holds the same rows for an operator. A build is refused while a group, source or browser target the published methodology names lacks its row, category or difficulty (SEED-ON-DEPLOY-1). |
| `site.scopes` | What is tested per product kind (methodology copy). `api/scripts/catalog-scopes.sql` writes the five scopes. |
| `site.score_weights`, `site.ranking_profiles` | Default composite weights and the alternative weightings. `api/scripts/catalog-profiles.sql` writes the five ranking profiles. |
| `site.providers` | Provider presentation (slug PK, name, tagline, kinds, primary kind, measured product, hq, founded, claim, verdict, strengths, weaknesses, best_for, website, listed, sort order) plus `framework_provider` (= `public.providers.id`). Migration 0004 (PROVIDER-CODES-1) adds `hq_country` (ISO code), `hq_city` (a name; needs `hq_country`) and `use_cases` (codes of the `use_case` set only); `api/scripts/catalog-network-facts.sql` writes them for the 18 networks from `hq` and `best_for`. Since #991 the API reads neither `hq` nor `best_for` (the columns stay until a later cleanup). The score columns and `headline_overlap` were used only by the removed demo fixtures and are not read. |
| `site.provider_products` | Everything a provider sells, `measured`, url, price label, note, `framework_product` (= `public.products.name`). |
| `site.pricing`, `site.pricing_plans` | List pricing per category: billing model, $/GB entry and at scale, minimum commit, trial, cost per 1k success, average payload, cost basis, ranks, and the plans. Migration 0005 (PRICING-CODES-1) adds the trial as numbers: `trial_price` (USD paid, 0 for a free trial or a credit; ≥ 0), `trial_credit` (USD of credit, 0 for none; ≥ 0), `trial_gb` (> 0), `trial_days` (> 0; null: no time limit) and `trial_needs_card` (null: unknown). A plan's `catalog` JSON holds `audience` (`all`, `new_customers`) and `poolKinds` (`proxy_kind` codes); no column. `api/scripts/pricing-<slug>.sql` (written by `scripts/pricing_handoff.py`, which keeps the trial numbers and writes both catalog keys) fills them for the 18 networks. Since #991 a plan's `name` is the network's own plan name or null, and its catalog `pool` the network's own pool name or null (the handoff's `own_name` and `own_pool`); the API reads `trial` only for `trialKind`. |
| `site.pricing_history` | Published list rates over time (migration 0003): one row per category and `effective_from` date, $/GB entry and at scale, `source`. The price history answer (`api/answers/pricing-history.md`) reads it; `scripts/pricing-history.sql` is its template. |
| `site.trust_signals` | Trust per category: authenticity, DC ASN share, claim gap, blocklist, stickiness, leak checks, KYC, consent, `claimed_pool_size`. |
| `site.measurements` | Unused: the removed demo fixtures' measurement documents. Not read. |
| `site.reviews`, `site.community_runs`, `site.changelog`, `site.tape_events` | Records, with absolute timestamps (`posted_at`, `submitted_at`, `occurred_at`). The API turns them back into `agoSeconds`. Migration 0004 adds `site.reviews.lang` (BCP 47), `monthly_spend_min` and `monthly_spend_max` (USD, min ≤ max) and `site.community_runs.country` (ISO code). Since #991 the API reads neither `monthly_spend` nor a run's `region`, and serves `use_case` and `rejection_reason` as codes. |
| `site.revision` | Change counter bumped by triggers. |

The API reads `site.targets`, `scopes`, `score_weights`, `ranking_profiles` (the
dataset), and `providers`, `provider_products`, `pricing`, `pricing_plans`,
`trust_signals`, `reviews`, `community_runs`, `changelog` and `tape_events` (the network
pages and the dataset), and `pricing_history` (the price history answer). Every row has `is_demo`; rows with `is_demo = true` (left by the
removed `seed-demo`) are never read. Columns the site sorts, filters or joins on are
typed. There are no foreign keys into the framework schema, so neither side can block
the other's migrations. The runtime pool sets `default_transaction_read_only=on`. Only
`migrate` writes, and only to `site.*`; it never drops or truncates a framework table.
No migration drops the unused `site.datasets` and `site.measurements` or the leftover
`is_demo` rows yet.

### Making a real provider complete

A framework provider appears automatically when it has products or a published
snapshot product. Catalog rows fill what the framework does not measure:

```sql
-- Placeholders: replace every <...> with a verified value.
INSERT INTO site.providers(slug, name, framework_provider, hq, founded, claim, website, best_for)
VALUES ('<slug>', '<Display name>', '<public.providers.id>', '<City, Country>', <year>, '<claim being checked>', '<https://...>', '{"<use case>"}');
INSERT INTO site.provider_products(provider_slug, product_kind, name, measured, url, price_label, framework_product)
VALUES ('<slug>', 'residential_rotating', 'Rotating residential', true, '<https://...>', '<$X / GB>', '<public.products.name>');
INSERT INTO site.pricing(provider_slug, category, model, price_per_gb, avg_payload_kb, trial)
VALUES ('<slug>', 'residential', 'per_gb', <entry $/GB>, <KB per request>, '<trial terms>');
INSERT INTO site.trust_signals(provider_slug, category, kyc_verified, consent_disclosed, stickiness_advertised, claimed_pool_size)
VALUES ('<slug>', 'residential', <bool>, <bool>, '<TTL>', <claimed IPs>);
```

The next refresh (10 s at most) picks this up. `/v1/coverage` then lists only what
is still missing.

## Tests

```sh
cd api
go vet ./... && gofmt -l .
go test ./...                                                   # database tests skip with a message
PG_TEST_ADMIN_FILE=$PWD/../.secrets/postgres-admin.toml go test ./...   # full suite
PG_TEST_ADMIN_FILE=... go test -race ./...
go test -bench . -run XXX ./internal/server/
```

CI's `api` workflow (`.github/workflows/api.yml`) runs `gofmt` and `go vet`, and `go test` with the database tests against a PostgreSQL 17 container and the framework schema of the same checkout, as full testing after the merge: `.github/workflows/full-testing.yml` calls it on every push to `main`, nightly and on owner dispatches, and its check runs are named `api / api-changes` and `api / api` (FAST-MAIN-1, FAST-MAIN-2). It runs on no pull request and in no merge-queue test, and it is no required check: a pull request's only CI gate is `build` (`.github/workflows/build.yml`), which also builds the Go code and its tests, and a failed full-testing round reverts the merged pull request; the newest commit where every full-testing job passed becomes the `last-known-good` branch, which releases and production deploys come from ("How a change reaches main" in `AGENTS.md`). Full testing runs every package with every test. The first job, `api-changes`, and the pull-request scope (`scripts/ci/affected.py areas`: only the packages a change touches and every package importing them, CI-SPLIT-1, "What a run tests" in `AGENTS.md`) are still in the workflow, but since FAST-MAIN-2 no pull request event reaches them. The build and tests run as one job on its own fresh 32-CPU CI server with all its work in parallel. `go test -race` without the database runs nightly on `main` and on dispatches, in its own step after the normal tests (so their time and limits count only them); it reports its time and gates no merge; under the race detector every answer compresses at the fast level (brotli quality 5, `render_race.go`), as brotli's highest qualities were most of its time. `PG_TEST_REQUIRED=1` makes a missing `PG_TEST_ADMIN_FILE` fail the database tests instead of skipping them. Its tests run with `go test -json`; the job summary lists the 20 slowest tests and subtests (QA-1's included) with the test steps' time, the `api-timing` artifact keeps them 90 days in the full-testing run (`python3 scripts/ci/timing_history.py --workflow api` lists the rounds after each merge), a test over 60 s or test steps over 90 s warn, and a test of 90 s or more or test steps over 240 s fail the job (`scripts/ci/timing.py`).

Database tests create a throwaway `siteapi_test_<random>` database with the admin
credentials. They load the framework schema (`schema.sql`, `calculated/schema.sql`) from
`src/atlas/` in the repository root, so they always test the framework's current
schema, and drop the database afterwards. `proxy_reviews` is never
touched. The framework schema is calculated v10 (v9 and its memo tables). The suite covers:

- `store`:
  - migrations are idempotent and checksummed
  - a build before payload v4 (a v3 head in parts, a head of `schema_version` 4
    without `networks`, a whole v2 payload) is `store.ErrBeforeV4`, and its load
    reads neither its product parts nor any list
  - triggers bump the revision on insert and delete
  - a database without the site schema loads with every site table empty and one
    gap; `migrate` changes the fingerprint
  - a missing table or column empties only that table and is named; `is_demo` rows
    are never read
  - `siteapi explain`, through a read-only role on a v4 build: every registered
    statement runs and appears in `explain.json` and `explain.md`, and the parameters
    are the build's; a role that can write is refused
- `build`:
  - a framework-only database (no site schema, nothing published) builds an honest
    empty dataset
  - **N/A manifest** for a real provider with partial data: a minimal v2 snapshot
    is published, with catalog rows and events. Every listed path is really
    null/empty, every null is listed, and the expected gaps and values are present.
  - leftover `is_demo` rows (a network, its pricing, a target, a tape row) are not
    served
  - **measured only**: a database with the published snapshot and nothing else
    (staging before any catalog rows) gives a measured fleet basis, no value ranks
    and N/A price picks. `SITEAPI_TEST_DUMP=<file>` writes that `/v1/dataset`
    body, for an offline `SITE_API_DATASET_FILE` build of every page over it.
  - **snapshot mapping**: the committed v1 fixture as v2 with outages and
    time-based uptime lands in incidents, bands and downtime as expected, and
    `api/fixtures/measured/snapshot-every-request.json` (the framework's every-request
    shape: latency under load, list prices, per-IP shares) maps its latency
    target, pricing, copy and value ranks. Until the website moved out, these
    also compared the Go port with the site's TypeScript; that parity test went
    with it.
- `server`:
  - every answer of a v4 build (`testdb.PublishV4`): the every-request fixture and
    QA-1 as payload v4 (18 networks with every exit country, the tails and 2,000
    City × ASN rows per window) match a per-route SHA-256 golden, one file per
    answer family (`testdata/answers-v4-scale/<family>.json`, `GOLDEN_WRITE=1`
    rewrites them; `api/answers/README.md`)
  - the committed fixtures as v4 builds answer as main did before browser targets
    (`testdata/answers-v4.json`)
  - **the calculator's browser scores are served**: `api/fixtures/measured/head-v4-browser-scores.json`,
    the API head of a build the framework calculated and published
    (`tests/test_calc_network_target_scores.py` writes it with `SCORES_V4_FIXTURE_WRITE=1`),
    gives every network's ranked `scores` and `browserOverall` in `/v1/targets` and
    `/v1/networks/{slug}`
  - **the calculator's success scores are served** (SUCCESS-SCORE-API-1): the same head
    with #880's keys added (`success_scores_db_test.go`) gives the HTTP cells'
    `scores.success`, every network row's `successScore`, `market.successScore` and
    `scoreDefinitions`; an older head serves them null with a reason. The place rows'
    rule is checked against the calculator's on `api/fixtures/scores/success-score-cases.json`
    (also read by `tests/test_success_score_cases.py`)
  - headers, ETag per coding, 304 (strong, weak, other coding, `*`), HEAD, 405, 404
  - brotli and gzip bodies decode to the identity bytes
  - rebuild only on change
  - the background loop picks up changes
  - a failed rebuild keeps serving, and health reports it
  - the public `/healthz` has only `status`, `version`, `builtAt`, `revision` and `reason`;
    a database that cannot be reached shows its error only on the admin listener
  - a current build older than payload v4 (a v3 head in parts), at start or after
    a v4 build served, answers 503 on every data route and on `/healthz`, with the
    reason `payload_before_v4`; a v4 build serves again
  - single-flight
  - the search LRU (normalisation, hits, bound, reset per version)
  - events filters and validation, and the database fallback that runs only when
    needed
  - the DB-backed integration test (the v1 fixture as a v4 build): read-only pool,
    catalog rows in the network answer, change pickup, and p99 latency
  - the page latency test (`TestPageLatency`, PAGE-LATENCY-1): `testscale.Week`, a
    production week (18 networks × 249 countries, 8 browser targets and the AI group's
    3 sources on two engines with scores, 24-hour series at 5-minute points, per network
    and window 30,000 City × ASN rows, 30,000 cities and 9,000 ASNs, 2,500 events), as a
    v4 build; its full rebuild within 30 s, then every request of every page as
    `siteapi bench` expands them (`bench.Specs`, with every registered answer's
    `Samples`) over loopback with keep-alive and brotli, within `bench.CIGuard`: the
    staging budgets (`bench.StagingBudgets`) times `bench.CIGuardFactor`, 5, as a shared
    CI server's noise alone can double a 2 ms p99, so CI catches an order-of-magnitude
    regression, not noise. The strict staging budgets are measured on the staging
    siteapi by `siteapi bench` (#716) and judged in the final report (#720). First the
    cold requests, each once after 50 warm-up requests (a City × ASN list page's first
    render, its rows not read yet, staging 50 ms; list searches 50 ms; `/v1/search?q=`
    5 ms), then every page's requests 50 times to warm up and 200 times timed (p99: a
    precomputed answer, `/v1/events` and a cached list page 2 ms); one page's requests'
    p99 add up to at most 10 ms; the guard is 5 times each. A request or page over the
    guard is measured once more the same way (cold requests on paths not read yet, a
    page by timing each of its requests again) and fails only if that is over too, the
    message giving both; one over the staging budget but within the guard is a
    `STAGING-BUDGET` warning in the test output and the `api` job summary. A wrong
    status, the 30 s rebuild and the test's own 60 s never retry. CI runs it alone in
    its own process after `TestServeFromDatabase` and reports its time in the job
    summary.
  - a fresh database with one published product as a v4 build (site schema migrated by an older
    build, missing, or missing tables and a column) answers 200 on every page, logs
    the missing site tables once and lists them in `/healthz` `siteGaps`
- `jsnum`: `toFixed`, `toLocaleString` and `JSON.stringify` number formatting
  checked against node's output.

## Deploying to production

Every deploy of a new siteapi binary to the production API server is blue/green behind the
reverse proxy, so the API never goes dark: the operator's deploy runbook, kept outside the repository (the build on a
disposable server, the database steps a deploy may need, when not to deploy, the checks on the
idle colour's own ports, the graceful switch, the 60 s drain, the checks after the switch and the
rollback).
Never restart the serving siteapi in place: a fresh process answers 503 until its first build
is done. The binary is built from the `last-known-good` branch, not from the newest `main`
(an `Expedite:` change may go from its own `main` commit with the architect's approval; see
"Which commit" in `docs/release-checklist.md`).

## Rollback

From least to most drastic:

1. **Restore the database as it was before the demo networks were first seeded.** The backup from the first real
   seed is
   `<checkout>/.state/postgres/backups/20261001_163955_before_seed_demo/database.dump`.
   Its `backup.json` has the sha256 and the exact command. It was taken after
   `migrate`, so it holds an empty `site` schema. To restore it, stop anything using
   the database, then run from this repository's folder, with `<bin_dir>` taken from
   `<checkout>/.state/postgres/runtime.json`:

   ```sh
   '<bin_dir>/pg_restore' --clean --if-exists --no-owner \
     -h 127.0.0.1 -p 55432 -U proxy_reviews -d proxy_reviews \
     <checkout>/.state/postgres/backups/20261001_163955_before_seed_demo/database.dump
   ```

2. **Remove the site schema entirely.** `serve` keeps serving the framework's networks
   without it. It is owned by the API, and nothing in the
   framework references it: `DROP SCHEMA site CASCADE;`. Alternatively, restore
   `20261001_155607_before_site_api/database.dump`, the backup taken before any of
   this work, the same way.
3. **Code:** `git tag pre-site-api` (commit `0084db6`) marks the website before
   the API, when pages imported `src/data/design-demo.json` and `src/data/dataset.json`.
   The tag and the Astro website are in the old `proxy-index-api` repository, which
   removed the website afterwards; its last version there is the parent of the
   commit that removed it.
