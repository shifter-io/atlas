### Atlas Score trend (ATLAS-SCORE-SPARK-1)

`atlasScoreSpark` is the network's **Atlas Score** (the composite `score`, the
**Balanced** profile: the score that ranks the leaderboard) over the range, next to
`successScoreSpark`, which is unchanged. It is served on `/v1/rankings`
`networks[]` (`{values, statuses}`, times in `atlasScoreSparkT`), `/v1/home`
`networks[]` (`{values, statuses, timesIndex}`, its times in the answer's `times`) and
`/v1/networks/{slug}` `ranges.<r>` (`{values, statuses, times}`; null for the
all-networks answer or a network without a product of the kind).

- **Points**: 24h has **24**, one per hour; 7d has **7** and 30d **30**, one per UTC
  day; oldest first. Each value is a score at **1 decimal, 0-100**.
- **One point**: the network's score of that range **as the build of that hour
  published it** (24h: the newest published build in the hour ending at the point's
  time), or **as the last published build of that UTC day published it** (7d, 30d).
  The last point is always the answer's own build (its `score`), so the trend ends
  at the score shown next to it. Times are minutes before the build's as-of time:
  for 24h each hour back (60, 120, ...); for 7d and 30d each earlier day's end
  (UTC midnight after it).
- **Null**: a value is null unless its status is `ranked` or `earlier_rule`. `no_history`: no
  published build's score is stored for that hour or day (before the history began
  on deploy, or no build then). `not_scored`: that build published no Atlas Score
  for the network (as a null `score`). The status codes are in `/v1/codes`
  `score_status`.
- **The build's rule first, an earlier rule marked** (SCORE-HISTORY-BACKFILL-1,
  #1303; SCORE-HISTORY-2): a point is a score of the methodology its own build was
  calculated with (`methodology.id`) when one exists for that hour or day. A
  methodology that differs from the build's only in settings no Atlas Score reads
  (today `[success_score]`, the Success x/10's: SUCCESS-ALL-8-1) counts as the same
  (SCORE-HISTORY-1). Where the build's rule has none, the point is the score an
  earlier methodology published for that hour or day, with status `earlier_rule`
  (value shown), so a recount that changes the Atlas Score (LATENCY-BASKET-1's Speed)
  keeps every trend continuous and says which points the old rule scored; the jump
  between the last `earlier_rule` point and the first `ranked` one is the change of
  rule, not of the network. In production this also brings back, marked, the points
  before the 17 Nov 2026 05:06 UTC recount that are still kept (31 days). The
  back-fill below can restate such points under the build's rule; they are then
  `ranked`. Until SCORE-HISTORY-2 an earlier methodology's point was `no_history`.
- **Published or recomputed**: a point is the score its build published, or, where
  no published build of the methodology exists for that hour or day, the score
  **recomputed** afterwards by `atlas calculate-backfill-scores`. A recomputed point
  is the real calculation run at that point's time (the build's cutoff, `HH:MM` on
  the builds' grid; a day's point at its last hour, `23:MM` UTC) over the facts
  stored at the recompute, under the methodology current then. Its windows are the
  usual ones ending at that time: 24h the 24 hours before it, 7d and 30d the 168 and
  720 hours before it. It equals what a build at that time would have published,
  except that it keeps no earlier build's score (a build retains its previous
  build's score while its own is incomplete) and that it counts late runs stored
  since. The history marks each row `source` `build` or `backfill`. A published
  point always wins over a recomputed one of the same time, and is never replaced.
  The answers serve both alike, in the same shape.
- **History**: the calculator records each published build's scores in
  `calculated_score_history` (calculated schema v19; its `source` since v21), keeps
  31 whole UTC days and draws each build's trend from it
  (`calculated/score_history.py`). The migration fills it from the builds retention
  kept (the current build and each UTC day's last build of the last 30 days), so on
  deploy the 7d and 30d trends have those days and the 24h trend only its own hour.
  The 24h trend fills within a day, 7d within 7 days, 30d within 30 days; the
  backfill fills the missing hours and days at once (`calculated/score_backfill.py`):
  production's are computed on a copy of its database and imported.
  Hours and days are UTC; a point before the first stored test stays `no_history`.
- A snapshot from before it has no trend: the lists are empty (`[]`).

