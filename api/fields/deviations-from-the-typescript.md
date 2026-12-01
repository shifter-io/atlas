## Deviations from the TypeScript

The Go port differs from the website's `presentation.ts`, `window.ts`,
`overview.ts` and `tape.ts` only in these ways. A parity test enforced them while
the website lived in the old `proxy-index-api` repository; it went with the website.

1. **Placeholders become null.** For measured providers, `hqCountry`,
   `pricing.model`, `trust.kycVerified`/`consentDisclosed`,
   `products[0].url` and `score.grade` are null (and listed in `na`)
   instead of presentation.ts's placeholder copy or Shifter-specific constants. A
   `site.*` catalog value fills them.
2. **Series ages are minutes.** presentation.ts computes `t` as milliseconds / 60
   (1,000× too large). The `SeriesPoint` contract and `window.ts` use minutes, so
   the API publishes minutes.
3. **No leaked `kind`/`product` on measured providers.** presentation.ts spreads
   the measurement into the provider. The API keeps the Provider contract
   (`primaryKind`/`measuredProduct`).
4. **Snapshot overlap is mapped.** `overlap.exclusiveShare`/`sharedShare`/`overlaps`
   come from the snapshot instead of being left unavailable.
5. **`pow`-derived values may differ in the last bit.** In practice that is
   `windowStats.churnRate` for 7d/30d. JavaScript `**` uses the platform libm,
   so the site itself differs across platforms. The tolerance is 1e-14 relative.
6. **The score breakdown has all 8 keys** (null when the snapshot has no such
   component). presentation.ts copies only the components present.
7. **Several products per provider** become one provider with one
   `productMeasurements` entry per category. presentation.ts emits one provider per
   snapshot product, so a provider with two products would get two entries with
   the same slug.
8. **The tape is merged.** `Dataset.tape` holds the measured events from
   `public.test_events` first, then the editorial `site.tape_events` rows (what
   `LiveTape.astro` shows).
9. **Search.** The website's palette is its own (`search.json.ts`):
   `/v1/search-index` is removed (SEARCH-NEUTRAL-1, #981), and `/v1/search`
   answers typed items (`type`, `id`, `name`) of the residential networks and
   the card targets, with no English: no group, title, subtitle, keywords,
   meta, link, icon, command, page or action item.

`measuredTotals` uses the same fields as `totals`, aggregated by the API over
every provider without the record counts (with the demo fixtures gone, every
provider is `source = "measured"`).

`measuredMarket` supplies the All market panel without simulated inputs: three
window views with measured requests, pool sizes, latency, success, observed wire
bytes, history and price picks; `authenticity` is the exit-IP-weighted country
match and `targetCount` counts framework targets. Missing measurements stay null.
A view's `fleet.bandwidthGb` is the sum over the networks' headline windows of
`(metrics.bytes_up + bytes_down) ÷ 10⁹` (decimal GB, see "Bandwidth" below),
the same figure as `/v1/home` `market.bandwidthGb`.

Measured `WindowStats` `successScoreDelta` (from the internal success change) compares the closing
fifth with the opening fifth of observed samples in the selected window. Finer
24-hour history replaces overlapping daily buckets; missing samples are omitted.
Success is a percentage-point difference. Two observations are required.

`latencyDeltaPct` (LATENCY-DELTA-24H-1, LATENCY-DELTA-PERIOD-1) compares whole days
instead: every country has one daily test a day at its own hour, so only a whole day holds
every country. It is the headline latency p50 (the pulses' latency of normal requests;
HEADLINE-PULSE-1; the latency under load never enters it) by the headline's rule,
LATENCY-BASKET-1 (since LATENCY-DELTA-1, #1386; before, the pooled latency of the countries the
pulses tested): each period's mean over the basket countries of the network's p50 in each, a
basket country it has no p50 in during that period counting as the slowest network's of the same
kind there in the same period, so the change follows `latencyP50`. A timeout counts at its run's
limit, as in every latency (TIMEOUT-LATENCY-1). It compares that p50 of the last whole UTC day against the day before it (24h), of the last 7 whole UTC
days against the 7 before them (7d), and of the last 30 against the 30 before them (30d), in
percent at 1 dp, positive when slower. The calculator makes it once a day at 03:00 UTC, after
the last daily tests of the day before have finished, over the whole days before that hour
(snapshot: each window's `latency_day_delta`, its `days` the two periods,
`calculated/latency_days.py`), so every build of a day serves the same value and a
half-tested day never makes one. Each period passes the figure's own rule (time slots with
`min_latency_successes` successes) and has at least 90% of the countries tested over the two
periods, each with `min_latency_successes` successes in it. Otherwise it is null with the
`naReasons` code `needs_two_days` when the network has no test before the earlier period (it
is new), or `day_not_covered`; `not_published` from a calculation before it.

