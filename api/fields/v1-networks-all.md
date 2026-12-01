### `/v1/networks/all`

Every network together, as one more network in the shape of
`/v1/networks/{slug}`: `network` (`slug`, `kind` `"all"`, `kinds` every tested
category, `rank`/`score` null; `name` null, `not_applicable` in the answer's `na`:
UNREAD-TEXT-1, #977; `uniqueIps`, `countries`, `latencyP50`
of the 30d range), `networks` (how many networks published a
product group), `productGroups`, `requestedCountries`, `days` and `ranges`.

- Summed over every product group, exactly: `requests`, `successes`, per day as well.
- Distinct, from the snapshot's every-group `fleet` entry of the range
  (`cohort` `"*"`, atlas `fleet_totals`): `uniqueIps` (`unique_ips`: an
  exit IP seen by several networks or requested countries counts once),
  `latencyP50/P90/P99` (`metrics.latency_ms`: the latency of normal requests
  over every group, merged as within a cohort) and each day's `uniqueIps` (the 30d entry's
  `series[].unique_ips`). A snapshot without that entry leaves them null; they
  are never a sum of the networks' figures, and the summed `ipsSum` totals are
  null here.
- Places: `exitCountries`, `lists` and the top 50 `countries` are the union of
  every network's places (so `lists.country`, `.region`, `.city`, `.asn` are the
  distinct places seen); a place row adds the networks' requests and its
  `ipsSum` adds their IPs (an upper bound, as on a network's rows).
  `/v1/networks/all/places?dimension=&range=&q=&page=` pages them.

- Targets: `targets[]`, each target's `requests` and `bandwidthMb` summed over
  every group ("Traffic per target" above).

A network's own answer has the same distinct IP fields: with one product group in
the category they are that group's (`pool.unique_ips`, `series[].unique_ips`,
and `ranges.<r>.datacenterIps`, its stats' `datacenterIps`); with several they
are null, because the groups' IPs can repeat.

**One latency per network and range (API-LATENCY-NAME-1).** A network's
`ranges.<r>.latencyP50/P90/P99` are its headline latency, the same values as
`stats.<r>.latencyP50/P90/P99`, `/v1/rankings?range=<r>` `networks[].latencyP50`
and `/v1/home` (the `generic_http` target's `latency_ms` over the country basket,
"Window statistics of a measured provider" above); a held range's are its held
copy's, as `stats.<r>`'s. Null where `stats.<r>.latencyP50` is, or without the
range's stats. Until 2026-12-01 they were the one product group's own window
`metrics.latency_ms` (a mix of every target's requests, never the basket), so one
answer served two different `latencyP50` for a range (24h: 355 vs 337 ms), and
null with several groups. Only the all-networks answer (`/v1/networks/all`) keeps
the every-group fleet latency above: it has no headline of its own.

```json
{"generatedAt":"2026-11-03T09:00:00.000Z","kind":"all","networks":18,"productGroups":720,"requestedCountries":["AA","AB","..."],
 "network":{"slug":"all","name":null,"source":"measured","kind":"all","kinds":["residential"],"rank":null,"score":null,
  "uniqueIps":4321,"countries":240,"latencyP50":1113},
 "days":[{"day":"2026-10-05","requests":120000,"successes":117700,"ipsSum":null,"uniqueIps":2210}],
 "ranges":{"24h":{"requests":4000,"successes":3925,"ipsSum":null,"uniqueIps":1630,
  "latencyP50":1113,"latencyP90":1395,"latencyP99":3292,"exitCountries":240,
  "countries":[{"key":"US","countryCode":"US","ipsSum":5100,"requests":900,"successes":880,
   "latencyP50":980}],
  "lists":{"country":240,"region":1800,"city":9000,"asn":2500},
  "targets":[{"target":"generic_http","requests":3400,"bandwidthMb":2.72},{"target":"generic_https","requests":600,"bandwidthMb":0.48},
   {"target":"amazon_pdp","requests":0,"bandwidthMb":null},{"...":null}]},"7d":{"...":null},"30d":{"...":null}}}
```

