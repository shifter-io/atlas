## Browser targets

Browser targets (`engine = "browser"`, browser pulse) are measured per target
only: their runs never enter a network's window metrics, scores, rankings or
fleet figures, so those are the same with and without them. The snapshot
publishes each one at `w.targets.<id>.browser` (absent on network targets, and
in every snapshot before the browser pulse).

**Cards.** Show the targets whose `group` is null as cards: the Generic HTTP and
HTTPS targets plus the browser cards (`amazon_pdp`, `google_search`,
`linkedin_public`, `social_web`, `cloudflare_challenge`, `ai_answers`). A group
target (`social_web`, "Social media web app": Instagram and X public profiles;
`ai_answers`) is measured over the union of its sources' tries and is never
scheduled itself; its `sources` is its breakdown. Each source (`instagram_web`,
`x_web`; `ai_overview`, `ai_chatgpt`, `ai_gemini`) is also listed as a target,
with its `group` set, so it is not a card of its own.

Every figure of a browser target in a range counts **whole runs**: a browser run
(one batch of 100 tries) counts in the range (24h, 7d, 30d, each of `days[]`) that
holds its finish time, all its tries, outcomes and page loads, or none, never cut
by the range's start (BROWSER-WHOLE-RUN-1, #1266; the methodology's
`browser_window_rule = "whole_run"`). A run finishing after the range's end is not
in it; one that started before the 30 days of raw rows is in no range.

Some browser runs are **left out** of every figure, for every network the same
way (CHROME-STALE-EXCLUDE-1; the methodology's `browser_exclusions`): the runs of
a named target and engine that started in a named span. Today: the `amazon_pdp`
Chrome runs started from 2026-11-17 19:07 UTC (Chrome 158's Stable release) to
2026-11-20 13:10 UTC, while no browser host ran the current Stable Chrome and the
site answered almost every try with its bot check. Such a run is in no range,
day, series point, target figure or score, `success_overall` (the Success x/10),
`successRateAllTargets` or bill; its raw results stay stored. The fields and
their shape do not change.

On a browser target's `targets[<id>]` entry (network answers, providers and
`productMeasurements`), besides `requests` as for every target:

| Field | Unit | Source (`w` = the 30d window) | N/A |
|---|---|---|---|
| `outcomes.challenge`, `block`, `loginWall`, `timeout`, `proxyError`, `noContent`, `noAnswer`, `otherError` | fraction of the completed tries (they sum to 1) | `w.targets[id].browser.outcome_rates` (`login_wall`, `proxy_error`, `no_content`, `no_answer`, `other_error`) | the target is not measured for the product (or no try completed) |
| `pageLoadP50`, `pageLoadP90` | milliseconds, successful tries only | `w.targets[id].browser.page_load_ms.p50` / `.p90` | not measured, or no successful try |
| `sources[]` | group targets only (not written on any other target) | one entry per `w.targets[id].browser.sources` id, in that order | |
| `sources[].target` | | the source's id (`/v1/targets` names it; no `label`, UNREAD-TEXT-1, #977) | |
| `sources[].requests` | tries | `w.targets[source].metrics.completed` (0 when unmeasured) | |
| `sources[].outcomes.*` | fraction | `w.targets[source].browser.outcome_rates` | as `outcomes` |
| `engine` | `"camoufox"` or `"chrome"`: the browser engine whose tries make `outcomes`, `pageLoadP50`/`P90` and `requests` (the one with the most completed tries in the window; ties go to Camoufox) | `w.targets[id].browser.engine` | not measured, or a snapshot from before the engine split |
| `engines` | an object by engine name, each engine's own figures, never added together (`{}` when the snapshot has none) | `w.targets[id].browser.engines` | |
| `engines.<name>.requests`, `successes` | tries | `w.targets[id].browser.engines.<name>.completed` / `.successes` | |
| `engines.<name>.outcomes.*` | fraction | `w.targets[id].browser.engines.<name>.outcome_rates` | no completed try of the engine |
| `engines.<name>.pageLoadP50`, `pageLoadP90` | milliseconds, successful tries only | `w.targets[id].browser.engines.<name>.page_load_ms.p50` / `.p90` | no successful try of the engine |
| `scores.success`, `challenge`, `block` | `engine`'s rank-based scores ("Browser scores" below), next to the raw rates | `w.targets[id].browser.scores` | `scores`: not measured, or a snapshot from before target scores |
| `engines.<name>.scores.*` | that engine's scores, ranked among that engine's networks only | `w.targets[id].browser.engines.<name>.scores` | as `scores` |

