### Measurement blocks (top level and each `productMeasurements` entry)

Catalog values come from the typed `site.pricing`, `site.pricing_plans` and
`site.trust_signals` rows (`site.measurements`, the removed fixtures' documents, is
not read).

**List prices and their evidence (#927).** `api/scripts/pricing-<slug>.sql` and
`configs/pricing/<slug>-residential.json` are written by `scripts/pricing_handoff.py` from
a pricing check (the check's file is read at run time, never committed). Each plan's
`catalog` carries `poolKinds` (the pool's kinds, `proxy_kind` codes: `["residential",
"mobile"]` for a residential and mobile pool), `poolFrom` (US dollars per GB:
the lowest rate the provider advertises for the plan's whole pool, its "from $0.75/GB";
the same number on every plan of a pool, today the lowest `unitRate` among them; only
Shifter's catalog has it, and `scripts/pricing_handoff.py` keeps it from the earlier row
when a check rewrites a plan; absent, not null, on a plan whose catalog has none),
`unitRate` (the per-GB price paid without typing a code), `originalUnitRate`,
`originalPrice`, `billing` (`payg`, `30_day`, `monthly`, `annual`), `audience` (served as the plan's `audience`), `discountSource` (`sale`,
`auto_coupon` with its `code`, `annual_billing`, `subscription`, `volume`, or null), `url`,
`source` and `checkedAt`; a code the buyer must type is the plan's `note` and is not applied.
`site.pricing_history` holds the true dates: one row per true check (`effective_from` = the
check's day, `source` = the page URL). It starts at the first true check, 2026-11-12
(#940): the rows made from the earlier catalog were deleted
(`api/scripts/pricing-history-reset-2026-11-12.sql`), so no false price change is shown.
Shifter also keeps its verified 2026-10-04 check, restated with the same rule (entry $2.00,
Lite Spark; at scale $0.75), equal to 2026-11-12. The generator keeps the committed true
checks and adds the new one. The value component reads the newest price evidence
with `period_start` ≤ the build's as-of (`window_scoring.pricing`). The two test days'
builds have as-of 2026-11-10, so the 2026-11-12 evidence keeps #847's `period_start`
2026-11-08 and `valid_until` 2027-01-01; with equal dates the newer `evidence_id` wins, and
its `source` says "observed 2026-11-12". In production, evidence is dated by its observation.
`pricing.pricePerGb` and `pricePerGbAtScale` come from the calculation snapshot when it
publishes prices (below), so they follow new evidence in the next calculation build; plans
and `pricing-history` follow the catalog load.

| Field | Measured source | N/A for measured | NaN in TS |
|---|---|---|---|
| `pool.uniqueIps24h` / `uniqueIps30d` | `day.pool.unique_ips` / `w.pool.unique_ips` | data | |
| `pool.claimedPoolSize` | `site.trust_signals.claimed_pool_size` | catalog | (null) |
| `pool.churnRate`, `recurringShare` | `w.pool.churn_rate` (the window's new IPs ÷ its unique IPs; "new" means not seen by the network in the previous 31 days: "Window statistics of a measured provider" below), `recurring_share` | data | ✱ |
| `pool.countries`, `regions`, `cities`, `asns` | `w.pool.*` | data | |
| `pool.requestsPerIp` | none | always | ✱ |
| `performance.successScoreDelta24h`, `successScoreDelta30d` *(added)* | the 24h and 30d windows' `success_overall.score − success_overall.previous_score` ("Success score deltas" below) | data: no ranked score in this build or the previous one, or a snapshot from before `previous_score` | |
| `performance.latencyDelta24h` | the 24h window's `latency_day_delta` at 1 dp, the same value as `stats.24h.latencyDeltaPct` (the day rule, its common-country comparison, else the last value kept: LATENCY-ALWAYS-1, "latencyDeltaPct" below); `latencyDelta24hAsOf` *(added)* the last UTC day it compares | data: the network never had a value (the day rule's reason, `needs_two_days` or `day_not_covered`) | ✱ |
| `performance.ttfbP50` | none | always | ✱ |
| `performance.latencyP50`/`P90`/`P99` | the latency target's (`generic_http`, product rule: the only target with a latency) headline latency: its `latency_ms`, the latency of normal requests (the pulses, concurrency 25; HEADLINE-PULSE-1, was the latency under load when the window had a daily test); older snapshots their only `latency_ms`. The latency under load is display only (`underLoadLatencyP50/P90/P99`). Null without a `generic_http` target; the window's own latency (a mix of targets) is never used | data | ✱ |
| `performance.latencyMean` *(added)* | the `mean` key (milliseconds, framework #161) of the same headline latency object as `latencyP50`, by the same rule (the mean of the same equal-weight mix of slot histograms the percentiles read). Like the percentiles it comes from the 1 ms ceiling histograms, so it can be up to about 1 ms above the mean of the raw latencies. Per-row lists and `series` latency points carry no mean | data: `latencyP50`'s cases, or a snapshot written before the mean | |
| `performance.timeoutRate` | `w.metrics.timeout_rate` | data | ✱ |
| `performance.uptimePct` | `w.metrics.uptime × 100`: uptime over the measured time (`[uptime] basis = "measured_time"`): 1 − the countries' downtime, each clipped to its measured span (its first tested run's start to its last one's end, inside the window) and, with the methodology's `country_verdicts`, to the time the country counted for the network (COUNTRY-MIN-IPS-1), ÷ the sum of those spans; null when the window has no measured time. Not 1 − `downtimeMinutes` ÷ window minutes ("uptimePct and downtimeMinutes" below) | data | ✱ |
| `performance.downtimeMinutes24h` | `day.uptime.downtime_s / day.uptime.countries / 60`, 1 dp, when `basis` is `"outage time"` (the window's whole downtime averaged over the countries tested in it, not clipped to the measured time; unchanged by the measured-time uptime, so it does not reconcile with `uptimePct`: "uptimePct and downtimeMinutes" below) | data (always for a v1 snapshot) | ✱ |
| `performance.bandwidthMb24h` | `(day.metrics.bytes_up + bytes_down) ÷ 10⁶`: the 24h window's wire traffic in MB (see "Bandwidth" below) | data: no bytes in the 24h window | ✱ |
| `performance.requests24h` | `day.metrics.completed` | data | |
| `pricing.model` | `site.pricing.model`; `"per_gb"` when the snapshot publishes prices (`costBasis` was removed on 2026-11-13, item 14; the `trial` text on 2026-11-14, #991: `site.pricing.trial` is read only for `trialKind`) | catalog (TS used `"per_gb"`) | |
| `pricing.trialPrice`, `trialCredit`, `trialGb`, `trialDays`, `trialNeedsCard` *(added, PRICING-CODES-1)* | `site.pricing.trial_price` (US dollars the buyer pays: 0 for a free trial or a credit), `trial_credit` (US dollars of credit: 0 for none), `trial_gb`, `trial_days` (null: no time limit), `trial_needs_card` (boolean; null: not known); written from the trial text by `api/scripts/pricing-<slug>.sql` (`"$5 trial includes 10GB for 3 days"` → 5, 0, 10, 3, null) | catalog (all null without a trial or without the numbers; the page answers' reasons above) | |
| `pricing.pricePerGb` (entry rate, smallest plan), `pricePerGbAtScale` (lowest list rate) | the snapshot's `products[].pricing.entry_per_gb` / `lowest_per_gb` (every-request snapshots); they win over `site.pricing.price_per_gb` / `price_per_gb_at_scale` | catalog / snapshot | ✱ |
| `pricing.minCommit` | `site.pricing.*` | catalog | ✱ |
| `pricing.avgPayloadKb` | `site.pricing.avg_payload_kb`; else the 30d window's wire bytes per request: (bytes_up + bytes_down) / completed / 1024, 2 dp, the same wire bytes `costPer1kSuccess` reads | catalog / data (`not_measured` without wire bytes) | ✱ |
| `pricing.priceBasis`, `pricing.basisPlanGb` *(added, COST-BASIS-200GB-1)* | the snapshot's `products[].pricing.price_basis` (`first_200gb_plus` or `largest_below_200gb`) and `basis_plan_gb`: which plan the cost basis is and its GB ("The cost basis" below) | `catalog` (no basis evidence) | ✱ |
| `pricing.headlinePriceRank` | `site.pricing.headline_price_rank`; else the competition rank of the network's list rate (`pricePerGbAtScale`, else `pricePerGb`) among the list rates of the networks of its kind, cheapest first, ties sharing the better rank (as `valueRankAllTargets` ranks the 8-target bill) | catalog (no list rate) | ✱ |
| `pricing.costPer1kSuccess` (internal since 2026-11-13, item 14: not served) | `site.pricing.cost_per_1k_success`; else `wireCostPer1k(listRate, w.metrics)`: (bytes_up + bytes_down) / completed × 1000 / 10⁹ (GB = 1,000,000,000 bytes, the GB networks sell) × the cost basis (`listRate`, "The cost basis" below) / `request_success_rate` (`success_rate` in older snapshots), unrounded (VALUE-ALL-2: no longer 4 dp nor 1024³); else `avg_payload_kb × 1000 / 1024² GB × price_per_gb / successRate` (4 dp) | catalog / data (needs a list rate and wire bytes or a payload) | ✱ |
| `pricing.costPer1kAllTargets` | the 30d 8-target bill (VALUE-ALL-2): the plain mean over the card targets of `targetCost` (`price × standard page × completed ÷ 10⁹ ÷ successes × 1000` on `w.targets[id].metrics`, unrounded: every try, failed ones too, costs the target's standard page, VALUE-FAIL-1; "The 8-target bill" below), at the cost basis (`listRate`); the same figure as `/v1/home` `insights.valueAll.rows[].costPer1k`. Since VALUE-ALL-RANK-1 the figure the 30d value component publishes (`components.value.inputs.cost_per_1k_all_targets`), a lower bound when a card target has no success; the API's own only for a build from before it, then set only when every card target has a cost | `catalog` (no list rate) / `incomplete_targets` (a card target without a cost) | ✱ |
| `pricing.costIsLowerBound` | `true` when `costPer1kAllTargets` is a lower bound (`components.value.inputs.cost_is_lower_bound`, "The lower-bound bill"); `false` otherwise and in a build from before VALUE-ALL-RANK-1. Never null | — | ✱ |
| `pricing.plans[].catalog` | `site.pricing_plans.catalog` JSONB, without its `features`, `poolDescription`, `bandwidth`, `period` and `audience` | Optional published offer: pool and its kinds (`poolKinds`), lowest advertised rate, tier (null for untiered pools), advertised unit rate, original price/rate, billing, order URL, source and check date. Omitted for legacy plans. Measured prices remain scoped to the tested pool. A null `pool` (the provider names none) is in `na` with `not_named_by_provider` (#1060). | |
| `pricing.plans[].audience` *(added, PRICING-CODES-1)* | the plan catalog's `audience`: `all`, or `new_customers` for a plan only new customers may buy (`"Intro (new customers, one-time)"`); a `plan_audience` code | catalog | |
| `pricing.plans[]` | `site.pricing_plans` | catalog (`na: pricing.plans` while empty) | |
| `pricing.plans[].name` | `site.pricing_plans.name`: the network's own plan name, or null where the network names none (#991: never our description) | `not_named_by_provider` (#1060; the website draws the plan from its size and billing) | |
| `trust.datacenterAsnShare` | `w.pool.datacenter_asn_share` (every-request snapshots: share of exit IPs whose IP database usage type is a hosting type, unknowns excluded), else `site.trust_signals` | data | ✱ |
| `trust.claimGap` | older snapshots: `w.pool.datacenter_asn_share` (as presentation.ts); every-request snapshots (`pool.shares_basis` set) publish no claim gap: null unless `site.trust_signals.claim_gap` | data / catalog | ✱ |
| `trust.residentialAuthenticity` | every-request snapshots: `w.pool.geo_accuracy`, the share of exit IPs whose IP database country is the requested one (the authenticity raw value); else `site.trust_signals` | data / catalog | ✱ |
| `trust.blacklistHitRate`, `stickinessHoldRate` | `site.trust_signals.*` | `not_measured` without a catalog value (not measured by the framework) | ✱ |
| `trust.kycVerified`, `consentDisclosed` | `site.trust_signals.*` | catalog (TS used `false`, `false`) | |
| `trust.leakChecks[]` | `site.trust_signals.leak_checks`: each check's `name` and `passed` (its text `detail` is not read, #991) | `not_measured` without a catalog value (not run by the framework) | |
| `targets[<id>]` | one row per dataset target. `requests` comes from `w.targets[id].metrics` (`requests` is 0 when unmeasured); `latencyP50`/`P90`: `generic_http`'s headline latency (normal requests, the pulses'); every other HTTP target's (`generic_https`) display-only light-load `latency_ms`, from its own successful pulses and runs outside a batch that did not run during a census, with the latency target's slot rule (null when no time slot has `[slots] min_latency_successes`, 30, of them; HTTPS-LATENCY-1). Display only: no headline, load factor, Speed or score reads it. Null on browser targets and in older snapshots (before every-request scoring, or written before HTTPS-LATENCY-1) | data (every unmeasured target is listed) | ✱ |
| `targets[<id>].delta24h` | none | always | ✱ |
| `targets[<id>].networkBlocked` *(added, NETWORK-BLOCKED-1; every range NETWORK-BLOCKED-2)* | `true` when the network's own gateway refuses the target for our account now, `false` when it does not, by the rule of "Network-blocked targets" below on `.metrics.completed` and `.error_categories`: the latest 24 hours' verdict in every range, the range window's own when the latest 24 hours cannot tell | null under 100 tries, when every target of the network is refused, or in a snapshot without error categories; listed in `na` with `insufficient_data` (`not_measured` or `no_run_in_window` when the target has no tries) | |
| `targets[<id>].outcomes`, `pageLoadP50`/`P90`, `sources`, `engine`, `engines` | browser targets only, from `w.targets[id].browser` (below) | data | ✱ |
| `browserOverall` | the network's overall browser score per engine, from `w.browser_overall` ("Browser scores" below); not written when the snapshot has none | data | ✱ |
| `successScore` *(added)* | the network's 1-10 success score over the 8 card targets, from `w.success_overall` ("Success scores" below); not written when the snapshot has none | data | |
| `targets[<id>].scores` | the target's rank-based scores: a browser target's (below), and `scores.success`, `challenge` and `block` on `generic_http` and `generic_https` (`w.targets[id].scores`, "Success scores" below) | null without scores in the snapshot | |
| `series.latency24h` | `day.series` p50/p90/p99 when the window's latency is the HTTP target's alone (`windowLatencyIsHTTP`: `time_slots.latency_targets` is `["generic_http"]`, or no other target has requests), else null | data | ✱ |
| `series.latency30d`, `uniqueIps24h`, `uniqueIps30d` | `series[].latency_ms.p50` (same rule) / `unique_ips` | data | ✱ |
| `series.pricePerGb90d` | none | always | |
| `ipSamples[]` | never served: exit addresses are not published (the database holds real exit addresses and the API is public), and no synthetic sample stands in | always (`not_published`) | |
| `incidents[]` | the product's `outages` (snapshot v2, newest 50 in 30d): `id` `outage:<product id>:<country>:<started_at>`, `startedAgoSeconds = as_of − started_at`, `durationMinutes = duration_s / 60` (an open outage runs to `as_of`; a pulse network outage is never open while we do not measure: a 5-minute window without any pulse data of the network ends it at that window's start, `outages.end_reason` `not_measured`, and it opens only in the countries the network was pulsed in during its last pulse interval, so the time not measured is in no incident, downtime or uptime figure, OUTAGE-NOT-MEASURED-1, #1277), `severity` `"major"`, `impact = 1 / w.uptime.countries`; *(added, CHANGELOG-VALUES-1)* the same facts as a changelog `incident`, made by one function (`incidentFacts`): `countries` 1, `countryCodes` `[<country>]`, `kind` `down` (a pulse outage) or `census_stall` (`source` `census`: a stalled census), `detectedBy` the outage's `source` (`pulse` or `census`), `ongoing` (no `ended_at`), `startedAt` and `endedAt` (ISO, ms, `Z`; `endedAt` null while ongoing, else `ended_at` or `started_at + duration_s`) | `incidents` always for a v1 snapshot; `incidents[].troughSuccessRate` always; `impact` without tested countries | ✱ |
| `geo[]` | `w.pool.countries_breakdown` with `share = ips / unique_ips`, plus `w.breakdowns.country` p50 (v2) | `latencyP50` data (always for v1) | ✱ |
| `asns[]` | `w.pool.asns_breakdown` (whole; see *Capped snapshots*), with `usage_type` mapped to hosting/mobile/business/eyeball | data | |
| `overlap.exclusiveShare`, `sharedShare` | `w.overlap.exclusive_share`, `shared_share`; uniqueness is relative to the measured cohort. An observed pool with zero measured peers is 100% exclusive and 0% shared (`compared_products: 0`); no observed pool remains null | data (needs observed IPs) | ✱ |
| `overlap.overlaps[]` | snapshot `overlap[]` rows for the product's cohort and 30d: `sharedIps`, `shareOfOurs = shared/ips_ours`, `shareOfTheirs`; `requestsBothSides` null | data / always for `requestsBothSides` | |
| `overlap.likelyUpstream` | none (reseller detection is not computed) | always | |

