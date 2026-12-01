## Payload v4 (network summaries) (API-SUM-1)

A build whose head has `schema_version` 4 and `networks` (atlas calculated
contract K9) is read from its head and its network lists (contract K10) only: no
product part and no group list. The head is read without its `parts` count, its
`overlap` rows (a network's are its windows' `overlap.peers`) and its per-cohort
`fleet` rows; the every-group `fleet` entries (cohort `*`) stay. That is the head's
`api_head`, stored when the build is published (calculated v14); a build published
before v14 has none, and the API builds the same head from its stored one. The API serves
no build before v4: while the current build is older, every data route answers
503 (error `unavailable`, `reason` `payload_before_v4`) and `/healthz` has
`status` `unavailable` and `reason` `payload_before_v4` (README, "Endpoints").

Each network entry is served as one product group of the payload, so every answer
keeps its fields and rules. Per network and proxy kind there is exactly one group:

| Field the build reads | From the network entry |
|---|---|
| `id`, `cohort` | As published: `<provider>:<kind>:network`, `network` (incident ids `outage:<id>:…` carry it) |
| `product_id`, `provider`, `name`, `kind`, `product`, `census`, `pricing`, `outages` | As published (the headline product's) |
| `criteria.country` | The one requested country when `requested_countries` has exactly one, else null |
| A window's scalars, `metrics`, `uptime`, `pool` figures, `targets`, `series`, `scores.balanced`, `success_delta`, `latency_day_delta`, `estimated`, `overlap` shares | As published |
| `breakdowns.country`, `pool.countries_breakdown` | Every country row of the window's network list |
| `breakdowns.city_asn` | Every City × ASN row of the list |
| `pool.asns_breakdown` | The 50 ASN rows with most IPs (most IPs first, then Python's `str()` order) |
| Region, city and ASN place rows (`/places`, place ranks, country pages) | Every row of the list, read whole |
| `breakdown_entries` | The list's row counts |
| The snapshot's 30d `overlap` rows (`overlaps` of the ownership card) | One row per pair of networks of a kind and window, from `overlap.peers`, with cohort `network`; peers with equal shared IPs keep the networks' order, then their `overlap.peers` order |

A list row keeps IPs, requests, successes and p50 only: `observations`,
`challenges`, `blocks`, `p90` and `p99` of these rows are null (no answer reads
them).

