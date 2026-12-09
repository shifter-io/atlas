### uptimePct and downtimeMinutes

The two figures of a window (`stats.<range>`, `/v1/rankings` rows, `performance.uptimePct`
and `downtimeMinutes24h`) answer two different questions and do not reconcile
(UPTIME-RECON-1): `uptimePct` is not 1 − `downtimeMinutes` ÷ the window's minutes. Over a
window [start, end), with N the countries tested in it (a started run, other than load and
browser, whose latest run ends at or after `start`), a country's *measured span* the start of
its first such run to the end of its last one inside the window (cut, with `country_verdicts`,
to the time the country counted for the network), and a country's downtime the union of its
outages in the window (`outage_time.py`):

- `uptimePct` = 100 × (1 − Σ downtime inside each country's measured span ÷ Σ measured spans):
  the share of the time we measured that the network was up.
- `downtimeMinutes` = Σ downtime in the window ÷ N ÷ 60, 1 dp: the minutes an average tested
  country was down in the window, measured or not.

They part ways in two cases. Downtime outside a country's measured span (an outage that began
before the window, in a country with no run until it ended) counts in `downtimeMinutes` but
not in the uptime: 4 countries, one down for the first 32.5 min with its first run only
then, and 91.9 min down inside the others' spans, give `downtimeMinutes` 124.4 ÷ 4 = 31.1 and
`uptimePct` 1 − 91.9 ÷ 40,287.5 = 99.772%, where 1 − 31.1 ÷ 10,080 would be 99.691%. Countries
measured for part of the window divide the uptime by less than N × the window: one country
measured all week and one for 7,187 min, 3,431 min down inside their spans, give
`downtimeMinutes` 1,715.5 and `uptimePct` 1 − 3,431 ÷ 17,267 = 80.13%, where 1 − 1,715.5 ÷
10,080 would be 82.98% (`tests/test_uptime_reconcile.py`). A frozen window
(`measurementState` `status` `frozen`, STANDING-FREEZE-1) keeps both figures from its
`valuesAsOf`, so a frozen 7d can show more downtime than the current 30d window that contains
it.

A range longer than the data behind it is not padded: in a 30d window with `observedDays` 17
(its history starts 17 days before its end), no country has a measured span over 17 days, so
the uptime is over at most those days and `downtimeMinutes` sums their downtime; neither
assumes the other 13 days were up. `observedDays` is the field that says the window is
shorter than its range (null when the history covers the range).

Per-range figures of the same window (WINDOW-FIGURES-1; every one null for a
network without a snapshot product, and wherever the window has no value):

