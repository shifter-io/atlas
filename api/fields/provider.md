## Provider

| Field | Measured | N/A for measured | NaN in TS |
|---|---|---|---|
| `source` *(always present)* | `"measured"` | never | |
| `slug` | `site.providers.slug` linked by `framework_provider`, else `public.providers.id` | never | |
| `name` | catalog (`site.providers.name`: the brand's own spelling, read on its website; `api/scripts/catalog-networks.sql`), else snapshot product `name`, else the capitalised id; every answer that names a network uses this | never | |
| `kinds` | catalog, else the measured categories (headline first) | never | |
| `primaryKind` | catalog when that category is measured, else the category with the most 30d requests | never | |
| `hqCountry` *(added)* | `site.providers.hq_country`: the headquarters' ISO 3166-1 code (`LT`), PROVIDER-CODES-1 | catalog | |
| `hqCity` *(added)* | `site.providers.hq_city`: the headquarters' city, a name (`Vilnius`); null where the catalog names no city (a country alone, or a state) | catalog | |
| `founded` | `site.providers.founded` | catalog | ✱ |
| `useCases[]` *(added)* | `site.providers.use_cases`: codes of the `use_case` set (`/v1/codes`), in the network's own order, each once; `[]` with `useCases` in `na` (`catalog`) when the row has none | catalog | |
| `website` *(added)* | `site.providers.website` | catalog | |
| `products[]` | catalog rows, else one entry per measured category (`kind` = default product, `measured: true`, `url` null) plus unmeasured framework products; no `name` (UNREAD-TEXT-1, #977: `kind` is the code) | `url`: catalog (TS hard-coded Shifter's URL) | |
| `measuredProduct` | catalog if it belongs to the headline category, else the category default (`residential_rotating`, `isp_static`, `datacenter`, `mobile`) | never | |
| `productMeasurements.<category>` | one per measured snapshot category (the product with the most 30d requests when a provider has several cohorts) | as below | |
| `score.composite` / `rank` / `previousRank` | `w.scores.balanced.score` / `rank` / `previous_rank` | data (until a ready score) | ✱ |
| `score.grade` | `w.scores.balanced.grade` | data (TS used `"—"`, now `"N/A"`) | |
| `score.scoreState` / `scoredAt` *(added)* | `w.scores.balanced.state` (a code of the `score_state` set, `/v1/codes`: `ready`, `retained`, `expired`, `historical`, `incomplete`) / `scored_at` as ISO, the time of the score's value: a `retained`, `expired` or `historical` score is its last good value, from the build of `scoredAt` (EXPIRED-LASTGOOD-1). `scoredAt` is null without a value; both are null for a network without a score. The rankings and `/v1/home` rows carry the same two fields | data | |
| `score.breakdown.*` | `w.scores.balanced.components.<key>.value`; all 8 keys always present. Each is a 0–100 ratio to the best network of the same proxy kind (100 × yours ÷ best, or best ÷ yours where lower is better), computed by the framework; the raw value, the leader's value and the peer count stay in the snapshot at `components.<key>.inputs` (`{value, best, peers}`; diversity per dimension; product-level reliability/speed per target). `value` is proportional to the 8-target bill `costPer1kAllTargets` instead (methodology `[value] basis = "rank_all_targets"`, VALUE-ALL-RANK-1; since VALUE-FAIL-1, the owner's choice of 2026-11-18, `50 + 50 × log(median ÷ bill) ÷ log 4` kept between 0 and 100, the median being the bills' of the N networks of its kind and range with one: the median bill scores 50, each halving of a bill adds 25 points, 4 times cheaper or dearer than the median is 100 or 0, equal bills score the same; until then 100 × (N − rank + 1) ÷ N); the network's `valueRankAllTargets` is still its place among those N; null without a price (not counted in N). A network with no success on a card target is still priced and ranked, by a lower bound ("The lower-bound bill" below). Its inputs are `{value (the cost basis $/GB), cost_per_1k_all_targets, partial_cost_per_1k_all_targets, targets_counted_all_targets, missing_targets_all_targets, cost_is_lower_bound, browser_window, carried_over_all_targets, stale, filled_targets (each card target costed from a longer range, `[{target, range}]`, VALUE-FILL-1), page_bytes_all_targets (each card target's standard page, VALUE-FAIL-1), rank, ranked (N), peers}`; the API serves the bill, its figures and the rank from them (a build from before VALUE-ALL-RANK-1, without `cost_is_lower_bound`, gets the API's own `billOver` bill and rank) | data | ✱ |
| `pool`, `performance`, `pricing`, `trust`, `targets`, `series`, `ipSamples`, `incidents`, `geo`, `asns`, `overlap` | the headline category's measurement | as below | |
| `reviews` (summary) | computed from `site.reviews` (`summariseReviews` of the website's `scripts/generate-demo-data.ts`, in the old `proxy-index-api` repository's history before the website was removed) | `mean`, `verifiedMean` when there are no (verified) reviews (the generator wrote 0) | ✱ |
| `framework` *(added)* | `{provider: public.providers.id, products: [public.products.name]}` | | |
| `na` *(added)* | | | |

