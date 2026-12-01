## Removed on 2026-11-14 (profile text)

PROFILE-TEXT-REMOVE-1 (#991). The network page's provider facts hold no English
but the network's own names and what users wrote: the website writes them from
codes and numbers (its commit fd82dbd7, its switch W4).
`TestNoRemovedProseField` (`internal/server/prose_scan_test.go`) keeps them out of
every answer, list page and the dataset file.

**Removed**:

| Field | Where it was | Read instead |
|---|---|---|
| `hq` (`"Vilnius, Lithuania"`) | `/v1/networks/{slug}` `profile`; dataset `providers[]` (and its `pages`) | `hqCountry`, `hqCity` |
| `bestFor[]` (`"Web scraping"`) | the same | `useCases[]` (`use_case` codes) |
| `protocol.label` (`"Rotating residential"`), `protocol.summary` | `/v1/networks/{slug}` `profile` (and dataset `pages`) | `profile.measuredProduct`; the scope's `/v1/meta` `scopes[]` |
| `pricing.trial` (the text, `"3-day free trial (100 MB)"`) | `/v1/networks/{slug}` `profile`; dataset `providers[]` and `providers[].productMeasurements.<kind>` | `trialKind`, `hasTrial`, `trialPrice`, `trialCredit`, `trialGb`, `trialDays`, `trialNeedsCard` |
| `trust.leakChecks[].detail` | the same | `trust.leakChecks[].name`, `.passed` |
| `verificationLabel` (`"Invoice verified"`) | `/v1/networks/{slug}/reviews` `rows[]`; `/v1/networks/{slug}` `reviews[]`; dataset `reviews[]` (and its `pages`) | `verification` |
| `monthlySpend` (`"$100"`) | the same | `monthlySpendMin`, `monthlySpendMax` |
| `region` (`"eu"`) | `/v1/networks/{slug}/runs` `rows[]`; `/v1/networks/{slug}` `communityRuns[]`; dataset `communityRuns[]` (and its `pages`) | `country` |

**Changed in place**:

- A review's `useCase` is a `use_case` code (`web_scraping`; `/v1/codes`), read
  from `site.reviews.use_case` (any case, spaces and hyphens as underscores); null
  (and in the review's `na`) when the text is no code.
- A community run's `rejectionReason` is a `run_rejection_reason` code
  (`too_few_requests`, `collector_outdated`, `duplicate`, `inconsistent_results`,
  `other`), read from `site.community_runs.rejection_reason` the same way; a reason
  that is no code is `other`; null when the run has none (null by contract: only
  rejected runs have one).
- A plan's `name` (`pricing.plans[].name`) is the network's own plan name
  (`"Starter"`, `"Spark"`, `"Intro"`) or null, never our description (`"Billed monthly
  2 GB"`, `"Pay as you go"`; `"Intro (new customers, one-time)"` is now `"Intro"`); a plan's
  `catalog.pool` is the network's own pool name (`"Full Geo"`, `"Premium
  residential"`) or null, never a list of kinds (`"Residential rotating"`): the
  kinds are `catalog.poolKinds`. Both nulls are listed in `na` with the reason
  `not_named_by_provider` (the provider's page gives the plan no name, or names no
  pool; PLAN-NULL-REASON-1, #1060: no longer null by contract, so no field is empty
  without a reason).
  `api/scripts/pricing-<slug>.sql` write them; `scripts/pricing_handoff.py` keeps
  the rule for the next price check.

