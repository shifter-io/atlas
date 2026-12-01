#### Partial first and last points (FLEET-POOL-SERIES-4)

Each chart answer carries four values-only flags (the series keep their shape):
`partialFirst` and `partialLast` for `success`, `availability`, `latency` and `latencyUnderLoad`
(their points are the window's UTC hours or days), `poolPartialFirst` and `poolPartialLast` for
`pool`. A `…Last` flag is `true` when the newest point's hour or day holds the build's as-of time,
so it covers only its `t` minutes (today's day in a 7d chart built at 19:10 covers 1,150 of
1,440 minutes, and the line drops there): the website marks it or leaves it out. A `…First` flag
is `true` when the oldest point with data has only empty points before it in the range, so the
data started (or resumed) during that hour or day (production: a network's 14 Nov holds only the
hours from about 17:30). A range whose first point already has data reads `false`, even on the
one day the data's first day is the range's first day: the series has no finer time. The 24h
`pool` of released hours reads `false` for both: each point is a whole hour's estimate (its
first released hour too, even when the data started during that hour), and the current hour has
none. `/v1/networks/all/chart` serves only the fleet's hours or days with requests: its
`…First` flags come from the fleet's series (those without requests count as empty), its
`…Last` flags from the newest point it serves (an empty current day leaves yesterday's whole
point unflagged), the pool's the same. `market.uniqueIpsCurve`
has `partialFirst` and `partialLast` with the same meaning for its 7d and 30d days (`false` for
its rolling 24h points). API-only: no recount.

The calculation counts each closed slot's span once, after the slot closes, and remembers it
with the series' day slices (`calculated_distinct`); the spans ending at the as-of time (the
24h window itself and today) are the IPs last seen since they started
(`calculated_ip_last_seen`, the same read as the range totals). So an hourly build counts one
span of 24 hours (about 3 s on production), and the first build after a UTC midnight one day.

