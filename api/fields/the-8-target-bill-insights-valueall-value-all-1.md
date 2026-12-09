### The 8-target bill (`insights.valueAll`, VALUE-ALL-1)

`/v1/home`'s `insights.valueAll` (`api/answers/home.md`) bills each measured residential network
per 1,000 successful requests over the 8 card targets, equal weights. One target's cost in the
range's residential window is `listRate × page × completed ÷ 10^9 ÷ successes × 1000`, not
rounded, `listRate` being the cost basis ("The cost basis" below) and `page` the target's
**standard page** (VALUE-FAIL-1, the owner's choice of 2026-11-18): the median wire bytes per try
(`(bytes_up + bytes_down) ÷ completed`) of the kind's networks that measured the target, which the
value component publishes (`inputs.page_bytes_all_targets`). Every try, failed ones too, costs
one standard page: a failure is a retry, and a network whose failures move few bytes is no
cheaper for them. A build from before VALUE-FAIL-1 has no pages: each target then costs its own
`(bytes_up + bytes_down)` instead of `page × completed`. **GB here is 10^9 bytes**, the GB networks sell, as in `bandwidthGb` (see "Bandwidth") and,
since VALUE-ALL-2, the per-target `costPer1kSuccess`: for a window whose `request_success_rate` is
successes ÷ completed it is `wireCostPer1k`'s formula, unrounded. The bytes
of `page` are every finished try's (failed ones too, as `aggregate.py` sums them). The row's bill is the plain
mean of the 8 costs, null (`incomplete_targets`) when one is missing. Since VALUE-ALL-RANK-1 the
calculation publishes each range's bill, partial bill, counted and missing targets and
`cost_is_lower_bound` with the value component (`calculated/`, the same rule, checked against this
one by `TestValueAllCrossCheck` on a shared fixture to 1e-9), and every answer serves those; a
target without a success then counts at the kind's highest cost on it ("The lower-bound bill").
The API's own computation (`billOver`) stays for a build from before it and for each target's
detail (`byTarget`), which shows each target's own cost only, at the published standard pages
(`mbPerTry` stays the network's own): a target counted at the kind's highest cost in a lower-bound
bill keeps a null cost there (`no_successes`).

**A filled target (VALUE-FILL-1).** A card target with no cost of its own in the window its cost
is priced from, for a gap on our side (no run, or runs without wire bytes), takes its tries per
success and wire bytes per try from the network's shortest longer range that has a cost: the 24h
range's HTTP targets from 7d, then 30d; its browser targets (priced over 7 days) and the 7d
range's targets from 30d. The calculation prices it at the range's list rate and standard page,
counts it in the bill over all 8 targets (so the bill stays comparable with the other networks'
8-target bills, and is ranked like any other), and lists it in the value component's
`inputs.filled_targets` (`[{target, range}]`), which the API serves as
`insights.valueAll.rows[].filledTargets` and the range figures' `filledTargetsAllTargets` (`[]`
when none). A standard page counts a filled target's bytes only when no network of the kind
measured the target in the window, so no other network's bill moves. A target without a success
is the network's own result and is not filled; a target with a cost in no range stays missing.
`byTarget` shows the range's own detail for a filled target (no run).

