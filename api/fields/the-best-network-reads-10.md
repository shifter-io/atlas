### The best network reads 10

SUCCESS-SHIFT-1 (#948): in each group of success scores the API adds the same
offset to every network's score so that the best reads 10:
`shown = score + (10 − the group's best score)`. The gaps between networks stay
as measured, and the order, `rank`, `rankedOf`, `status` and nulls do not
change. Nothing goes above 10 (the offset is 10 − the best) or below 1 (every
score is at least 1 and the offset at least 0); a group whose best is already
10 has offset 0, and an all-null group is unchanged. The calculation's payload
keeps the measured scores; the API shifts them when it builds its answers, so
the methodology id does not change. A range held while its network is not
measured (`measurementState`) is in no group: it sets no group's best, and a
frozen one is shifted by the group bests kept with it (STANDING-FREEZE-2).

| Group (one offset each) | Fields |
|---|---|
| overall success: kind × range | `successScore` on `/v1/home`, `/v1/rankings`, `/v1/targets` and overlap rows; `profile.successScore`; `stats.<r>` and `ranges.<r>` `.successScore`; the dataset file. The calculation already shifts it so the best reads 10 (SUCCESS-ALL-8-1: its days and chart points too), so the API's offset is 0; its `targets` map, distances from each target's best, is not shifted |
| overall challenge: kind × range | `challengeScore` on `/v1/rankings` rows and `stats.<r>` (and its `targets` map, each with its target's challenge offset; CHALLENGE-OVERALL-1) |
| per day: kind × day | `days[].successScore` |
| browser overall: kind × range × engine | `browserOverall.<engine>.success.score` |
| per target: kind × range × target × metric × engine | `scores.success`, `.challenge` and `.block` in `/v1/targets` cells, `profile.targets[].scores` and `.engines.<engine>.scores`, `sources[].scores`, `insights.hardestRates[].scores`, the dataset file |
| per place: kind × range × dimension × place | the place rows' `successScore` |
| per community run: the run and the kind's networks | `/v1/runs` `successScore` |

Why: a difficulty-weighted overall is a mean of target scores and reaches 10
only for a network that is best everywhere (30d build 21: a best of 8.05,
offset +1.95), and tied leaders share the average of their ranks (16 networks tied
on `google_search` block read 6.03, offset +3.97). Each overall has its own
offset, so a shown challenge overall is not the weighted mean of the shown
target scores unless one network leads everywhere.

Not shifted (absolute, 1 + 9 × a rate): `market.successScore` and its spark,
the target fleet's `fleet.<engine>.successScore`, `/v1/runs`
`agreement.successScore` and `/v1/events/stats` `pass.successScore`. The Index
Score, its grades, ranks and Speed read no 1-to-10 success score, so they do
not move. `successScoreDelta` and `scores.success.delta` stay the network's
measured change ("Success score deltas" below).

`browserOverall.<engine>.success` (network answers, providers and
`productMeasurements`, from `w.browser_overall.<engine>`) is the network's
overall: `score` is the mean of its ranked targets' success scores weighted by
each target's difficulty (1 to 5), `rank` and `rankedOf` its place among the
networks with an overall, `status` the snapshot's, `targets` the ids it
averaged (`social_web` counts once for Instagram and X, `ai_answers` once for the AI sources; `not_enough_data` and
`too_few_networks` targets are left out, a tied one counts as a 10) and `weights`
each one's difficulty. There is no overall for `challenge` or `block`.

The snapshot also has scores for each HTTP target,
`w.targets.generic_http|generic_https.scores.success`, `.challenge` and
`.block` (the same shape and rules, ranked on `metrics.success_rate`,
`challenge_rate` and `block_rate`, internal rates; challenge and block since CHALLENGE-BLOCK-TIE-1), and one
success score per network over the card targets, `w.success_overall`; the API serves both
("Success scores" below).
`score`, `rank` and `rankedOf` are null when the network has no overall.

On the two test days (the #815 load on `proxy_reviews`) the browser outcome shares are
generated test data (BROWSER-SPREAD-1, model `per-network-v1`, scripts/scale/SIMULATE.md
"Each network's own browser outcomes"): each network has its own mix per target and engine,
its success share up to 18 points from the measured base, in the real networks' order where
it is known. AI Overview and ChatGPT had no answer measured in that load, so their Camoufox
success is centred on the owner's real measured rate instead (BROWSER-AI-SPREAD-1, a private
input, SIMULATE.md "A real base for the AI sources"), and they and `ai_answers` are ranked.
In production the shares are the measured ones.

