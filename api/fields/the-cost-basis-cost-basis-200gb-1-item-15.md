### The cost basis (COST-BASIS-200GB-1, item 15)

Every cost is priced at one rate per network, its **cost basis**: the price of its first plan of
200 GB or more. The owner's rule (2026-11-13):

1. The network's standard rotating residential product (#927). Automatic discounts count; a code
   the buyer must type does not.
2. The smallest published plan with at least 200 GB, billed monthly (30-day plans included) or
   pay as you go; when both exist at that size, the plan listed first on the pricing page
   (PRICE-BASIS-FIXES-1, 2026-11-13; it was the cheaper of the two). Annual commitments do not
   count.
3. Without a published plan of 200 GB or more: the network's largest published plan with a stated
   GB.
4. A custom or "contact us" tier (a quote, such as IPRoyal's "Custom plans (from 10 TB)" or an
   "as low as ..., get a quote" rate without a plan size) counts nowhere: not the basis, nor
   `pricePerGbAtScale`, the served plans or the pricing history
   (PRICE-BASIS-FIXES-1).

The calculation reads it from the `metric_evidence` metrics `price_per_gb_basis` and
`price_basis_plan_gb` (written by `scripts/pricing_handoff.py` into
`configs/pricing/<slug>-residential.json`) under the methodology's `[value] price =
"first_200gb_plan"`, and publishes `products[].pricing.basis_per_gb`, `basis_plan_gb` and
`price_basis` (`first_200gb_plus` when the plan has 200 GB or more, else `largest_below_200gb`).
A network without that evidence is unpriced: its value component is null with the reason
`no_basis_price`, never priced at another rate.

The API serves the basis as `listRate` ("the rate costs use": rankings rows, `profile.pricing`,
`ranks.listRate`), with `priceBasis` and `basisPlanGb` beside it on the rankings rows, the network
page's and the dataset's `pricing`, and `insights.valueAll.rows[]`. It prices every cost:
`costPer1kAllTargets` and the partial and lower-bound bills, `valueRankAllTargets` and the Index
Score's value component, `insights.valueAll`, `cost.allTargets`, `market.spreadAll`, the cheaper
alternative and each target's `costPer1kSuccess` (`/v1/targets` cells, `profile.targets[]`). There
is no separate basis price field: `listRate` changed meaning in place. The displayed prices do not
change: `pricePerGb` (the smallest paid plan), `pricePerGbAtScale` (the lowest rate),
`headlinePriceRank` (ranked on `pricePerGbAtScale`, else `pricePerGb`), the market's `cheapest`
and `dearest` and the pricing history.

`availability` is the per-bucket fractional availability history, mapped from
the snapshot's `windows.<range>.series[].uptime` without interpolation. Buckets
are five minutes for 24h and one day for 7d/30d. The calculator unions and clips
recorded outages per country, using countries with a started census/pulse run
or an active outage in that bucket. Buckets without monitoring evidence, and
older snapshots without this field, remain null. The shared Availability metric
card displays this series for every tested product category.

