### Success scores instead of success rates

SUCCESS-SCORE-ALL-1 (#898), SUCCESS-RATE-REMOVE-1 (#900): success, CAPTCHA and
block rate percentages are no longer served in any answer, list page or the
dataset file; they were removed on 2026-11-14 (SUCCESS-RATE-REMOVE-1, #900). Only
the 1-to-10 scores stay. The rates stay internal: the scores, the cost per
success and `attemptsPerSuccess` still compute from them (`attemptsPerSuccess`
from the request success rate since #1117). The Index
Score, ranks, Speed and every other figure are unchanged. This table maps each
removed % field to the score that replaces it.

| removed field (removed 2026-11-14) | field with its score | status |
|---|---|---|
| `/v1/home` `market.medianSuccess` | `market.successScore` {score, status, basis} | live |
| `market.successSpark` (`values`, hourly rates) | `market.successScoreSpark` = {values, times, statuses}: 1 + 9 × each point's rate (absolute, as `market.successScore`), 1 decimal; `times` (SPARK-TIMES-1) is `market.successSpark`'s | live |
| `market.mostReliable.value` (its success rate; `{slug, name}` stay) | `market.mostReliable` = {slug, name, score, status}: now the network with the highest `successScore` in the range, a tie (also across kinds) to the higher success rate; `value` (its rate) was removed on 2026-11-14. Without any score: the highest rate, with a null `score`. `fastest`, `cheapest`, `dearest` are unchanged. | live |
| the market success delta (the website's, from the spark) | `market.successScoreDelta` = 9 × the change of the market success history (closing fifth minus opening fifth, as a network's `successDeltaPts`), 2 decimals; null below two observed points | live |
| home/rankings `networks[].successRate` | `networks[].successScore` | live |
| `networks[].requestSuccessRate` | `networks[].successScore` (the same score; the request rate is not shown) | live |
| `/v1/home` `networks[].successSpark` | `networks[].successScoreSpark` = {values, timesIndex, statuses}: per hour or day, the network's Success x/10 computed as its `successScore` (SUCCESS-POINTS-1, #1301; was its rank-based score among the home's networks of its kind with a point at that time); `timesIndex` is `successSpark`'s (the same index into the answer's `times`) | live |
| `/v1/home` `market.curve`, `networks[].curve` (the success-rate histories, every point for 7d and 30d, 110 market and 84 network points for 24h; removed with SUCCESS-CURVE-1, #1072) | `market.successScoreCurve` = {values, times}, `networks[].successScoreCurve` = {values, timesIndex}: one point per UTC hour (24h) or day (7d, 30d) since CURVE-HOURLY-DAILY-1 (#1301, "Score curves"; were the same points on the same times and grid), each 1 + 9 × the point's rate (absolute, as `market.successScore`), 2 decimals, `null` at a gap; no `statuses` | live |
| `/v1/rankings` `networks[].trend` (success rates) | `networks[].successScoreSpark` = {values, statuses}: one score per point of the removed `trend` (its time is `trendT`, which stays), ranked among the rows of the kind at that time. Since SUCCESS-POINTS-1 (#1301) each point is the calculator's point score, the window's Success x/10 rule over the card target tries of the trailing window ending at that hour or day (SUCCESS-ALL-8-1). | live |
| `/v1/networks/{slug}/chart` `success[].v` (every point, 288 for 24h) | `success[].score`, `success[].status` on each point: the network's rank-based score among the networks of its kind with a point at that time, as `/v1/rankings` `successScoreSpark` (every point since #1301), 2 decimals; null `score` with its `status` where the point has no data. The all-networks chart's fleet points have neither key (no per-network points to rank). Since SUCCESS-POINTS-1 (#1301) each point is the calculator's point score, the window's Success x/10 rule over the card target tries of the trailing window ending at that hour or day (SUCCESS-ALL-8-1). | live |
| `networks[].successDeltaPts`, `stats.<r>.successDeltaPts`, `profile.performance.successRateDelta24h` / `successRateDelta30d` | `successScoreDelta` (same places): score now minus the previous build's score for the same range | live |
| `/v1/networks/{slug}` `network.successRate`, `ranges.<r>.successRate`, `stats.<r>.successRate`, `profile.performance.successRate` | `.successScore` (same places), `profile.successScore` | live |
| `days[].successRate` (daily series) | `days[].successScore` {score, rank, rankedOf, status, basis, targets, targetsScored, scoreWindow}: per day, the network's success score from that day's card target tries, the window `successScore`'s rule on that day (`basis` `"card_targets"`, "Days' scores" below) | live |
| place lists' `successRate` (`/v1/networks/{slug}/places?dimension=country\|region\|city\|asn`, `ranges.<r>.countries[]`) | `successScore` {score, rank, rankedOf, status} per row: the network's rank among the networks of its kind at that place (as `/v1/places/{dim}/{key}` rows) | live |
| `/v1/places/{dim}/{key}` rows' `successRate` | `successScore` | live |
| `/v1/networks/{slug}` `stats.<r>.alternative.successRate` | `alternative.successScore` {score, rank, rankedOf, status}: the alternative network's own score in the range (its ranking row's) | live |
| community runs' `successRate` (`/v1/networks/{slug}` `communityRuns[]`, `/v1/runs` `rows[]`, the dataset's `communityRuns[]`) | `successScore` {score, rank, rankedOf, status}: the run's rate ranked, as a network row, among the measured networks that sell its kind, on that kind's 30-day rate and requests (also a network's second kind; its own network left out); the run's requests are its 100-request minimum | live |
| `/v1/runs` `agreement.successRate` (median of the accepted runs) | `agreement.successScore` {score, status, basis}: 1 + 9 × the median (absolute, as the market), `basis` `"median_success_rate"` | live |
| `/v1/targets` `cells.<t>.successRate`, `profile.targets[].successRate`, `insights.hardestRates[].successRate` | `scores.success` | live |
| `/v1/targets` `targets[].fleet.<engine>.meanSuccess` (`http`, `chrome`, `camoufox`) | `fleet.<engine>.successScore` {score, status, basis}: 1 + 9 × meanSuccess (absolute, as the market), `basis` `"mean_success_rate"` | live |
| `profile.targets[].sources[].successRate` (AI sources) | `sources[].scores` {success, challenge, block}: the source target's own browser scores (`scores.success` is its success score) | live |
| `outcomes.ok` share (`profile.targets[].outcomes`, `cells[].outcomes`, `engines.<e>.outcomes`, `sources[].outcomes`) | `scores.success`. The other shares (challenge, block, timeout, others) are the outcome mix, not success rates, and stay. Only `ok` was removed (the code `ok` left the `/v1/codes` set `outcome`). | live |
| incidents' `troughSuccessRate` (`profile.incidents[]`, `changelog[].incident`, `/v1/changelog` entries) | no score: a dip of one network has no rank. The website words an incident from `kind` (`down`, `census_stall`), severity, impact and duration. | removed, no score |
| `/v1/events/stats` `pass.rate` | `pass.successScore` {score, status, basis}: 1 + 9 × rate (absolute, as the market), `basis` `"success_rate"` | live |
| tape and `/v1/events` rows' `values.value`, `values.baseline` and `values.baselineRate` on `pulse_finished`, `down`, `success_drop`, `recovered` (success shares; removed with SUCCESS-CURVE-1, #1072) | no score: `values.successes` of `values.requests` (counts) stay | removed, no score |
| `/v1/overlap` network rows | no success rate there; `successScore` (#881). Changelog movers carry ranks only, with no rate. | live |
| the dataset file: every field above | the same score fields (its `pages` are the answers above) | live |

**Rules.** A rank-based score (per network) uses the formula, ties, minimums
and statuses of `scores.success` ("Success scores" above): `ranked` (a tie is a
shared first place, 10), `not_enough_data`, `too_few_networks`.
- *Places and days*: `MIN_REQUESTS` is 100 requests at the place or on the
  day. Fewer than 3 networks with enough requests there give
  `too_few_networks`; this network under the minimum gives `not_enough_data`.
- *Statuses*: every score spark has `statuses`, one per point: a null value's
  status says why it has no score (`not_enough_data`,
  `too_few_networks`; a point without a rate is `not_enough_data` on a
  network's spark and null on the market's),
  so a hover can say "no score".
- *Spark points*: a point is ranked among the networks with a point at the same
  time (the snapshot's series buckets, so the networks' points line up). The
  series carries each point's requests (`completed`), so a point applies the
  100-request minimum and the tie rule as a place does. A point with
  fewer than 3 such networks is null with `too_few_networks`. A network
  without a headline snapshot product has no request counts: its points are
  `not_enough_data`.
- *Absolute* (the market, a target's fleet, the events' pass): a median or
  mean of rank scores is always about 5.5, so these are 1 + 9 × the rate, as
  `market.successScore`. 

Computed in the API from the build it holds: no calculation change and no
round. A null score in a spark or the market delta has its status (or the
answer's usual code) as its reason in the entity's `na`.

**Place rows' and days' scores.** On a network's own place lists
(`/v1/networks/{slug}/places?dimension=country|region|city|asn`, every range
and page, with or without `q`) and in `ranges.<r>.countries[]`, each row's
`successScore` is the network's score among the networks of the same kind at
that place, as `/v1/places/{dim}/{key}` rows: under 100 requests (or no rate)
`not_enough_data`; fewer than 3 networks with 100 requests there
`too_few_networks`; else `ranked` (networks too close to tell apart share
first place, 10). A null `score`, `rank` or `rankedOf` is listed in the page's `na`
with the status as its reason. A country's rows and lists and the
all-networks answer's lists carry none. The build keeps, per place, only the
places where 3 or more networks have 100 requests (the status and each
network's rank), and a row's score is set when its page is cut. In the
dataset file's `lists`, each place row ends with its score, status first:
`["ranked", score, rank, rankedOf]` or `[status]`.

**Days' scores (DAY-SCORE-1, #916).** Each `days[]` row's `successScore` =
`{score, rank, rankedOf, status, basis: "card_targets", targets, targetsScored, scoreWindow}` is the same
score as the window's `successScore` ("Success scores" above), computed by the
calculation on that day (the day's card target tries as a 24h range's, its
browser targets over the 7 days ending at the day's end; the best network of
the kind that day reads 10): the snapshot network's
`days[].success_overall`. The calculation's day is not the row's calendar day
(DAYS-SCORE-1): it is a 24-hour slice of the 30d window counted from the
window's start, so it starts at the build's time of day (builds run every
hour), and the last day is the 24h window's span: its score is the 24h
`successScore`. `scoreWindow` `{start, end}` (ISO times) is that slice, and the
score is filed under the UTC date that holds most of it (the date of its
middle): at an 18:10 build the slice from 26 Nov 18:10 to 27 Nov 18:10 is the
27 Nov row's, and at a 06:10 build the slice from 26 Nov 06:10 to 27 Nov 06:10
is the 26 Nov row's. The row's `requests`, `successes`, `ipsSum` and
`uniqueIps` are the calendar day's, so they and the score overlap by 12 to 24
hours, not exactly: read `scoreWindow` for the score's own span. The score of
the 30d window's first slice can fall on a date before the table's first row,
and is then not served; today's row is the 24h score once the build is past
12:00 UTC and has none before. A held 30d range's days are filed the same
way by their own slices, which end at its frozen end. The last day also holds the daily tests the
24h range reaches back to (COUNTRIES-24H-SPAN-1, #1278), which started on the day
before it and count there too: a sum over `days[]` counts such a test twice.
- *Per day and network*, each card target's success by tries that day,
  scored by its distance from the best network of the kind that day, their
  plain mean shifted so the day's best reads 10, and placed
  among the networks with one.
- *`targets`* lists the targets the day counted, sorted (`status`
  `partial_targets` when a card target had no try; none on a day without any
  try: then `score`, `rank` and `rankedOf` are null and `status` is
  `no_ranked_targets`); `targetsScored` is how many.
- *Partial*: a day scored on fewer card targets than a ranked score needs (8
  by default) and than another network of its kind that day has `status` `partial`, `rank` and `rankedOf` null, and sets
  no best: the kind's full days that day are shifted and ranked without it
  ("A partial score" above), so the last day and the 24h `successScore`
  agree. A day is never filled from a longer range, unlike a range's score
  ("A filled score", PARTIAL-FILL-1): a day our browser runs did not cover
  stays partial, since a filled series would show days that were not
  measured. So the last day can stay partial while the 24h `successScore`
  is filled and ranked.
- *Null*: the all-networks answer's days (`not_applicable`), and a day the
  snapshot has no score for (a build from before #916).

It replaced #898's per-day rank of the HTTP-only daily success rate, which
showed another number than the window's under the same name; until
SUCCESS-DAILY-DISTANCE-1 (#1229) a day was the all-targets rank mean
(`basis` `"all_targets"`), then until SUCCESS-ALL-8-1 the day's daily tests
(`basis` `"daily_tests"`). Display only: no Index Score, rank or Speed reads it.

**The scan.** `TestEverySuccessRateHasItsScore` (`api/internal/server`)
walks every answer, a page of every network's place lists and the dataset file
of a fixture build (with a community run), and fails on any success rate
without its score; an exemption that exempts nothing fails it too. Its
exemptions, each with why: a network's chart series (`/v1/charts/...`,
`/v1/networks/{slug}/chart`, and a community run's (the run has no success series since #900), not in
this table), the all-networks answer (`/v1/networks/all`: no network to rank
it against), a country's rows (`/v1/countries/{cc}`, #881: no room in the
dataset file), `/v1/coverage` (field names, not values), and
the dataset file's raw sections (`providers[]`, `measuredMarket`, `totals`,
`measuredTotals`: the old site's records, served with their scores by the
answers above).

