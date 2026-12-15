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
`previous_rank`, the component values as `breakdown`, `state` as `scoreState` and `scored_at` as
`scoredAt`), highest first; networks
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
range" below: no rank for its held values, listed after the ranked networks, and its pool
and overlap values (kept since HELD-POOL-1), such as its exclusive score, ranked with the
measured networks' current ones (leaving those out
would move every measured network's exclusive score and rank). The chart answers of a held range are drawn on
the days their values cover (`/v1/networks/{slug}/chart`, below). Every field is null for a network without
a snapshot product, or a snapshot from before it.

**What a held range serves (FREEZE-HELD-2, HELD-POOL-1).** A held range serves every field
from its held copy, the build of `valuesAsOf`, except the groups `measurementState.currentFields`
names (the `/v1/codes` set `current_fields`), which come from the current window. A frozen range
keeps its pool, places and overlap too (HELD-POOL-1): its `currentFields` is `outages` alone.
A `stopped` range, and a range frozen before HELD-POOL-1 with no retained build to take its
pool from (`calculated/standing.py` `COUNTED`, its standing `pool_from` null), names four groups:
`pool` (`uniqueIps`, `churnRate`, `recurringShare`,
`claimShare`, the chart's `pool` points), `places` (`countries`, `regions`, `cities`, `asns`,
`datacenterAsnShare`, `datacenterIps`, the place lists and rows), `overlap` (`exclusiveShare`,
`sharedShare`, `exclusiveIps`, `exclusiveScore`, `/v1/overlap` `poolIps`, `poolBasis`, `label`,
`likelyUpstream`, `peers`) and `outages` (`incidentCount`, `incidentsTruncated`, `incidentsTotal`, `incidents`, the chart's
`bands`).
A site marks those as current and the rest as held. The held copy is the same from build to
build. A frozen range's kept pool is from the build its values are from; for a range frozen
before HELD-POOL-1, from the newest retained build at or before `valuesAsOf` in which the
network was still measured (retention keeps the newest build of each UTC day), so it can be
up to a day older than its scores. `currentFields` is absent on a measured range, so a measured
range's answer is unchanged. The price is the catalog's, as for every network. The measured
networks' overlap stays counted in the current window: as a frozen network's IPs leave a
range, their pairs with it fall and their exclusive shares rise (`/v1/overlap`, "Held
networks").

**Ranks of a held range (HELD-RANK-1).** A held network is ranked, never shown without a
rank: the rank and the headline numbers never read N/A only because a network's recent data
failed. Each ranking (one kind, cohort and range) ranks every network together, by the
framework's rule for a frozen score (`calculated/standing.py` `rerank()`): the measured
networks by their current scores, and each frozen one by its kept score (the held copy's, as of
`valuesAsOf`), placed after every better score and never above its last good rank. That rank
is the one the framework stores for it: in the first held build its rank in the build its
values are from, then one place lower each time a measured network passes it, so a frozen
network keeps exactly its rank while nothing around it changes, moves down one place for each
measured network that now beats its kept score, and never moves up while held. The framework
then lifts a frozen rank back to that floor, which could leave two networks on one number or
skip one; the API numbers the order again by place, 1 to N, with no gap and no shared number
but a true tie under the ranking's own rule: the Atlas Score (`rank`, `standing.rank`; ready
or retained scores, ties share the better rank), the Success x/10, challenge and browser
overalls (`rank`, `rankedOf`; ties share the average place) and the targets' success,
challenge and block scores (`/v1/targets` cells' `scores` too). `rankedOf`, `peers` and
`standing.peers` count the frozen networks. The published `valueRankAllTargets` is placed by
the same rule (cheapest first, ties share the better rank). The ranks the API computes itself,
which have no stored last good rank, rank a frozen network's kept value among the current
values with no floor: `ranks.successRate`, `ranks.uptimePct`, a `valueRankAllTargets` the
framework did not publish, `/v1/targets` cells' `successRank` and `costRank`, and the
`latency` tile rank. A frozen score keeps its own `status` (`ranked`, `partial_targets`, ...);
the `held` status and null reason of FREEZE-HELD-2 and API-HELD-STATUS-1 stay in `/v1/codes`
and are no longer served. A stopped range (no last good values: `measurementState.status`
`stopped`) has no score to show: on the Atlas Score and the overalls it ranks last, every
stopped network on the place after the ranked ones, and `rankedOf` counts it; its other ranks,
of values it never had (uptime, value, cells, latency), are null with their usual reason.

Every list shows a held network at its rank: `/v1/rankings`, `/v1/home` `networks[]` and
`/v1/targets` list a kind with a held network by rank (unranked rows last, by score and name;
a list of one kind without a held network, and the all-kinds list, keep the score order), and
`/v1/networks` by its 30d rank. A held network is no `alternative` of a measured one. The ranks
of the current groups are current ranks, the held network among them like any other: the
`uniqueIps`, `countries`, `regions`, `cities` and `asns` tile ranks (in the current windows'
group), `ranks.datacenterAsnShare`, `ranks.listRate`, `exclusiveScore` (`/v1/overlap` "Held
networks") and the per-country latency ranks.

`previousRank` is the framework's stored previous rank: the previous build's rank by the same
order, so a network that kept its place is not shown moving. The previous build itself is not
kept (retention keeps one build a day), so it cannot be numbered again; where the two
numberings differ, the frozen network is the only one affected, and its `previousRank` is at
most its `rank` (a frozen network never moves up, so a better number can only come from the
numbering: a tie run it joins below its floor, or a floor past the last place). A frozen
network that was passed keeps its better `previousRank` and shows the move. The rank history
the `/v1/changelog` movers compare with keeps one build a day with each network's 30d Atlas
Score, so a build with a held network is placed again by the same rule. A kind, cohort and
range without a held network keeps the framework's ranks unchanged.

**An expired score of a measured network (EXPIRED-LASTGOOD-1).** A range whose scores are not
ready keeps its last good Atlas Score (`scoreState` `retained`) until its validity ends (the last
measurement + 24 hours), then the framework marks it `expired`: the value stays, but the
framework ranks only `ready` and `retained` scores, so the rank would read N/A. For a measured
network (`measurementState.status` `measured`, or null) a range that is not ready is a gap on
our side, never N/A: the API ranks its expired score with the ready and retained ones by its
value (no floor), in the same ranking and numbering as above, and serves it with that value,
`scoreState` `expired` and `scoredAt` (the time of the value), so a client can show it as old.
Every row carries `scoreState` (`ready`, `retained`, `expired`, `historical`, `incomplete`; the
`score_state` set of `/v1/codes`) and `scoredAt` (ISO; null without a value). A frozen network
whose score had already expired when it froze has no stored rank to keep it at (HELD-RANK-1's
floor), and a network we cannot measure is a gap on our side too: it is ranked the same way, by
its value with no floor, and its `rank`, `standing.rank` and `previousRank` follow the rules of
this paragraph (HELD-EXPIRED-RANK-1). A frozen score with a stored rank keeps the held rule, and a
stopped one ranks last; an expired score without a value (never ready) stays
unranked, and so does one whose value is by an earlier methodology (its `methodology_id` is not
the snapshot's: a retained score of an earlier methodology is `historical`, unranked, and stays
so when it expires, though the framework then marks it `expired`); the Success x/10, challenge, browser and target score ranks are not affected.
`previousRank`: the framework's previous ranks of the other networks come from a ranking without
a network that was already expired in the build before, so each network below such a network
has its `previousRank` moved one place down per such network above it, and a network that kept
its place is not shown moving; the expired network's own `previousRank` is the stored one (null
after its first expired build). When an expired network turns ready again, the networks below
it can show a one-place fall for that one build: the snapshot cannot tell a returning network
from a new one. The `/v1/changelog` movers read an expired score in the rank history too and
place that build by the same rule. A range without an expired score keeps the framework's ranks.

**The success chart of a held range.** A day's success score is filed under the date holding
most of its 24 hours ("Day scores"); a held 30d window's days run from `valuesAsOf` to
`valuesAsOf`, so when `valuesAsOf` is before noon UTC no day is filed under the stop date and
the chart would end on a null that no later build fills. That date shows the held copy's last
day instead: the 24 hours to `valuesAsOf`, with its `scoreWindow` (the same as the day
before's), score and stored rank (HELD-RANK-1). A measured network's current day is unchanged.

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
  "score":91.4,"grade":"A","scoreState":"ready","scoredAt":"2026-11-03T08:55:00.000Z","breakdown":{"reliability":96,"speed":88,"uptime":null,"...":null},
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
  "grade":null,"scoreState":"incomplete","scoredAt":null,"breakdown":{"reliability":null,"...":null},"...":null,"valueRankAllTargets":null,
  "listRate":null,"hasTrial":null,"trialKind":null,"trend":[],"trendT":[],
  "browserOverall":null}]}
```

