## Removed on 2026-11-13 (item 14)

HTTP-COST-RETIRE-1 (#950). The plain-HTTP cost per 1,000 successes (one cheap
target's wire bytes, for example Geonode 0.0002) is not a network's real cost:
the all-targets cost (`costPer1kAllTargets`, `insights.valueAll`,
`cost.allTargets`, `market.spreadAll`; VALUE-ALL-1, VALUE-ALL-2,
VALUE-ALL-PARTIAL-1) replaced it, and the website no longer reads the old
fields. `TestNoRetiredHTTPCostField` (`internal/server/http_cost_scan_test.go`)
fails if any of them comes back in an answer, a list page or the dataset file.

**Removed** (no longer in any answer or the dataset file):

| Field | Where it was | Read instead |
|---|---|---|
| `costPer1kSuccess` (the network's plain-HTTP cost) | `/v1/rankings` `networks[]`; `/v1/networks/{slug}` `stats.<r>` and `profile.pricing`; the dataset file's `providers[].pricing`, `productMeasurements.<kind>.pricing` and `measuredMarket.views[].fastest`/`mostReliable.stats` | `costPer1kAllTargets` (same places: rankings rows, `stats.<r>`, `profile.pricing`) |
| `insights.value` (`rows[]`, `best`, `worst`, `spreadX`, `unpriced`) | `/v1/home` | `insights.valueAll` |
| `market.spread` (`value`, `best`, `worst`) | `/v1/home` | `market.spreadAll` |
| `cost.cheapest`, `cost.dearest`, `cost.median`, `cost.spreadX`, `cost.priced` (the HTTP summary) | `/v1/rankings` | `cost.allTargets` (the same five fields) |
| `costBasis` (the text of the HTTP basis) | `/v1/networks/{slug}` `profile.pricing`; dataset `providers[].pricing` | `costBasisAllTargets`, which itself went in the prose removal ("Removed on 2026-11-13 (prose)"): read `costPer1kAllTargets`, `priceBasis`, `basisPlanGb` |
| `wireGbPer1k` (the HTTP cost's input) | `/v1/rankings` `networks[]`; `/v1/networks/{slug}` `stats.<r>`; dataset | `bandwidthMb` / `bandwidthGb` (the traffic itself) |
| `cheapestCostPer1kSuccess`, `dearestCostPer1kSuccess`, `priceSpreadX`, `residentialSpreadX` | dataset file `totals` and `measuredTotals` | `/v1/rankings` `cost.allTargets` |
| `bills` (`all[]`, `best`, `worst`, `spreadX`) | dataset file `measuredMarket.views[]` | `/v1/home` `insights.valueAll` |
| `valueRank` (the plain-HTTP cost's rank; VALUE-ALL-RANK-1, #951) | `/v1/rankings` `networks[]`; `/v1/home` `networks[]`; `/v1/networks/{slug}` `stats.<r>.ranks` and `profile.pricing` (the catalog `site.pricing.value_rank`); the dataset file's `providers[].pricing` | `valueRankAllTargets` (rankings and home rows, `stats.<r>.ranks.valueRankAllTargets`), the rank of the 8-target bill the value component scores |

**Updated in place** (same field, new basis):

| Field | Now |
|---|---|
| `stats.<r>.alternative` (`/v1/networks/{slug}`: `slug`, `name`, `successScore`, `latencyP50`, `cheaperBy`) | the first network of the kind's ranking whose all-targets bill (`costPer1kAllTargets`) is lower, with an internal success rate (not served) at most 2 points below; `cheaperBy = 1 − its all-targets bill ÷ this network's`. A lower-bound bill (`costIsLowerBound`, VALUE-ALL-RANK-1) is compared as it is when it is this network's: a network below it is cheaper for certain, and `cheaperBy` is then at least that much; another network's lower-bound bill is never the alternative, since its true bill may be higher. Null with its reason in `naReasons` (ALT-REASON-1): `catalog` without a list rate, `no_run_in_window` without a run, `incomplete_targets` when this network's all-targets bill is null, `no_cheaper_peer` when no network qualifies (it is the cheapest of its kind in the range, or every cheaper one is worse). |

**Kept**, with why (each figure of `answer_na.go` `costFigures` included):

| Field | Why |
|---|---|
| `costPer1kSuccess` of one target: `/v1/targets` `networks[].cells.<target>`, `/v1/networks/{slug}` `profile.targets[]`, and `costRank` | one target's cost, a real meaning |
| `valueRank` (rankings and home rows, `stats.<r>.ranks.valueRank`, `profile.pricing.valueRank`) | the rank the Index Score's value component uses; issue B (#951) moves both to the all-targets cost together |
| `/v1/home` `market.cheapest`, `market.dearest` (and the dataset's `measuredMarket.views[].cheapest`/`dearest`) | the lowest and highest list rate ($/GB), not a cost per success |
| `cost.allTargets.cheapest`/`dearest` `.costPer1kSuccess`, `.median`, `.spreadX`, `.priced` | the all-targets summary: its ends' `costPer1kSuccess` holds the all-targets bill |
| `insights.valueAll` `best`, `worst`, `spreadX`, `rows[]`; `market.spreadAll` | the all-targets replacements |
| `costPer1kAllTargets`, `partialCostPer1kAllTargets`, `valueRankAllTargets` | the all-targets cost (its plain-words basis `costBasisAllTargets` went in the prose removal, below) |
| `headlinePriceRank`, `listRate`, `avgPayloadKb` | list-rate rank, the rate costs use (the cost basis since COST-BASIS-200GB-1) and the catalog's payload size: not the HTTP cost |
| `value` (`market.cheapest.value` and the other market picks) | the pick's figure; only `insights.value` went |

The internal plain-HTTP cost stays inside the build as `valueRank`'s input until #951; it is
never served.

