### Success score deltas

SUCCESS-SCORE-DELTA-1 (#899): the website shows how a success score moved
since the last build, in score points, in place of the success rate's change in
percentage points (`successDeltaPts`, `successRateDelta24h`/`30d`, removed on
2026-11-14, #900). Like `previousRank`, a delta compares two published
builds, not two periods: the calculator keeps, beside each success score, the
previous published build's score for the same network, range and kind (and
target) as `previous_score`, and the API serves this build's score minus it,
unrounded (the website shows 1 decimal).

A delta is the change of the measured (unshifted) score: the previous score
moves with this build's offset ("The best network reads 10" above), so the
leader's own move does not change another network's delta. The difference of
two builds' shown scores can differ from it by the change of the offset.

| Field | Where | Source |
|---|---|---|
| `successScoreDelta` | `/v1/home` and `/v1/rankings` `networks[]`, `/v1/networks/{slug}` `stats.<range>` | the range's `w.success_overall.score − previous_score` |
| `profile.performance.successScoreDelta24h`, `successScoreDelta30d` | `/v1/networks/{slug}` `profile.performance` (and the providers' `performance` in the dataset file) | the same, of the 24h and 30d windows |
| `scores.success.delta` | `/v1/targets` `networks[].cells.<target>.scores.success`, `/v1/networks/{slug}` `profile.targets[].scores.success` and its `engines.<engine>.scores.success` | the target's `scores.success.score − previous_score` (an HTTP target's `w.targets[id].scores`, a browser target's main engine copy `w.targets[id].browser.scores`; the main engine's own `engines.<engine>.scores` shares it, another engine's is null: the calculator keeps no previous score for it) |

A delta is null when this build or the previous one has no ranked score for the
network, range (and target): the first build after a round with no earlier
build, a score that is not `ranked` now or was not then, or a snapshot written
before `previous_score` (the key is absent, read as null). The page answers list
it with the reason `no_score_to_compare` (`no_run_in_window` without a run, as
every figure); `/v1/coverage` gives the same code with the source `snapshot`. The place rows' and the
market's scores, which the API computes, have no previous build and no delta;
nor do `/v1/home` `insights.hardestRates[].scores.success` (its shape is
unchanged).

SCORE-DELTA-VERIFY-1 (#965): a delta is never a default. It is not the change
against the previous window of the same length: a 7d delta compares this
build's 7-day score with the previous build's 7-day score, whose windows
overlap by all but one day. A missing previous score is null as above, never 0;
a delta of `0` (JSON writes 0.0 as `0`) is a real equal score. Equal scores are
common, since each target's score comes from its rank among the networks: a
network whose rank moved on no target keeps exactly the same overall score. One
rank place on one target moves an overall by 9 ÷ (ranked networks − 1) × the
target's weight ÷ the weights' sum: with 18 networks and weights summing to 25,
0.02 points on a weight-1 target, 0.11 on a weight-5 one. A website threshold of
±0.1 is a move of more than 0.1 points since the previous calculation.

`latencyP50`/`P90` stay null on browser targets: latency is the HTTP
targets' only (the Generic HTTP target's headline, other HTTP targets' display
only), and browser cards show `pageLoadP50`/`P90` instead. A browser
target never counts as another target in the window-latency rule
(`windowLatencyIsHTTP`).

