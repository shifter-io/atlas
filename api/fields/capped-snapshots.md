### Capped snapshots

A window records every list's full row count in `windows[*].breakdown_entries`;
totals such as `pool.unique_ips`, `countries` and `asns` are counted from every row.
The lists the site reads whole, the country, region, city, ASN and City × ASN rows
and `pool.asns_breakdown` (`asns[]`), are read from the build's network lists (see
"Payload v4 (network summaries)"). No endpoint serves the published snapshot or a summary of it (`/v1/snapshot` is gone);
the per-page answers below carry what pages need from it.

`countryLatencyRanks[kind][range][country_code]` is calculated by the site API from
the selected snapshot product's `breakdowns.country` p50, with one vote per measured
provider and proxy category. Peers must have the same cohort, reporting period and
country; missing/invalid latency or zero-success rows are excluded.
`rank` is 1 plus the number of peers with a strictly lower p50 (ties share a rank),
`peers` counts valid comparisons including self, and `p50` preserves the country
percentile. Missing values are null and listed in `na`. Coverage evidence shows
this country rank beneath each available local latency; its tooltip gives the
country p50 and peer count. City/ASN percentiles are never averaged for ranking.

`tileRanks[kind][range]` is calculated once per build (`build/ranks.go`); pages serve
the cached values and do no database work. Peers are the measured products of the same category, cohort and reporting
period. A rank is `{rank, peers}`: `rank` is 1 plus the
number of peers strictly better (ties share a rank, SQL `RANK()`), `peers` counts the
valid values including self, and a missing value has `rank` null.
- `tileRanks` ranks the window's `pool.unique_ips`, `countries`, `regions`, `cities`
  and `asns` (higher is better, counted when above zero) and the headline latency p50
  (lower is better, counted when not negative) as `uniqueIps`, `countries`, `regions`,
  `cities`, `asns` and `latency`.

The framework's every-request scoring (atlas branch `score-from-all-requests`) keeps
`schema_version` 2 and adds fields; the API reads both shapes. A window's
`metrics` with `time_slots` is every-request: `success_rate` is time-weighted
(mean of slot rates), `request_success_rate` is successes ÷ requests,
`latency_ms` is the latency of normal requests (pulses, concurrency 25),
`latency_under_load_ms` the latency under load (the daily tests, census and
load runs; null with `under_load.reason`). `pool.shares_basis` marks per-IP
shares (`geo_accuracy`, `datacenter_asn_share`); products carry `pricing`
(`lowest_per_gb`, `entry_per_gb`, `effective_from`, `valid_until`, `sources`).
The window `latency` block (load reference, per-country normal and under-load
latency), `tests` (requests per test kind), `time_slots`,
`coverage_slots.down` and the light-load breakdown percentiles are read for
the window statistics and are not served raw. `latency.countries[]`
has one entry per requested country and target (`target`); the page shows the
`generic_http` ones. Time slots are lcm(pulse interval, 5 min): 30 minutes in
production, 10 in staging. `latency.regions[]` lists per runner region its
load wave's `reference` and the daily `chosen[]` picks (older snapshots also
`factors`, the load factor that scaled pulses before LATENCY-LABELS-1). `latency.countries[]` carries `region` (older
payloads: `target`, filtered to `generic_http`). `census_overlap` (pulses and
load waves clean vs during a census of the same network), `metrics.latency_reason`
and `time_slots.skipped_during_census` pass through for the network page.
`time_slots.cut_at_start` (WINDOW-EDGE-SLOT-1, 0 or 1) counts the slot cut by the
window start, which does not vote on `success_rate` (its requests still count in
`completed` and `request_success_rate`); the API does not read it.

The generated English copy (tagline, verdict, strengths, weaknesses, the products'
`priceLabel` and the standing note) is no longer served: removed on 2026-11-13
(prose). A score alone in its kind still has `standing {rank: 1, peers: 1}`
(the framework itself leaves it unranked). Test input: `api/fixtures/measured/snapshot-every-request.json`
(`api/scripts/every-request-fixture.mjs`).

