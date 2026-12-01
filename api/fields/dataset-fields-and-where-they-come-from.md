# Dataset fields and where they come from

Every field of `/v1/dataset` (the website's `Dataset`, `src/lib/types.ts` in the website repository) with its
source. The columns are:

- **Measured** (or **Source**): where a provider gets it. There are no demo
  providers: the four design fixtures (`is_demo` rows, once loaded by `seed-demo`)
  are gone, and `is_demo` rows left in a database are never read. Snapshot paths
  are relative to the provider's product in the published calculation (`public.calculated_snapshots.payload`
  via `public.current_calculation`). `w` is `windows["30d"]` and `day` is
  `windows["24h"]`.
- **N/A for measured**: whether the field is null for a real provider with a
  published snapshot.
  - **always**: no source exists yet.
  - **catalog**: null until the named `site.*` column is filled.
  - **data**: null only when the snapshot has no value.
- **NaN in TS**: marked ✱ where `src/lib/presentation.ts` / `window.ts` use `NaN`
  (the site's internal unavailable sentinel). In JSON those values are `null`, as
  `JSON.stringify(NaN)` is. The site's loader (`src/lib/site-api.ts`) turns a `null`
  in a numeric field back into `NaN`, except the `number | null` fields listed under
  "Null by contract" (and `claimedPoolSize`), and leaves `framework`
  and `snapshot` as published. Every formatter in `src/lib/format.ts` shows both
  `null` and `NaN` as `N/A`.

General rules:

- Every field is always present. Missing → `null`. Lists are never `null`; an empty
  list a measured provider never collected (plans, IP samples, leak checks, price
  history, best-for...) is listed in `na`. `incidents` is the exception once the
  snapshot publishes outages (v2): an empty list there means no outage, so it is
  not N/A.
- Times (CONSISTENCY-1, #982): every time in every answer, list page, events answer,
  `/healthz` and the dataset file is RFC 3339 in UTC with `Z` and milliseconds
  (`2026-11-11T14:09:42.371Z`, `snap.JSISO`; the snapshot's and the database's times are
  rewritten to it, to the millisecond); date-only fields (`checkedAt`, `invoiceMonth`)
  stay `YYYY-MM-DD`. `/v1/events` `since` still reads every ISO form; a `since` of whole
  milliseconds stands for the end of its millisecond, so polling since the newest `at`
  never returns that event again. `TestEveryTimeHasOneForm` walks every body.
- `na` paths: dots for object keys, `[]` for array elements, `targets[<id>]` and
  `products[<kind>]` for keyed lists, `productMeasurements.<category>.…`.
- Null by contract (never in `na`, except in the page answers, which list
  them with a reason code: MEASURED-FIELDS-1, below):
  - `pricing.plans[].gb` / `.ips`: per-IP / per-GB plans.
  - `framework` for a catalog row not linked to a framework provider.
  - tape `at` for non-measured rows.
  - tape `country`, `region`, `target`, `severity` (an event without one, every
    editorial row) and every null in a tape or event row's `values`.
  - review `invoiceMonth`, `linkedRunId`, `providerReply`.
  - community run `rejectionReason`, `overlapShare`.
  - changelog `providerSlug`, `providerName`, `delta` for fleet-wide entries.
  - a `ChangeEntry`'s nulls (`/v1/changelog` and the network answer's
    `changelog[]`): `network` of a fleet-wide entry, `incident` of every other kind, and
    an incident's `impact` and `durationMinutes` (null
    while ongoing). The shape is the website's `ChangeEntry`, which has no `na`
    (api/answers/changelog.md); the network answer lists them in its own `na`
    (`changelog[].incident`, ...) with `not_applicable`. A null in an entry's
    `values` (CHANGELOG-VALUES-1) has its reason in the entry's own
    `naReasons` (`{"values.plan": "not_published"}`, `catalog` for a
    `site.changelog` row's), and the network answer lists it with the same code.
  - an incident's `endedAt` while `ongoing` (`profile.incidents[]`, every
    changelog `incident`).
  - target `group` for a target that is not a source of a group target.
  - `scoreWeight` (`/v1/meta` and `/v1/targets` `targets[]`) of a target the browser
    overall does not weigh: an HTTP target (`generic_http`, `generic_https`) or a
    catalog-only one. A browser target without a weight is listed (API-NA-3).
  - In the page answers (api/answers/README.md, "Missing data"), the network
    profile lists each plan's null `gb`, `ips`, `catalog.tier` and `audience` by
    the plan's index (`pricing.plans[3].ips`; by its name before PRICING-CODES-1):
    `not_applicable` for a plan without an IP count (sold by GB), a per-IP plan's
    `gb` and an untiered pool's `tier`, `catalog` for a plan sold by GB without a
    GB amount and for a plan without an audience; the trial numbers' nulls
    (`pricing.trialPrice`, ...) with `not_applicable` without a trial
    (`trialKind` `none`), for a credit's `trialGb` and for the `trialDays` of a
    trial in numbers (no time limit), else `catalog`; and a null
    `observedDays` (stats, rankings rows) is listed with `history_covers_range`,
    or `no_run_in_window` without a run.
  - page answers: an overlap
    row's `likelyUpstream` and the home's `insights.exclusivity[].upstream`
    without a reseller signature, the all-networks answer's `profile`, and a
    browser score's `score`, `rank` and `rankedOf` (and a target's
    `scoreStatus.<engine>.rankedOf`) unless its `status` is `ranked`.
- Browser targets' fields (`outcomes`, `pageLoadP50`/`P90`, `sources`, `engine`, `engines`, `scores`) are written
  only on browser targets' entries; a network target's entry has exactly its
  older fields (see "Browser targets" below).
- Reasons for every N/A path are in `/v1/coverage` (`build/na_reasons.go`
  `reasons`): a reason code and the `source` that would fill it (a `site.*`
  table or column, `public.targets`, `snapshot` or null; COVERAGE-REASONS-1).
  The page answers added from Phase 3 also give each path a reason code
  beside their `na` (`naReason`, `naReasons`; api/answers/README.md, "Missing
  data").
- `/v1/coverage` `summary` counts the report (`build.go` `coverage`; API-DOCS-1):
  `providers` (the dataset's providers), `providersBySource` (those providers by their
  `source`: `{"measured": n}`, every provider being measured; the key is there with 0 when
  there is none), `naFields` (every N/A path of the report: the dataset's own, each
  provider's, target's, scope's and profile's, plus each record set's `naCount`),
  `naFieldsBySource` (the providers' N/A paths alone, by provider `source`, with the same
  `measured` key) and `snapshotPublished` (the dataset's `snapshot.available`: false while
  no calculation is published). `/v1/coverage/{slug}` has no summary.
- An empty Index Score says why (SCORE-REASONS-1): `score`, `grade`, `rank`
  and each `breakdown.<component>` have the code of the calculator's reason
  (`scores.balanced.reasons`, `components.<component>.reason`), the first of:
  `no_pulse_tests` (no finished pulse tests, so no uptime), `few_successes`
  (no pulse slot with enough successes for the speed, SPEED-PULSE-1),
  `no_load_test` (no load test for the speed, in snapshots before
  SPEED-PULSE-1), `required_target_missing` (a required target
  has no ready result), `no_price_evidence` (no verified price per GB, so no
  value), `few_requests` (too few requests), `low_time_coverage` (the
  requests cover too little of the window) and `expired` (the measurements
  are too old). `catalog` and `no_run_in_window` come first;
  `insufficient_data` is left for a reason none of these match.