| Field | Source |
|---|---|
| `countries`, `regions`, `cities`, `asns` | `pool.countries`, `regions`, `cities`, `asns` |
| `datacenterAsnShare` | `pool.datacenter_asn_share` |
| `datacenterIps` | the share's numerator (CHART-SCORE-DCIPS-1): the window's exit IPs whose usage type is a hosting one, `pool.datacenter_asn_share × classification_coverage × unique_ips` (host ÷ known × known ÷ unique IPs × unique IPs, `calculated/poolfig.py`) rounded to the whole number it is; in a window with hour-formula figures served × `breakdown_scale` as a breakdown row's IPs (K8, "IP numbers from the hour formula"). `datacenterIps` ÷ the IPs with a usage type (`classification_coverage × unique_ips`, scaled alike) is `datacenterAsnShare`. Null with the share's reason when the share is null, and null (`insufficient_data`) in an older snapshot without `classification_coverage` |
| `exclusiveShare`, `sharedShare` | `overlap.exclusive_share`, `shared_share`, by the rule of `overlap.exclusiveShare` above: an observed pool (`pool.unique_ips` > 0) with `compared_products: 0` is 1 and 0 (older snapshots publish null for it); no observed pool stays null |
| `exclusiveIps`, `exclusiveScore` | the range's `/v1/overlap?kind=<the window's kind>` row of the network: its exclusive IPs (`poolIps × exclusiveShare`, rounded, `poolIps` the range's `uniqueIps`; #1283) and their 1-10 score ("Exclusive score" below); null where that row has none, and without a snapshot product |
| `observedDays` | days from the range's first history point (the merged history behind `successScoreDelta`) to `period.end`, rounded up; 0 below one day; null when the history covers the range or there is none (the old site's "the last N days" / "the last <1 day") |
| `latencyBasketCovered`, `latencyBasketSize` *(added, LATENCY-BASKET-1)* | the headline latency's country basket (the owner's decision of 2026-11-19, #1385; the methodology's `[latency]`): `latencyBasketSize` its countries (38), `latencyBasketCovered` how many of them have a latency of the network's own in the range (`generic_http`'s `latency_ms.latency_basket` `size` and `covered`), for "N of 38 countries" beside the latency. `latencyP50/P90/P99`, `latencyMean`, `lightLatencyP50/P90/P99`, the `latency` series, every `latencySpark` and Speed (`breakdown.speed`, so the score) are the plain mean over the basket countries of the network's latency in each, a country it lacks counting as the slowest network of its kind there ("Network headline latency over a country basket" on the methodology page). Also on `/v1/rankings` and `/v1/home` `networks[]`. Null without a snapshot product and in a snapshot calculated without the basket (`insufficient_data`) |
| `latencyUnderLoad` | whether `latencyP50` is under load: false whenever there is a latency, since the headline is the latency of normal requests (`latency_ms`, the pulses'; HEADLINE-PULSE-1: it was true with a daily test, census or load run of `generic_http` in the window); null without latency |
| `underLoadLatencyP50`, `underLoadLatencyP90`, `underLoadLatencyP99` *(added, HEADLINE-PULSE-1)* | `generic_http`'s latency under load, `latency_under_load_ms` (the daily country tests, concurrency 2000, 500 for two networks, census and load runs): display only, no score, rank, delta or spark reads it. Null in a window without one (every-request snapshots only) with `insufficient_data`. `/v1/home` `networks[]` carries `underLoadLatencyP50` too |
| `costPer1kAllTargets` | the range's 8-target bill (VALUE-ALL-2): the plain mean over the card targets of `targetCost` on the window's `targets[id].metrics` at the row's list rate, unrounded. Since VALUE-ALL-RANK-1 the calculation publishes it with the range's value component and the API serves that figure (`/v1/home` `insights.valueAll` the same); a lower bound when a card target has no success (`costIsLowerBound`). Null with `catalog` (no list rate) or `incomplete_targets` (a card target without a cost for another reason: no run or no wire bytes; in a build from before VALUE-ALL-RANK-1, also no success) |
| `costIsLowerBound` | `true` when `costPer1kAllTargets` is a lower bound ("The lower-bound bill"), else `false` (also in a build from before VALUE-ALL-RANK-1); null without a snapshot product |
| `carriedOverTargetsAllTargets` | COVERAGE-ALERT-1 (#1216): with the methodology's `[value] browser_window = "7d"` the 24h bill costs its browser card targets over the last 7 days and its HTTP targets over its own 24 hours (the 7d and 30d ranges are unchanged); this object lists each browser card target that had no run in the range but one in those 7 days, with the hours since that run (`{"amazon_pdp": 72.0}`): its figure is carried over, and the website shows a small "carried over" note. `{}` when none (every target ran in the range, or a build without the key); null without a snapshot product. With no run in 7 days the target is missing (`missingTargetsAllTargets`) as before |
| `filledTargetsAllTargets` *(added, VALUE-FILL-1)* | `[{target, range}]`: each card target with no cost of its own in the window its cost is priced from (no run, or runs without wire bytes: a gap on our side), whose tries per success and wire bytes per try the bill takes from the network's shortest longer range that has a cost (the 24h range's HTTP targets 7d then 30d, its browser targets, priced over 7 days, 30d; the 7d range 30d), in card order (`{"target": "amazon_pdp", "range": "30d"}`). The bill is then over all the card targets, comparable with every other network's, and ranked like any other; the target is not in `missingTargetsAllTargets`. It is priced at the range's list rate and standard page, and a filled target's bytes count in the standard page only where no network measured it in the window. A target without a success is the network's own result and is never filled (it stays a lower bound); one with a cost in no range stays missing. `[]` when none (also in a build from before VALUE-FILL-1); null without a snapshot product. Also `/v1/home` `insights.valueAll.rows[].filledTargets`, the same list. The target's `byTarget` detail stays the range's own (no run) |
| `successRateAllTargets` *(added)* | SUCCESS-ALL-1 (#1338, the owner's choice of 2026-11-18): the success rate behind `costPer1kAllTargets`, a fraction from 0 to 1: the plain mean over the 8 card targets of each one's successes ÷ completed tries, the same tries the bill prices (with `[value] browser_window` the 24h range's browser targets are the last 7 days', as the bill's), so each target weighs as in the bill. Not total successes ÷ total tries, which the HTTP targets' millions of tries would decide (Proxy-Cheap, 17 Nov production: 0.47, while its plain-HTTP rate is 0.83). The website's true-cost table shows it in its Success column. It is the one success rate served since SUCCESS-RATE-REMOVE-1 (#900). The headline `successScore` reads the same tries per target but scores each by its distance from the best network before averaging them (SUCCESS-ALL-8-1), so the two orders can differ. Null with `incomplete_targets` when a card target has no try in the range, and without a snapshot product. Also `/v1/home` `insights.valueAll.rows[].successRateAllTargets`, the same figure |
| `partialCostPer1kAllTargets` | VALUE-ALL-PARTIAL-1: when some but not all card targets have their own cost, the same mean over the ones that do (`/v1/home` `insights.valueAll.rows[].partialCostPer1k`, the same published figure); set beside a lower-bound bill too; null by contract when every target has a cost, unpriced, or no target has a cost |
| `targetsCountedAllTargets` | how many card targets have a cost (all of them when `costPer1kAllTargets` is set); null without a snapshot product |
| `missingTargetsAllTargets` | the card target ids without a cost for a measured reason (no run, no success, no wire bytes; each target's own reason is `/v1/targets` or `insights.valueAll.rows[].naReasons`), in dataset order; `[]` when the bill is complete or only the list rate is missing; null without a snapshot product |
| `successScoreDelta` | `success_overall.score − success_overall.previous_score`: the range's overall success score minus the previous published build's ("Success score deltas" below) |
| `challengeScore` | `challenge_overall` (CHALLENGE-OVERALL-1, #900): the range's overall 1-10 challenge score, `successScore`'s shape `{score, rank, rankedOf, status, targets, weights}` on the targets' challenge scores (an HTTP target's `scores.challenge`, a browser target's main engine's): their difficulty-weighted mean, ranked among the networks of the kind (10 the fewest challenges), shifted as the success scores so the best reads 10 ("The best network reads 10"). A null `score`, `rank` and `rankedOf` have `status` (`no_ranked_targets`) as their reason; null in a snapshot from before it (`insufficient_data`). Display only: no score, rank or cost reads it |

**Bandwidth** (BANDWIDTH-PER-NETWORK-1). A network's bandwidth in a window is
the data its tests moved through it, both directions: `metrics.bytes_up +
bytes_down`, the bytes the market's `bandwidthGb` sums.
Units are decimal, as the cost per 1,000 successes: `bandwidthGb` = bytes ÷ 10⁹
and `bandwidthMb` = bytes ÷ 10⁶. `stats.<r>.bandwidthMb` is that window's,
`profile.performance.bandwidthMb24h` the 24h window's (with pulses but no daily
test, the pulses' bytes), and the `/v1/home` and `/v1/rankings` rows'
`bandwidthGb` the range window's, so the rows of a range sum to its
`market.bandwidthGb`. Null only when the window recorded no bytes:
`no_run_in_window` without a run in it, `not_measured` with runs but no bytes. A
network without a snapshot product keeps its catalog figure. Display only: no
score, rank or cost reads it.

**Traffic per target** (TARGET-TRAFFIC-1). `/v1/networks/{slug}`
`ranges.<r>.targets[]` is one `{target, requests, bandwidthMb, networkBlocked}` per target, in
`profile.targets[]`' order (the 11 targets), for 24h, 7d and 30d;
`profile.targets[].bandwidthMb` is the same figure in the profile's range
(30d). `requests` is the target's completed requests (a browser target's
tries) and `bandwidthMb` its measured wire bytes, `windows[r].targets[id].metrics.bytes_up +
bytes_down` ÷ 10⁶: decimal MB, as `stats.<r>.bandwidthMb` (GB = MB ÷ 1000,
the GB of the cost per GB), never estimated from `wireGbPer1k`. Both add up
over the network's product groups, as `ranges.<r>.requests`. Totals:

- `generic_http` + `generic_https` = `stats.<r>.bandwidthMb`: the network's
  window covers its HTTP targets' runs only (daily tests, pulses, load).
- Browser targets never enter the network totals (methodology
  `[target_groups]` comment, `calculated/browser.py`), so the 8 card targets
  add up to the network total plus the browser traffic; no field serves that
  sum.
- A group target (`social_web`, `ai_answers`) is the sum of its sources
  (`instagram_web` and `x_web`; `ai_overview`, `ai_chatgpt`, `ai_gemini`): a
  total counts the group or its sources, never both. The snapshot keeps a group's figures of one engine (the one with the
  most tries), so the API adds the sources up instead; with one engine the two
  are the same.

Each row also has `networkBlocked` (NETWORK-BLOCKED-2): the network's flag for the
target in that range, as the range's `/v1/targets` cell ("Network-blocked targets").

A target with no request in the range has `requests: 0` and `bandwidthMb: null`
with `no_run_in_window`; one with requests but no recorded bytes
`not_measured`, as is every target of a network without a snapshot product.

