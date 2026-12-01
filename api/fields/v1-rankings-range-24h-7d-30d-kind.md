### `/v1/rankings?range=24h|7d|30d&kind=`

The list pages' rankings in their final order, so a page renders its list
(home leaderboard, network directory, compare table, true cost, the strip) at
once, without a request per network. One row per network. Without `kind` the
rows are every network with its headline product group; `kind` (`residential`,
`datacenter`, `mobile` or `isp`, else 400) lists only the networks whose
`kinds` hold it, each with that kind's product group (its score, window
statistics, pricing and trust; `kind` is the kind asked for). A kind no network
was measured in answers an empty list. One answer per range and kind is built
per build (3 + 12), each under 200 KB.

`position` is the list order: measured
networks by the `balanced` score of their product group for that
range (`windows[range].scores.balanced`: `score`, `grade`, `rank`,
`previous_rank`, the component values as `breakdown`), highest first; networks
without a score follow by name. `rank` stays the framework's rank among the ready
networks of the same kind, so two kinds can each have a `rank` 1. `standing {rank, peers}` is
the old site's `kindStanding` number: `rank`, or 1 for a network with a score alone in
its kind (the components' `inputs.peers` 1), which the framework leaves unranked ("#1 of 1"). A
catalog network without a snapshot product has no score or rank.

`peers` and `standing.peers` are the number a rank is out of (API-PEERS-1): the
networks of the row's kind (and cohort) with a `standing.rank` in that range: a held
network beside measured ones has none and is left out (`measurementState`, below); one
alone in its kind still counts, as 1. Every row of a kind carries the same
number, an unranked one too (a partial score, a held network), as `successScore.rankedOf`
does, so "#`standing.rank` of `peers`" is always printable; null when no network of the
kind has a rank in that range. The framework's `inputs.peers` counts every network with a
score, an unranked one too, so it is not served: in a 24h range with 18 scored networks of
which 17 ranked, `peers` is 17, not 18.

`measurementState` (STANDING-FREEZE-1, the framework's
`windows[range].standing`, `calculated/standing.py`) says whether the network
was measured in that range: `status` `measured`, `frozen` or `stopped`
(`/v1/codes` set `measurement_status`), `lastMeasuredAt` (its newest stored
network request), `frozenSince` (the build that froze it) and `valuesAsOf` (the
cutoff of the build its values are from), ISO times, null when they do not
apply. A network is held from the first build in which its newest request is the
methodology's `[standing] freeze_after_hours` (3) old, whatever the reason: a
frozen range's Atlas Score (`score`, `grade`, `rank`, `breakdown`), Success x/10
(`successScore`, and `days[].successScore` on the dates the measured networks
also have), latency, uptime, `downtimeMinutes`, request figures and history
(`successScoreSpark`, `atlasScoreSpark`, the chart points) are the last
published ones from before it stopped; its unique IPs and place counts stay the
current window's. Its browser overall (`browserOverall.<engine>.success.score`),
`challengeScore` and per-target success, challenge and block scores are held too
(STANDING-FREEZE-2): the API shifts them (SUCCESS-SHIFT-1, "The best network
reads 10") by the group bests of the build its values are from, which the
framework keeps with the frozen range (`standing.bests`), so they serve their
last published values whatever the measured networks' best. A held range is in
no shift group: it sets no group's best, so the measured networks are shown as
if it were absent, and a network whose 30-day range is held serves its days as
stored (the framework shifts them). The browser and challenge overalls' `rank`
is on these served scores, so a list in rank order shows a higher score below a
lower one only where a frozen network keeps its rank at the stop. A range frozen
before this change gains its group bests from the newest published build at or
before its `valuesAsOf` once (that build itself, unless retention removed it); a
frozen range without bests is served as stored. These scores feed neither the
Atlas Score nor its rank. A measured network that beats a frozen score passes
it; a frozen network never ranks above its rank at the stop and is no peer of a
measured network's scores. A `stopped` range had no earlier values to keep: no
score and no rank. A range lifts once the network is measured again in at least
`lift_coverage` (90%) of the range's hours since the earlier of its first
request in the range and the stop. `/v1/networks` rows carry the 30-day
`measurementState`, `/v1/networks/{slug}` each `ranges.<range>.measurementState`
(all null on the all-networks answer). The cards that compare networks carry the range's
`measurementState` on every row too (CHART-HELD-1): `/v1/overlap` `networks[]`,
`/v1/home` `networks[]` and `insights.exclusivity[]`, and `/v1/targets` `networks[]`, so
a site marks a held network's figures "held, values as of `valuesAsOf`" wherever they
stand next to the measured networks' current ones. Its ranks there follow "Ranks of a held
range" below: no rank for its held values, listed after the ranked networks, and its current
values, such as its exclusive score, ranked with the measured networks' (leaving those out
would move every measured network's exclusive score and rank). The chart answers of a held range are drawn on
the days their values cover (`/v1/networks/{slug}/chart`, below). Every field is null for a network without
a snapshot product, or a snapshot from before it.

**What a held range serves (FREEZE-HELD-2).** A held range serves every field from its held
copy, the build of `valuesAsOf`, except four groups, which the framework counts in the current
window (`calculated/standing.py` `CURRENT`) and which `measurementState.currentFields` names
(the `/v1/codes` set `current_fields`): `pool` (`uniqueIps`, `churnRate`, `recurringShare`,
`claimShare`, the chart's `pool` points), `places` (`countries`, `regions`, `cities`, `asns`,
`datacenterAsnShare`, `datacenterIps`, the place lists and rows), `overlap` (`exclusiveShare`,
`sharedShare`, `exclusiveIps`, `exclusiveScore`, `/v1/overlap` `poolIps`, `poolBasis`, `label`,
`likelyUpstream`, `peers`) and `outages` (`incidentCount`, `incidentsTruncated`, `incidentsTotal`, `incidents`, the chart's
`bands`).
A site marks those as current and the rest as held. The held copy is the same from build to
build. `currentFields` is absent on a measured range, so a measured range's answer is
unchanged. The price is the catalog's, as for every network. The exact held copy of the pool,
places and overlap would need the framework to keep them, which it does not.

**Ranks of a held range (FREEZE-HELD-2).** A held value is never ranked among current ones.
The framework ranks a frozen score among the measured ones and keeps it at its rank at the
stop, so a measured network below it lost a place and two networks could share a rank. The
API instead ranks the measured networks among themselves, as if no network were held, by
each ranking's own rule. That covers the Atlas Score (`rank`; ready or retained scores, ties
share the better rank), the Success x/10, challenge and browser overalls (`rank`, `rankedOf`;
ties share the average place), `ranks.uptimePct`, `valueRankAllTargets`, the targets' success,
challenge and block score ranks and `/v1/targets` cells' `successRank` and `costRank`, and the
`latency` tile rank. A held range has these ranks null, with
the reason `held`, and no `previousRank`. Its scores' `status` says so too (API-HELD-STATUS-1):
a held score that was `ranked` or `partial_targets` has `status` `held` (`score_status`): the
`successScore` and `challengeScore`, `browserOverall.<engine>.success` and every target score's
`success`, `challenge` and `block` (`/v1/targets` cells' `scores`). The score is the held copy's,
shown; any other status (`not_enough_data`, `no_ranked_targets`, ...) is kept, as it already says
why there is no rank. A `/v1/targets` target's `scoreStatus` is the measured networks' shared one,
never `held`. So a site that reads `status` never shows a held score as ranked. It is listed after every ranked network: last on
`/v1/rankings`, `/v1/home` `networks[]` and `/v1/targets` (then by score and name), and, with no
rank, last on `/v1/networks`. It is no `alternative` of a measured network. The ranks of the
current groups stay current ranks, the held network among them like any other, because its
values there are current too: the `uniqueIps`, `countries`, `regions`, `cities` and `asns` tile
ranks (in the current windows' group, not "1 of 1"), `ranks.datacenterAsnShare`,
`ranks.listRate`, `exclusiveScore` (`/v1/overlap` "Held networks") and the per-country latency
ranks (its country rows are the current window's lists, part of `places`). Each measured
network's `previousRank`, and the rank history the changelog's movers compare with, are
unmixed the same way: the held networks ranked above it in that build do not count, so a
network that kept its place among the measured ones is not shown moving. A kind and range without a
held network keeps the framework's ranks unchanged.

Row fields, from that range's `windowStats` (see "Window statistics of a
measured provider"): `latencyP50`, `latencyP90`,
`latencyP99` (the headline basis: normal requests, the pulses'; HEADLINE-PULSE-1),
`latencyDeltaPct`, `uniqueIps` (the group's distinct IPs), `requests`,
`bandwidthGb` (the window's wire bytes ÷ 10⁹, see "Bandwidth"), `uptimePct`, `downtimeMinutes`, every per-range figure
(`countries`, `regions`,
`cities`, `asns`, `datacenterAsnShare`, `datacenterIps`, `exclusiveShare`, `sharedShare`,
`exclusiveIps`, `exclusiveScore`, `observedDays`, `latencyUnderLoad`, `underLoadLatencyP50`/`P90`/`P99`, `costPer1kAllTargets`,
`partialCostPer1kAllTargets`, `targetsCountedAllTargets`, `missingTargetsAllTargets`, `costIsLowerBound`,
`successScore`, `successScoreDelta`; all of that range, null without a snapshot
product), `trendT` (each point's time, minutes
before the build; the success history `trend` was removed on 2026-11-14, #900) and
`successScoreSpark` (`{values, statuses}`, each point's Success x/10 over the card target tries of the trailing window ending at that hour or day, computed as the row's `successScore` (SUCCESS-POINTS-1, #1301); "Success
scores instead of success rates"), and `atlasScoreSpark` (`{values, statuses}`, the Atlas Score
trend, its times in `atlasScoreSparkT`; "Atlas Score trend"). `valueRankAllTargets` is the rank the row's range score
publishes with its value component (`components.value.inputs.rank`, VALUE-ALL-RANK-1), so
`breakdown.value` and `valueRankAllTargets` always agree: the competition rank
of `costPer1kAllTargets` (a lower bound counted as it is) among the networks of
the row's kind with one, cheapest first, ties sharing 1 + the number strictly
cheaper; null with `catalog` or `incomplete_targets` as `costPer1kAllTargets`.
A snapshot from before VALUE-ALL-RANK-1 (no `cost_is_lower_bound` in the value
component's inputs) gets the API's own rank of its own bill instead, among the
rows of the same kind that have one. The plain-HTTP `valueRank` is no longer
served (VALUE-ALL-RANK-1): one value rank, on the 8-target bill.

**The lower-bound bill** (VALUE-ALL-RANK-1, the owner's rule). A network
whose window has no success on a card target (Proxy-Cheap and Byteful in the
30d test data: none on `google_search` and `cloudflare_challenge`) has no cost
of its own there. The calculation counts each such target at the highest cost
per 1,000 successful requests any network of the same kind has on it in the
window, and bills the mean over all 8 with those substitutes: the network
costs at least that much. It is served as `costPer1kAllTargets` with
`costIsLowerBound: true` and ranked by it (`valueRankAllTargets`, so near the
bottom), beside the partial figure over the targets it has,
`partialCostPer1kAllTargets`, with `targetsCountedAllTargets` (6) and
`missingTargetsAllTargets` (`["google_search","cloudflare_challenge"]`). A
client shows it as "at least $X" (and may show "6 of 8 targets"):

```json
{"slug":"proxy-cheap","costPer1kAllTargets":19.4,"costIsLowerBound":true,"valueRankAllTargets":17,
 "partialCostPer1kAllTargets":11.28,"targetsCountedAllTargets":6,
 "missingTargetsAllTargets":["google_search","cloudflare_challenge"]}
```

The bill stays null, never 0, with `incomplete_targets` only when a card
target has no cost for another reason (no run or no wire bytes), and with
`catalog` without a list rate. A build from before VALUE-ALL-RANK-1 has no
lower bound: the API's own bill is null with `incomplete_targets` whenever a
card target has no cost, no success included.

Each row lists
its nulls in `na` with their reasons (`naReason`, `naReasons`; api/answers/README.md,
"Missing data"), and the answer its own (`cost.*`, `profiles` when empty).

From the provider's blocks (the kind's with `kind`): `listRate`
(the cost basis, "The cost basis"), `priceBasis`, `basisPlanGb`, `pricePerGb`, `pricePerGbAtScale`,
`hasTrial` (the trial text is not "none"; null without one), `trialKind` read
from the trial text: `none`, `sales` (a sales call or contact), `credit` (free
credit, PRICING-CODES-1), `paid` (a price or a refund window), `card` (free,
card required), else `free`; null without one; `authenticity` (`trust.residentialAuthenticity`), `kycVerified`,
`consentDisclosed`, `stickinessHoldRate`,
`blacklistHitRate`. `browserOverall.<engine>.success {score, rank, rankedOf,
status}` is the range's `windows[r].browser_overall` ("Browser scores" below),
null when the range has none.

The answer also carries `targets {all, measured, cards}` (the dataset's
targets, the measured ones, and the cards: measured targets of no group, as
`/v1/meta` `targetCounts`), the dataset's
`weights` and `profiles`, `fleet {requests, successes}` (the range's summed
over the rows listed; a network without a value adds nothing) and `cost`, the
true-cost summary. `cost.allTargets` is the summary over the rows listed with a
`costPer1kAllTargets`: `cheapest` and `dearest` (`{slug, name, costPer1kSuccess}`,
ties in list order; their `costPer1kSuccess` holds the 8-target bill), `median`,
`spreadX` (dearest ÷ cheapest) and `priced` (how many); `cheapest`, `dearest`,
`median` and `spreadX` are null when none is priced, with `incomplete_targets`
when a row is priced (`catalog` otherwise). The plain-HTTP summary beside it
(`cost.cheapest` ... `cost.priced`) was removed on 2026-11-13 (item 14).

```json
{"generatedAt":"2026-11-03T09:00:00.000Z","range":"24h","profile":"balanced",
 "targets":{"all":19,"measured":17,"cards":10},"weights":{"reliability":22,"speed":14,"...":0},"profiles":[],
 "fleet":{"requests":1840000,"successes":1802000},
 "cost":{"allTargets":{"cheapest":{"slug":"net00","name":"Net 00","costPer1kSuccess":0.42},"median":0.71,
  "dearest":{"slug":"net07","name":"Net 07","costPer1kSuccess":1.52},"spreadX":3.62,"priced":12}},
 "networks":[
 {"position":1,"slug":"net00","name":"Net 00","source":"measured","kind":"residential","kinds":["residential"],
  "rank":1,"peers":18,"standing":{"rank":1,"peers":18},"previousRank":2,
  "score":91.4,"grade":"A","breakdown":{"reliability":96,"speed":88,"uptime":null,"...":null},
  "latencyP50":1113,"latencyP90":2210,"latencyP99":4120,"latencyDeltaPct":-2.1,
  "uniqueIps":15320,"requests":102000,"uptimePct":99.9,"downtimeMinutes":1.4,"valueRankAllTargets":1,
  "listRate":3,"pricePerGb":4,"pricePerGbAtScale":3,
  "hasTrial":true,"trialKind":"free","authenticity":0.97,"kycVerified":true,"consentDisclosed":null,
  "stickinessHoldRate":0.94,"blacklistHitRate":0.02,
  "countries":212,"regions":1800,"cities":9100,"asns":2400,
  "datacenterAsnShare":0.012,"exclusiveShare":0.71,"sharedShare":0.29,"observedDays":null,"latencyUnderLoad":false,
  "underLoadLatencyP50":1450,"underLoadLatencyP90":1770,"underLoadLatencyP99":3970,
  "costPer1kAllTargets":0.42,"partialCostPer1kAllTargets":null,
  "targetsCountedAllTargets":8,"missingTargetsAllTargets":[],"costIsLowerBound":false,"trendT":[1380,720,0],
  "browserOverall":{"camoufox":{"success":{"score":7.4,"rank":2,"rankedOf":9,"status":"ranked"}}}},
 {"position":21,"slug":"net20","name":"Net 20","source":"measured","kind":"residential","kinds":["residential"],
  "rank":null,"peers":null,"standing":{"rank":null,"peers":null},"previousRank":null,"score":null,
  "grade":null,"breakdown":{"reliability":null,"...":null},"...":null,"valueRankAllTargets":null,
  "listRate":null,"hasTrial":null,"trialKind":null,"trend":[],"trendT":[],
  "browserOverall":null}]}
```

