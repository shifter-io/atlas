### Score curves (CURVE-HOURLY-DAILY-1)

`/v1/home` `market.successScoreCurve` and every `networks[].successScoreCurve` (#1301, the
owner's request of 17 Nov 2026: no 5-minute points) have one point per **UTC hour for 24h (24
points)** and one per **UTC day for 7d and 30d (7 and 30 points)**, oldest first; the newest
hour or day is partial, with what exists at the build's as-of time. Before it the market curve
had 110 points for 24h and the networks' 84 (thinned 5-minute points), and 7d and 30d every
point (about 294).

- **Points in a bucket**: the curve reads the range window's own series rows (`measuredHistory`;
  no finer window is merged in since PR 3 of #1301). Since SERIES-HOURLY-DAILY-1 the calculator
  writes one row per UTC hour (24h) or day, so each bucket is one row. A snapshot from before it
  has 5-minute rows (24h) and 24-hour rows from the window's start (7d, 30d): each counts in the
  hour or day that holds its middle. Rows before the oldest bucket are left out (the range's
  partial oldest hour or day).
- **The home's other series** (#1301): `market.latencySpark` (the median of the fleet
  networks' p50 of each hour or day, at least 3 networks), `market.successScoreSpark` (1 + 9
  × the median of the networks' rates of each hour or day, `market.successScore`'s rule), and
  each network's `latencySpark` (its row's p50; never an average of percentiles: a bucket with
  several rows is null) and `successScoreSpark` (its row's point score, the window's Success x/10
  rule over the card target tries of the trailing window ending at that hour or day, SUCCESS-POINTS-1) are on the same axis and `times`.
- **Value**: `1 + 9 × Σ successes ÷ Σ completed` over the bucket's rows, as `market.successScore`,
  2 decimals. Each row's rate is its request ratio (`series[].success_rate`, the same rows
  and counting-country rules as the points before) and it weighs its `completed` requests, so a
  heavy slot outweighs a light one; it is not a plain mean of the points. The market pools every
  fleet network's rows of the bucket (request-weighted over networks); a network's curve reads
  its own. A network without a snapshot product (window statistics only, no request counts)
  weighs each point 1.
- **Gaps**: a bucket without a completed request is `null`, never 0. No minimum beyond one request.
- **Times**: each bucket's start in minutes before the build's as-of time (SPARK-TIMES-1); the
  networks' curves share one `times` list (SERIES-TIMES-INDEX-1): the number of lists does not grow.

