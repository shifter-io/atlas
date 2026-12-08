### Success scores

SUCCESS-SCORE-CALC-1 (the calculator, #880) and SUCCESS-SCORE-API-1 (#881): the
website shows a 1-to-10 success score where it showed a success rate. The
success rate was removed from every answer on 2026-11-14 (#900) and stays
internal; the Index Score, its breakdown, Speed and the ranks do not change.

- **A network target's score**, `scores.success = {score, rank, rankedOf,
  status}` on `generic_http` and `generic_https` (the browser cells' shape,
  with `challenge` and `block` beside it since CHALLENGE-BLOCK-TIE-1, ranked on
  the internal challenge and block rates), from `w.targets[id].scores.success`:
  the networks of a kind ranked on the target's success rate (internal) by the rule and statuses of "Browser scores" above. `/v1/targets`
  gives these targets `scoreStatus.http`, the status their networks share.
- **The network's overall score**, `successScore = {score, rank, rankedOf,
  status, targets, weights}` on every network row (`/v1/rankings`
  and `/v1/overlap` `networks[]`, `/v1/networks` rows, and
  `/v1/networks/{slug}` `network`, `profile`, `ranges.<r>` and `stats.<r>`;
  `/v1/targets` `networks[]` without `targets` and `weights`, which its cells
  and `targets[].scoreWeight` already give: its body has no room for them;
  `/v1/home` `networks[]` without them too, HOME-SIZE-1 (#905), whose chart
  series are also rounded: `answers/home.md`, "Size"),
  from `w.success_overall`, the network's success on the **8 card targets,
  each scored by its distance from the best network, equal weights**
  (the owner's decision of 2026-11-19, SUCCESS-ALL-8-1; methodology
  `[success_score]` basis `card_targets`). Per range and card target (plain
  web `generic_http`, secure web `generic_https`, `amazon_pdp`, `social_web`,
  `google_search`, `cloudflare_challenge`, `linkedin_public`, `ai_answers`;
  `/v1/targets` `targets[].card`), the same tries the all-targets bill
  `costPer1kAllTargets` prices and `successRateAllTargets` reads: an HTTP
  target's every request, a browser target's runs on its main engine, a group
  (`social_web`, `ai_answers`) over its sources' runs, never a source alone;
  with `[value] browser_window` the 24h range's browser targets are the last
  7 days', as the bill's. The target's rate is successes ÷ completed tries
  and its score `max(1, 10 − (best − yours))`, the rates in percentage
  points, unrounded, `best` the highest rate among the networks of the kind
  with tries on it in the range: each target's best reads 10 and each point
  behind it costs 1. The network's score is the plain mean of its target
  scores, each target 12.5% (`weights` 1 each; not their difficulty, the
  owner's correction of 2026-11-19), plus one offset for
  the kind and range so the best network reads 10 ("The best network reads
  10"; the calculation applies it, so its days and chart points agree).
  `targets` is `{target: score}` of the targets it counted (not shifted) and
  `weights` `{target: 1}` of the same targets. A target with tries
  and no success counts, at 0%; a target with **no try** in its window is left
  out, the weights renormalised over the others, and `status` is
  `partial_targets` (the missing targets are the card targets not in
  `targets`). `rank` and `rankedOf` place the score among the networks of the
  kind with one (ties share the average place); `status` is `ranked`,
  `partial_targets` (ranked too), `partial` (below), or `no_ranked_targets`
  (null `score`, `rank`, `rankedOf`) without a try on any card target in the
  range. A held range's score keeps its own status and ranks among the
  measured ones ("Ranks of a held range"; the `held` status is no longer
  served). `targetsScored` is how many card targets back the score (the size of
  `targets`; also on `challengeScore`, its targets). Display
  only: the Index Score's reliability reads each target's time-slot success
  rate, never this. Six of the eight targets are browser targets (75% of the
  weight) measured with a few hundred tries a network a week, so the score
  moves more from day to day than a plain-web score. The all-networks answer
  has none (null). Until 2026-11-19 (SUCCESS-DAILY-DISTANCE-1, #1229) it was
  the daily country tests' `generic_http` alone.
- **A partial score (PARTIAL-RANK-1).** A range's or a day's `successScore`
  computed from fewer card targets than a ranked score needs (siteapi's
  `--score-min-targets`, default 8: all of them), and from fewer than the
  most any network of its kind has in that range or day, is partial: `status`
  `partial`, `rank` and `rankedOf` null, its `score` shown. It is not ranked
  and is not the best its kind's scores are shifted to: in a kind's range (or
  day) holding a partial score, the full scores are shifted so the best of
  them reads 10 and ranked among themselves (ties share the average place),
  their gaps and `successScoreDelta` unchanged; a partial score moves by the
  same offset, never above 10, its `successScoreDelta` kept. A network paused for most of a day, with only
  2 targets tried, so no longer reads 10, rank 1, above the networks measured
  on all 8. The rest of the range or day is as before: a kind with no partial
  score is served exactly as the calculation scored it. Held ranges, and the
  days of a network whose 30d range is held, are in no group: their scores
  stay as stored (a held range's ranks are null, FREEZE-HELD-2). This
  is the API's stand-in for the calculation's rule: the partial network's
  tries still count in each target's best rate, so a full network's target
  scores (and so its score) can sit a little lower than they would without
  it, when the partial network had the best rate on that target. The exact
  rule (a partial network out of the targets' bests, the shift and the rank)
  is a calculation change, planned with the next full recount. The chart's
  and sparklines' points (`success_score` {score, status}) carry no target
  count and keep the calculation's values. Since PARTIAL-FILL-1 (#1539) a
  range's partial score is first filled ("A filled score" below), and a
  range's score still partial after it ranks last instead of null; a day's
  keeps the rule above.
- **A filled score (PARTIAL-FILL-1).** A card target missing from a range
  had no try in it, and that is always a gap on our side (a network's
  failures are still tries), for example a paused browser entry. So a
  range's score that would be partial takes each missing card target's
  score from the network's shortest longer range that has it (24h, then 7d,
  then 30d; a held range's kept value counts): the value the per-target
  table shows for that range ("Last 30d"). That target score is relative to
  its own range's best networks (the 30d best, for example), so a filled
  score is an approximation. `targets` and `weights` then hold all the
  targets, the score is their weighted mean with the kind's offset, as for
  a full score, `status` is `ranked`, and it is ranked with the full scores
  by its value, counted in `rankedOf`. It never sets the best the kind's
  scores are shifted to (as a partial or held score does not), never reads
  above 10, and its `successScoreDelta` keeps the measured change.
  `filled` lists the filled targets, `[{target, range}]` sorted by target,
  `range` where the score came from; `[]` when nothing is filled (only on
  `successScore`, not on `challengeScore`). A target with no score in any
  longer range (a gap over 30 days, or a target never run) leaves the score
  `partial` with what could be filled listed in `filled`: it ranks last,
  every such network of the kind and range on the same place (the place
  after the ranked ones), counted in `rankedOf`. A held range is not filled
  and keeps its kept score. Days (`days[]`) are never filled ("Days'
  scores"). A kind and range with no partial score is served as before.
- **A place row's score**, `successScore = {score, rank, rankedOf, status}` on
  the rows of `/v1/places/{region|city}/{key}`: computed by the API,
  as `latencyRank` is, ranking the networks of the same kind at the place on
  the row's success rate (internal) with the same formula, ties, statuses and minimums,
  `not_enough_data` below 100 requests at the place. A daily test's place row
  has no requests of its own (`not_measured_per_place`), so it is
  `not_enough_data`. A test checks the API's rule against the calculator's on
  the same cases (`api/fixtures/scores/success-score-cases.json`). A network's
  own place lists (`/v1/networks/{slug}/places`) carry the same score since
  #898 ("Success scores instead of success rates" below); `/coverage` ranks
  places, not networks, and has none. A
  country's rows (`/v1/countries/{cc}`) have none either: those answers are in
  the dataset file, one per exit country, and a score on each row would grow
  it by about 1 MB at 18 networks.
- **The market's score**, `/v1/home` `market.successScore = {score, status,
  basis}`, is absolute: the networks' scores are relative to the best network
  of the kind, so their median says nothing about the market. `score`
  is `1 + 9 ×` the median network's success rate (internal: `market.medianSuccess` was
  removed on 2026-11-14, #900) to 1 decimal: 91.9% gives 9.3. `basis` is
  `"median_success_rate"`; `status` is `ranked`, or null (with `score`) when
  that median is null, for the same reason.
- **Tooltips**: `scoreDefinitions = {rank, market, status, value}` (removed on 2026-11-13, prose; website copy now). They were plain sentences for a rank-based score (`rank`:
  "the best network in each group reads 10; the others keep their measured
  distance", #948), the market score, each status and the Index Score's value component
  (`breakdown.value`: "1 to 100 by place among the priced networks; the
  cheapest per 1,000 successful requests is 100.").

**Nulls.** A null `score`, `rank` or `rankedOf` of a `successScore` has its
`status` as its reason code in the entity's `na`/`naReason`/`naReasons`. A null
`successScore` or `scores` (a build from before the scores) has the row's usual
code: `insufficient_data` with a run in the window, else `no_run_in_window` or
`not_measured`. In `/v1/targets` the cell score's own nulls are explained by
its status, as for browser cells. A place row (`/v1/places/{region|city}/{key}`,
an answer without `na`) carries the reason inline only: its `successScore`
always has its `status`.

