## Removed on 2026-11-14 (pricing codes)

PRICING-CODES-1 (#987). The website reads neither; `TestNoRemovedProseField` keeps
them out of every answer, list page and the dataset file.

| Field | Where it was | Read instead |
|---|---|---|
| `pricing.plans[].catalog.bandwidth` (`"1 TB"`) | `/v1/networks/{slug}` `profile`; dataset `providers[]` and `providers[].productMeasurements.<kind>` | the plan's `gb` |
| `pricing.plans[].catalog.period` (`"/month"`, `"one-time"`, `"/30 days"`) | the same | `catalog.billing` |

