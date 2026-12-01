## Removed on 2026-11-14 (time labels)

TIME-LABELS-REMOVE-1 (#988). Every point of every series has its time in minutes
(SPARK-TIMES-1, #964; a home network series by `timesIndex`, #985), and the website
draws its own axis ticks and range words from `days` and `hours` (its commits f50630d3,
31ccf584, 59cc4614 and 4df85b9a, its switch W1). The English point labels (format.ts
`bucketLabel`: "now", "5 min ago", "23h 45m ago", "2 days ago"), the axis words and the
range's display word are gone. `TestNoRemovedProseField` keeps `labels`, `axis` and
`short` out of every answer, list page and the dataset file.

| Field | Where it was | Read instead |
|---|---|---|
| `labels` (the answer's label lists) | `/v1/home` (and dataset `pages`) | `times` |
| `market.curve.labels`, `market.latencySpark.labels`, `market.successScoreSpark.labels` | `/v1/home` (and dataset `pages`) | the same series' `times` (`curve` itself went on 2026-11-14, #1072: `successScoreCurve.times`) |
| `networks[].curve.labels`, `.latencySpark.labels`, `.successScoreSpark.labels` (an index) | `/v1/home` (and dataset `pages`) | the same series' `timesIndex` (`curve` itself went on 2026-11-14, #1072: `successScoreCurve.timesIndex`) |
| `headlineSpark.labels`, `latencySpark.labels` | dataset `measuredMarket.views[]` | the same series' `times` |
| `range.axis` (`["24h ago", "18h", "12h", "6h", "now"]`) | `/v1/networks/{slug}` `stats.<r>.range`; dataset `measuredMarket.views[].range`, `.fleet.range`, `.fastest.stats.range`, `.mostReliable.stats.range` (and `pages`) | `range.id`, `range.days` |
| `range.short` (`"24h"`) | the same | `range.id` |
| `ranges[].axis`, `ranges[].short` | `/v1/meta` (and dataset `pages`) | `ranges[].id`, `.days`, `.hours` |

