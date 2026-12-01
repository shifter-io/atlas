### `/v1/networks/{slug}?kind=` (the network page)

Besides the summed totals and places above, a network's answer carries what
`/v1/providers/{slug}` used to, without its long lists:

- `profile`: the Provider's presentation (`source`, `slug`, `name`,
  `kinds`, `primaryKind`, `hqCountry`, `hqCity`, `founded`, `useCases`, `website`, `products`, `measuredProduct`, `score`,
  `reviews`, `framework`) and the category's measured blocks as in
  `productMeasurements.<kind>` (`pool`, `performance`, `pricing`, `trust`,
  `targets`, `ipSamples`, `incidents`, `overlap`) plus `tileRanks.<kind>`, with
  its own `na` (the profile's null paths, such as `pricing.listRate`) and
  reasons (api/answers/README.md, "Missing data").
  Left out: `geo` and `asns` (paged by `/places`), `series` (the chart
  answers) and `countryLatencyRanks` (the place rows carry their ranks). The whole
  provider stays in `/v1/dataset`. Beside the Provider's fields (NETWORK-EXTRAS-1):
  - `score.peers`: the number its rank is out of, the rankings rows' `peers`
    (the networks of its kind with a standing rank in the range, API-PEERS-1);
    null when none has one. `score.standing {rank, peers}`: the rankings rows' `standing`
    (the framework's rank, or 1 for a scored network alone in its kind); its
    `note` ("#1 of 18 in its kind") was removed on 2026-11-13 (prose).
  - `pricing.listRate` (the cost basis, "The cost basis"), `pricing.hasTrial`
    and `pricing.trialKind` (`free`, `card`, `paid`, `credit`, `sales` or `none`): the
    rules of the rankings rows (CMP-12), null without a price or a trial text.
  - `protocol {targets}`: the ids of the category's `targets` with requests.
    Its `label` and `summary` were removed on 2026-11-14 (#991: the product is
    `measuredProduct`, its scope `/v1/meta` `scopes[]`), its `schedule` and
    `cadence` and the profile's `schedule` on 2026-11-13 (prose): the cadence is
    `/v1/meta` `scopes[].cadence`.
  - `reviews` (`count`, `verifiedCount`, `mean`, `distribution`, `verifiedMean`)
    summarises the answer's reviews (the kind's, below), plus `runVerifiedCount`,
    the reviews with verification `run_verified` ("backed by a submitted run";
    `verifiedCount` also counts `invoice_verified`). `/v1/dataset`'s provider
    `reviews` still counts every product.
- `stats`: `windowStats` of that category per range (see "Window statistics of
  a measured provider", with its per-range figures `countries` to
  `successScoreDelta`) without `success`, `availability`, `latency`, `pool`
  and `bands`, plus:
  - `ranks`: `uptimePct`, `datacenterAsnShare`,
    `valueRankAllTargets` and `listRate`, each `{rank, peers}` among the networks of the answer's
    kind in that range: the rows of `/v1/rankings?range=&kind=`, computed once
    per build (`build/ranks.go`). Ranks are competition ranks (ties share a
    rank, as `tileRanks`): uptime highest first, hosting
    share, the 8-target bill (`valueRankAllTargets`) and `listRate` (the cost basis) lowest first.
    `peers` counts the networks with a value; `rank` is null without one.
    `valueRankAllTargets` is the row's `valueRankAllTargets` with the
    `ranked` count its value component publishes (`components.value.inputs`,
    VALUE-ALL-RANK-1); in a build from before it, `peers` counts the rows of
    the kind with the API's own rank. The plain-HTTP `ranks.valueRank` is gone.
  - `alternative {slug, name, successScore, latencyP50, cheaperBy}`
    (`successScore`: the alternative's own score in the range, #898): the old
    site's pick (`provider-view.ts` `cheaperAndBetter[0]`): the first network
    of the kind's ranking (in its order) whose all-targets bill
    (`costPer1kAllTargets`) is lower and whose success rate (internal, not served) is at most 2 points
    below this network's; `cheaperBy = 1 − its bill ÷ this network's` (updated
    in place on 2026-11-13, item 14: the plain-HTTP cost before). This
    network's lower-bound bill is compared as it is (`cheaperBy` is then at
    least that); another's is never the alternative. Null when none qualifies
    (`no_cheaper_peer` in `naReasons`), this network has no all-targets bill
    (`incomplete_targets`), no list rate (`catalog`) or no run
    (`no_run_in_window`) (ALT-REASON-1).
  - `claimShare`: the range's `uniqueIps` ÷ `profile.pool.claimedPoolSize`
    (the old site's "pool vs claim"), null without a claimed pool size.
    `claimShare` can exceed 1 when more distinct IPs are observed than the
    network claims; the API does not cap it; a page may clamp its display.
  - `attemptsPerSuccess` (SUCCESS-RATE-REMOVE-1, #900; ATTEMPTS-REQUESTS-1,
    #1117): the requests one success takes in the range, its requests ÷
    successes (unrounded; 0.8 of them succeeding is 1.25): every
    non-browser request of the range, the daily tests' and the
    `generic_http`/`generic_https` pulses', so it is `ranges.<r>.requests` ÷
    `ranges.<r>.successes` and the rate every cost per success divides by
    (the window's `request_success_rate`; `success_rate` in a snapshot
    without one). It is not 1 ÷ the time-slot success rate the success
    score reads, in which every hour weighs the same however many requests
    it held. Null without a rate (the figures' reasons: `not_measured`,
    `no_run_in_window`), and `no_successes` when no request succeeded.
    Display only: no score, rank or cost reads it.
  - `na`, `naReason`, `naReasons`: the range's nulls and their reasons
    (api/answers/README.md, "Missing data").
- the network's newest `reviews` (published), `communityRuns` and
  `changelog` rows, at most 20 each (`build.RecordCap`; the lists are newest
  first), its `tape`, and `records`, the full length of each list. The
  `tape` is the newest 10 rows of each tape tab among the network's rows of
  the dataset's tape (NETWORK-TAPE-QUOTA-1), merged newest first, so at most
  40 measured rows: `census` (`daily_test_started`, `daily_test_finished`,
  `hour_released`, `census_*`), `pulse` (`pulse_*`), `incident` (`down`,
  `recovered`, `success_drop`, `latency_spike`, `block_spike` and the other
  incident kinds) and `audit` (`ip_overlap`, `new_hosting_asn`), the tabs of
  `/v1/home` `tape[]` and `/v1/events?kind=`. A tab without events has
  no rows (no padding). An editorial row (`site.tape_events`) of another
  `kind` is kept the same way, the newest 10 of its kind. The count is of
  merged rows (EVENTS-MERGE-1). The build reads each network product's
  newest 10 events of every tab from the 30 days before the newest event
  (one window query partitioned by product and tab, `store.Inputs.TapeHeads`;
  40 for the tabs whose rows merge), so a burst of one kind (13 `ip_overlap`
  rows in a minute) never empties the other tabs. The whole history
  stays in `/v1/dataset`. Reviews, community runs and tape rows are the
  answer's kind only (NET-RECORDS-KIND): a review's and a run's product kind
  (`residential_rotating`, ...) of that category, a tape row's `product`
  equal to it. The changelog has no product and is the network's: the
  `ChangeEntry` rows of `/v1/changelog?range=30d` whose `network.slug` is the
  network (its incidents, figure moves, price changes and `site.changelog`
  rows), so the two answers never disagree; `records.changelog` counts them
  all, including any `/v1/changelog` cuts (api/answers/changelog.md).

The answer's own nulls (`network.*`, `days[]`, `ranges.*`) and its empty
`reviews` and `communityRuns` are in its `na`, with reasons; each record
carries its own `na`.

The all-networks answer has `profile: null`, empty `stats` and empty records.

Size (NETWORK-PAGE-SIZE-1, #938): every network answer is at most 180 KB, about 20 KB under
the 200 KB cap (`build.MaxAnswerBytes`), so a page nears the cap in a test and not in
production, as `/v1/home` did (#905). `TestEveryNetworkBodyFitsWithRoom`
(`api/internal/build/network_size_test.go`, fixture in `network_scale_test.go`) builds 18
networks at production's largest counts or more: 230 requested countries each with its
status, the week's 14 targets on two engines in every range and on every day's score, the
top 50 exit countries per range with 6-digit counts and an IP rank, 17 overlap peers, 35
priced plans with their catalog, 40 tape rows, 20 changelog rows and 30 incidents. It fails
when an answer (the all-networks one too) is over 180 KB or a network's is short of one of
those counts, and logs each answer's size and the largest one's bytes per top-level,
`profile` and `ranges.30d` key. On 2026-11-15 the fixture's largest answer was 165,873 bytes
(profile 70,669, ranges 35,409, tape 18,530, requestedCountryStatus 12,297, days 11,797);
production's largest, Geonode, was 128,344 bytes (profile 49,804, of which plans 15,624 and
`na` 14,972; ranges 34,316; tape 18,105; requestedCountryStatus 11,833). Cheapest cuts if a
page nears the limit: the profile `na`'s per-target engine score paths
(`targets[<id>].engines.<engine>.scores.<metric>.{score,rank,rankedOf}`: 232 of Geonode's
355 paths, 11,271 bytes), which one path per null score would say; and each range's 50
country rows (about 10 KB per range; Geonode's 7d and 30d ranges were identical).

```json
{"generatedAt":"2026-11-03T09:00:00.000Z","kind":"residential","productGroups":40,"network":{"slug":"net00","...":null},
 "days":[],"ranges":{"24h":{"...":null}},
 "profile":{"source":"measured","slug":"net00","name":"Net 00","primaryKind":"residential","score":{"composite":91.4,"rank":1,"...":null,
  "peers":18,"standing":{"rank":1,"peers":18}},
  "protocol":{"targets":["generic_http"]},
  "pool":{"uniqueIps24h":1630,"...":null},"performance":{"latencyP50":1113,"...":null},
  "pricing":{"pricePerGb":4,"pricePerGbAtScale":3,"...":null,"listRate":3,"hasTrial":true,"trialKind":"card"},
  "trust":{"...":null},"targets":[],"ipSamples":[],"incidents":[],"overlap":{"...":null},"tileRanks":{"24h":{"...":null}},"na":[]},
 "stats":{"24h":{"range":{"id":"24h","...":null},"latencyP50":1113,"uniqueIps":1630,"uptimePct":99.9,"...":null,
  "ranks":{"uptimePct":{"rank":2,"peers":18},"datacenterAsnShare":{"rank":4,"peers":18},
   "valueRankAllTargets":{"rank":5,"peers":15},"listRate":{"rank":6,"peers":15}},
  "alternative":{"slug":"net04","name":"Net 04","latencyP50":1210,"cheaperBy":0.31},"claimShare":null}},
 "reviews":[],"communityRuns":[],"changelog":[],"tape":[],"records":{"reviews":0,"communityRuns":0,"changelog":0,"tape":0}}
```

