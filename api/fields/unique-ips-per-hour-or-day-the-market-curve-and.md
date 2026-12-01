### Unique IPs per hour or day: the market curve and the chart pool (FLEET-POOL-SERIES-1)

`/v1/home` `market.uniqueIpsCurve` (`{values, times, partialFirst, partialLast}`) is the fleet's distinct exit
IPs, every IP of every network's counted runs once however many networks saw it (a set union,
the snapshot's every-group fleet entry `*` `ip_slots`), over the whole window:

- **24h: the pool size over the trailing 24 hours at each hour** (FLEET-POOL-SERIES-3, the
  owner's decision of 17 Nov 2026). Each of the 24 points stands for a UTC clock hour and counts
  the distinct IPs of the 24 hours that end at that hour's end; the newest, the current hour,
  ends at the as-of time, so it is the range's own `market.uniqueIps`. A point is not the IPs of
  that hour's tests: each network x country is tested once a day at its scheduled hour, so a
  per-hour count followed the test schedule (production, 16 Nov: 1.2 M at 19:00, 25 k at
  05:00), while every 24 hours hold each country's test once. The line moves when the pool
  grows or shrinks.
- **7d and 30d: one point per UTC day** (7 and 30), the distinct IPs of that day; the newest is
  today, unfinished.

`times` is each slot's start in minutes before the build's as-of time. The last slot is the
hour or day holding the window's last instant: it ends at the as-of time (its start is 10
minutes back in a build 10 minutes into its hour; a build at an hour's or day's start ends with
that whole hour or day); the first starts 23 hours (6, 29 days) before it. These are the UTC
hours and days of the window's series points (`aggregate.series_axis()`, SERIES-HOURLY-DAILY-1)
and of `successScoreCurve` (CURVE-HOURLY-DAILY-1, #1301): the same `times`. `partialLast` is `true` when the last point is
today's unfinished day of a 7d or 30d curve, which holds only the `times[last]` minutes before
the as-of time (a line drawn to it drops at the end: the website marks or leaves it out), and
`false` for 24h (every point counts a whole 24 hours) and for an empty curve
(FLEET-POOL-SERIES-2); `partialFirst` is `true` when the first 7d or 30d point with IPs has only
null points before it, the day the data started (FLEET-POOL-SERIES-4; `false` for 24h). A point whose span has no observed IP is `null` (before the data starts
too), never 0. The points are measured, like `market.uniqueIps` (the same fleet entry's count
over the range): no hour formula, which has no IP sets to take a union of. So a point is at
most the sum of the networks' measured IPs over its span; `market.uniqueIps` is at least any
7d or 30d point (the days of the range add up to at least it: an IP seen on two days counts
once in the range) and equals the newest 24h point (the 24h points before it are the earlier
24-hour windows, so they may be larger or smaller). They are not on the scale of the
networks' chart `pool` points, which are estimates. Empty lists for a snapshot calculated
before it.

What one `pool` point of `/v1/networks/{slug}/chart` is (`{t, v}`, `t` its start; since
SERIES-HOURLY-DAILY-1, #1311):
- 24h, a daily-test group with released hours: one point per UTC clock hour, not rolling and
  not measured: the hour formula's estimate for that hour summed over the network's countries
  (each country's daily test: its measured IPs × that hour's factor ÷ its tested hour's
  factor). An hour is released once it has ended, so the current hour has no point and the
  newest is the last whole hour; an hour without an estimate has no point (never 0). Without
  released hours (census-pulse groups): the measured distinct IPs of each UTC hour, null where
  it has no requests.
- 7d and 30d: one point per UTC day (00:00 to 24:00 UTC) in both, not cumulative and not
  rolling (the 7d buckets are UTC days too, not 24 hours ending at the as-of): the group's
  distinct exit IPs measured in that day (an IP seen on two days counts in both) × the **30d**
  window's breakdown scale (its estimate ÷ its measured IPs, "IP numbers from the hour
  formula"), in the 7d chart too, so a day has the same value in both charts, in the network
  answer's `days[]` and in the 7d and 30d changelog `pool` entries (CHART-DAYS-1, #1441: the 7d
  chart took the 7d window's own scale, which differs per window, and read about 0.89 of the
  30d chart's day for one network on 30 Nov 2026). A held 7d chart's points are the current
  30d window's days (API-HELD-CHART-1, #1453), so the same values too. A held window's 7d
  changelog `pool` entry keeps its own window's scale, as before: its series are kept from
  before the stop while its estimate, and so its scale, is the current build's. Null for a day
  without requests (before the data starts too); the newest is today, unfinished. A 7d point is
  not on the scale of `stats.7d.uniqueIps`, the 7d window's own estimate (each IP once over the
  7 days).
- The chart answer's `poolPartialFirst` and `poolPartialLast` mark these ends ("Partial first
  and last points" below). `/v1/networks/all/chart` `pool` is the every-group fleet's measured
  distinct IPs of each UTC hour or day (each IP once), hours and days without requests left out:
  the per-hour market line is `market.uniqueIpsCurve`. Adding the networks' `pool` points counts
  an IP every network saw once per network.