A range always compares the longest whole periods the network's own data allows
(LATENCY-DELTA-FALLBACK-1): when its two periods do not pass, 30d compares the last 7 whole
days with the 7 before, and 7d or 30d the last whole day with the day before (the 24h rule).
So a network with under 14 days of tests shows the day rule in 7d and 30d, from 14 days the
7-day comparison in 7d and 30d, and from 60 days the 30-day comparison in 30d. Each network
falls back on its own history. LATENCY-ALWAYS-1 (the owner's rule: always a value): a pair of
periods that fails only the 90% country rule (one day or week partly tested, such as one network's
15 Nov 2026 with its 15:00 hour excluded: 159 countries against 205) is compared on the
countries tested in both periods, each with `min_latency_successes` successes, both p50s made of
only their rows, when those are at least half of the countries tested over the two periods and
at least 5 (`COMMON_SHARE`, `COMMON_MIN`), before the next shorter periods (the other basket
countries at their penalty in both); the basis stays the periods' (`day`, `week`). The 30-day
comparison has no such step: it falls back to the weeks. When no pair gives a
value, the network keeps the last value computed for it (the current build's, carried on build
after build, `calculated/latency_carry.py`) with its own basis; `latencyDeltaAsOf` is the last
UTC day (`YYYY-MM-DD`) the compared periods cover: the day before the calculation's day for a
fresh value, earlier for a carried one. The value is null only when the network never had one,
with the day rule's reason (`needs_two_days`, `day_not_covered`), always in
`naReasons.latencyDeltaPct` (never folded into the entity's `naReason`, #1296); then
`latencyDeltaBasis` and `latencyDeltaAsOf` are null with the same reason. `needs_two_periods`
comes only from a snapshot calculated before LATENCY-DELTA-FALLBACK-1. `latencyDeltaBasis` beside it names the
periods compared: `day`, `week` or `month` (`/v1/codes` set `latency_delta_basis`), null when
`latencyDeltaPct` is null (with its reason) or does not come from this rule (a network
without a snapshot product). It is served wherever `latencyDeltaPct` is: `/v1/rankings` and
`/v1/home` `networks[]`, `/v1/networks/{slug}` `stats.<r>` and the dataset file, and so is
`latencyDeltaAsOf`. The
calculator reads 30 days of raw rows, so the 30-day comparison takes the 30 days before them
from its per-day latency store (LATENCY-DAY-STORE-1, `calculated/latency_store.py`, filled
from the raw rows since its first calculation): a network live since 14 Nov 2026 gets its
first on about 13 Jan 2027, and its first 7-day comparison on about 28 Nov 2026. Each stored
day keeps each basket country's latency (calculated v24, `calculated_latency_country_days`,
`calculated/latency_month.py`); a period holding a day stored before v24 has no 30-day value,
so 30d shows the 7-day comparison until 30 days after the v24 deploy. The
changelog `performance` entries compare the same two periods, their `values.basis` the same
code.

