### `/v1/networks/{slug}/chart?kind=&range=`

The histories `windowStats` draws for that category and range: `success`
(`{t, score, status}`; the point's success rate `v` was removed on 2026-11-14, #900. SUCCESS-POINTS-1 (#1301): the
point's Success x/10, computed exactly as the window's `successScore`: the calculator's
rule (SUCCESS-ALL-8-1: the plain mean of the card targets' distances from the best) over
the card target tries of the trailing window ending at that hour or day, the best network the kind's
best in that hour or day, so a steady network's points read its headline; as `/v1/rankings`
`successScoreSpark` (every point since #1301), to 2 decimals. `score` is null unless
`status` is `ranked` or `partial_targets`: `no_ranked_targets` without a card target try in the
trailing window, `not_enough_data` in a snapshot from before it (until #1301 it was the point's rank
among the networks with a point then, on all its requests); "Success scores instead of
success rates"), `availability` (`{t, v}`), `latency`
(`{t, p50, p90, p99}`), `latencyUnderLoad` (`{t, p50, p90, p99}` from
`series[].latency_under_load_ms`, a point per bucket, null values where a
bucket has none or the window's latency is not `generic_http`'s alone),
`pool` (`{t, v}` distinct IPs) and `bands` (outages: `{from, to, severity, country}`,
`from` and `to` fractions of the range, `severity` an `incident_severity` code, `country`
an ISO code or null).
`t` is minutes before the build's as-of time (`generatedAt`), a held range's too
(CHART-HELD-1): a frozen range keeps the series of the build its values are from
(`measurementState.valuesAsOf`), counted back from that build's own as-of time, so the
answer adds the freeze age (`generatedAt` − that as-of time) to every `t` of `success`,
`availability`, `latency` and `latencyUnderLoad`. Each held point is drawn on the
hour or day it covers, and the time since `valuesAsOf` has no point (not a zero):
a 7d range with values as of 26 Nov 16:10, read on 30 Nov, serves its points on 20-26 Nov
and none on 27-30 Nov. `partialLast` is read on these times, so a held range's last day,
long over, is not partial. The `pool` points of a held 7d range whose 30d window is measured
are its one current series, though `currentFields` names only `outages` there (HELD-POOL-1;
a transient case: a network measured again before its 7d range lifts): it serves the current 30d window's last 7 UTC
days, 24-30 Nov in that example, each day the same value as the 30d chart and `days[]`
(null for a day without data, not the held copy's 0), and `poolPartialLast` is read on
them, so today's point is partial (API-HELD-CHART-1, #1453: it served the held copy's days
on that copy's own scale). A held 24h range, or a held range whose 30d window is held too,
keeps its own `pool` points, moved like the others. A measured range's points are
unchanged. `bands` are the current outages, already on this time base. There is one point per UTC hour
for 24h (at most 24) and one per UTC day for 7d and 30d (at most 7 and 30), the newest
partial: the calculator's series rows, each hour's or day's requests merged, its latency
percentiles from the merged histograms and its distinct IPs counted over it
(SERIES-HOURLY-DAILY-1, #1301; they were 288 five-minute points for 24h and 24-hour slots
from the window's start otherwise). `partialFirst`, `partialLast`, `poolPartialFirst` and
`poolPartialLast` mark an oldest or newest point that covers only part of its hour or day
("Partial first and last points", below). An hour or day without data has no point. There are no point labels (UNREAD-TEXT-1, #977):
a site writes "3h ago" from `t`. For `all` the series is the every-group
fleet entry's (`series[]`: `success_rate`, `latency_ms` of normal requests, distinct
`unique_ips` per bucket, buckets without requests left out); `availability`
`latencyUnderLoad` and `bands` stay empty there, since uptime is a
per-product fact and the chart reads no fleet latency under load; its `success`
points are `{t}` only, without a score.

```json
{"generatedAt":"2026-11-03T09:00:00.000Z","network":"net00","kind":"residential","range":"24h",
 "success":[{"t":1435,"score":7.75,"status":"ranked"}],"availability":[{"t":1435,"v":1}],"latency":[{"t":1435,"p50":1110,"p90":1390,"p99":3290}],
 "pool":[{"t":1435,"v":212}],"bands":[{"from":0.4,"to":0.45,"severity":"major","country":"AD"}],
 "latencyUnderLoad":[{"t":1435,"p50":1450,"p90":1770,"p99":3970}]}
```

