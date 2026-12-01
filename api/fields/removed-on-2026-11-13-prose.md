## Removed on 2026-11-13 (prose)

API-PROSE-REMOVAL-1 (#962). The English sentences the API once served (taglines,
claims, verdicts, notes, labels of ranges, scope text) are gone: the website
builds every line from codes and values since its commit 168c7957.
`TestNoRemovedProseField` (`internal/server/prose_scan_test.go`) fails if any of
them comes back in an answer, a list page or the dataset file;
`TestNoRemovedProseFieldLive` runs the same scan on a served URL
(`SITEAPI_SCAN_URL`).

**Removed** (no longer in any answer or the dataset file):

| Field | Where it was | Read instead |
|---|---|---|
| `tagline`, `claim`, `verdict`, `strengths`, `weaknesses` | `/v1/networks/{slug}` `profile`; `/v1/home` and `/v1/rankings` `networks[]` (`tagline`); dataset `providers[]` | the measured figures (`score`, `successScore`, `uniqueIps`, ...) and `claimed`, `claimedPoolSize`, `claimShare` |
| `schedule`, `protocol.schedule`, `protocol.cadence` | `profile` (`schedule`, `protocol`); `/v1/home` `networks[]` (`schedule`) | `/v1/meta` `scopes[].cadence` |
| `latencyNote` | `/v1/home` and `/v1/rankings` `networks[]`; `stats.<r>`; dataset `measuredMarket.views[]` | `latencyTarget`, `latencyUnderLoad` |
| `priceLabel` | rankings rows; `profile.products[]`; dataset | `pricePerGb`, `pricePerGbAtScale` |
| `trial` (the text) | `/v1/rankings` `networks[]` | `trialKind`, `hasTrial` (the profile's text went on 2026-11-14, #991) |
| `stickinessAdvertised` | rankings rows; `profile.trust`; dataset `providers[].trust` | nothing (`stickinessHoldRate` stays) |
| `costBasisAllTargets` | `profile.pricing`; dataset `providers[].pricing` | `costPer1kAllTargets`, `costIsLowerBound`, `priceBasis`, `basisPlanGb` |
| `products[].note`, `pricing.plans[].note`, `pricing.plans[].catalog.features`, `pricing.plans[].catalog.poolDescription` | `profile`; dataset `providers[]` | the plan's numbers |
| `score.standing.note` | `profile.score.standing` | `standing.rank`, `standing.peers` |
| `incidents[].scope`, `incidents[].summary` (also `changelog[].incident`) | `profile.incidents[]`; `/v1/changelog` `entries[].incident`; dataset `providers[].incidents[]` | `countryCodes`, `countries`, `severity`, `ongoing`, `durationMinutes`, `impact` |
| `title`, `detail`, `value` of a tape or event row | `/v1/home` `tape[]`; network `tape[]`; `/v1/events` `events[]`; dataset `tape[]` | `event`, `country`, `values` |
| `scoreDefinitions` | `/v1/home`, `/v1/rankings`, `/v1/meta` | nothing (website copy) |
| `profiles[].description` | `/v1/home`, `/v1/rankings`, `/v1/meta` | `profiles[].id` |
| `range.label`, `range.bucket`, `range.resolution`, `range.phrase` (and `ranges[]` of `/v1/meta`) | `stats.<r>.range`; `/v1/meta` `ranges[]`; dataset `measuredMarket.views[]` | `id`, `days` (`short` and `axis` went too: "Removed on 2026-11-14 (time labels)") |
| `basis` | `/v1/networks/{slug}/pricing-history` | nothing |
| a network item's `subtitle` | `/v1/search-index` | nothing: the endpoint is removed (SEARCH-NEUTRAL-1, #981) |
| `headline`, `detail` of a catalog row | dataset `changelog[]` | `title`, `detail` codes (below) |
| a scope's `label`, `summary`, `rationale` and its `cadence` and `geoCoverage` sentences (META-SCOPES-CODES-1, #966) | `/v1/meta` `scopes[]`; dataset `scopes[]` | `scopes[].id`, `cadence` (numbers), `geoCoverage` (a code), `countries` (below) |
| `labels` (`success`, `availability`, `latency`, `latencyUnderLoad`, `pool`: "23h 55m ago") (UNREAD-TEXT-1, #977) | `/v1/networks/{slug}/chart`, `/v1/networks/all/chart` | each point's `t` (minutes before `generatedAt`) |
| an outage band's `label` ("major · AD") (#977) | chart `bands[]`; dataset `measuredMarket.views[].fastest.stats.bands[]`, `.mostReliable.stats.bands[]` | `bands[].severity` (an `incident_severity` code), `bands[].country` (ISO code) |
| an AI source's `label` ("AI answers: ChatGPT") (#977) | `profile.targets[].sources[]`; dataset `providers[].targets[].sources[]`, `providers[].productMeasurements.<kind>.targets[].sources[]` | `sources[].target`, named by `/v1/targets` |
| a product's `name` ("Residential") (#977) | `profile.products[]`; dataset `providers[].products[]` | `products[].kind` |
| the all-networks `network.name` ("All networks"): now null, `not_applicable` (#977) | `/v1/networks/all` | `network.slug` (`all`) |

**Changed in place**:

- A changelog entry's `title` and `detail` became codes here (`title.key`,
  `detail.key` and their `params`); they were removed on 2026-11-14 with `delta`
  and `unit` ("Removed on 2026-11-14 (changelog text)"): an entry's `event` and
  `values` say the same (api/answers/changelog.md, "Event codes").

- `/v1/meta` `scopes[]` are codes and numbers (META-SCOPES-CODES-1, #966): `id`,
  `targets` (ids), `countries`, `cadence` `{dailyTestsPerNetworkCountryPerDay,
  browserTriesPerTargetPerDay, pulseIntervalMinutes}`, `geoCoverage` `{code,
  countries}` (`all_usable_countries`, `provider_inventory`, `restricted`) and the
  four booleans; the shape and an example are in `api/answers/meta.md`. Each null
  has its reason in the scope's `naReason`/`naReasons` (#994): `not_measured` for
  the countries of a scope no published network measures, `no_pulse_fleet` for the
  pulse interval of a snapshot without pulse batches, `catalog` for an unknown
  `geo_coverage` or an empty boolean.

**Kept, the website reads them**: only the names, ids and codes kept by rule: `name`,
`providerName`, a plan's own name, region, city and ASN names, the catalog's own `pool`
and `tier` (country names went with PLACE-CODES-1, below). Gone since:
`targets[].passCondition` and `profiles[].label` with #989, `category` became a code
("Removed on 2026-11-14 (target text)"); the plan catalog's `period` and `bandwidth` with
#987; the home's series `labels` and the range `axis` and `short` with #988 ("Removed on
2026-11-14 (time labels)"); `hq`, `profile.bestFor[]`, `profile.pricing.trial`,
`profile.protocol.label` and `.summary` and `trust.leakChecks[].detail` with #991
("Removed on 2026-11-14 (profile text)").

**The English guard** (ENGLISH-GUARD-1, #976): `TestNoEnglishInAnswers`
(`internal/server/english_scan_test.go`) reads every string of the same bodies,
the error answers and `/healthz`, and fails on a sentence, a written-out number,
a relative time or a display word outside the name fields. The English still
served is listed, with the task that removes it, in
`internal/server/testdata/english-pending/`; each task deletes its lines.
`TestNoEnglishInAnswersLive` runs it on a served URL (`SITEAPI_SCAN_URL`).

