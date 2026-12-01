### Point times (SPARK-TIMES-1)

Every point of every spark or series has its time as a number next to its value, in the
same order: **minutes before the build's as-of time** (the range windows' `period.end`,
which is `generatedAt` when a snapshot is published, the reference of the tape's
`agoSeconds`), oldest first. A held range's chart points are counted from `generatedAt`
too, not from the as-of time of the build their values are from (CHART-HELD-1,
`/v1/networks/{slug}/chart`). No series has English point labels: the chart answers'
went with UNREAD-TEXT-1 (#977), the home's and the dataset file's with
TIME-LABELS-REMOVE-1 (#988, "Removed on 2026-11-14 (time labels)").

| Answer | Times |
|---|---|
| `/v1/home` networks' `successScoreCurve`, `latencySpark`, `successScoreSpark`, `atlasScoreSpark` | `timesIndex` (SERIES-TIMES-INDEX-1, #985): the index of the series' list in the answer's `times` (one entry per distinct list); every network `successScoreCurve` is on the range's one axis (its UTC hours or days, "Score curves" below), `null` at a network's gaps (`answers/home.md`) |
| `/v1/home` `market.successScoreCurve`, `uniqueIpsCurve`, `latencySpark`, `successScoreSpark` | `times`, beside `values` (`uniqueIpsCurve`: each slot's start, and `partialFirst`, `partialLast`) |
| dataset file `measuredMarket.views[]` `headlineSpark`, `latencySpark` | `times`, beside `values` |
| `/v1/networks/{slug}/chart` (and `/v1/charts/...`) histories | each point's `t` (the same unit) |
| `/v1/rankings` `networks[].trend`, `successScoreSpark` | `trendT` (the same unit) |
| `/v1/rankings` `networks[].atlasScoreSpark` | `atlasScoreSparkT` (the same unit; ATLAS-SCORE-SPARK-1) |
| `/v1/networks/{slug}` `ranges.<r>.atlasScoreSpark` | `times`, beside `values` |

`/v1/networks/{slug}`, `/v1/networks/all`, `/v1/targets` and `/v1/overlap` have no
labelled series; a network's own chart answer keeps its own points (no `null` padding).

