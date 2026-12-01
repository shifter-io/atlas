### Browser scores

TARGET-SCORES-1 (the calculator's `calculated/target_scores.py`, K-BP6) ranks
the networks per browser target, window and engine, and never ranks Chrome
against Camoufox. Each metric is `{score, rank, rankedOf, status}`:

| Field | Meaning |
|---|---|
| `score` | 1 to 10: `1 + 9 × (M − rank) / (M − 1)`, then shifted so the best network reads 10 ("The best network reads 10" below); null unless `status` is `ranked` |
| `rank` | the network's rank among the M ranked networks (1 is best); ties share the average of their ranks, so it may be fractional; null unless `ranked` |
| `rankedOf` | M, the number of networks ranked for that target, window and engine; null unless `ranked` |
| `status` | `ranked`; `not_enough_data` (this network has fewer than the methodology's `browser_min_requests`, 100, completed tries of the engine in the window: SCORE-BROWSER-MIN-1, #1134, and BROWSER-MIN-100-1, the owner's decision of 2026-11-16, #1232, was 500; such a network is no peer of the ranking, not one of the 3 below, and the target counts in none of its overalls); `too_few_networks` (fewer than 3 networks are ranked). There is no `all_similar` any more (SUCCESS-TIE-1): a tie is ranked, a shared first place (below) |

`success` ranks the `ok` share (higher is better), `challenge` the challenge
share and `block` the hard-block share (lower is better). The `ok` share is
internal (removed from `outcomes` on 2026-11-14, #900); the snapshot's `rate` is
not repeated: it is that share, `challenge` and `block`.

A tie is a shared first place, on every metric (CHALLENGE-BLOCK-TIE-1 for
`challenge` and `block`, SUCCESS-TIE-1 for `success`): when the best and worst
ranked rates are too close to tell apart (under the larger of 3 points and 1.96
standard errors of their difference), every ranked network gets `score` 10,
`rank` 1, `rankedOf` M and `status` `ranked`. The status `all_similar` is never
served. A near-tie inside that noise counts too: on a target where one network
has 1.1% blocks and another 0.2% (0.9 points apart, under 3), both get 10.
`not_enough_data` and `too_few_networks` stay as they are. Challenge and block
scores feed no overall. A tied success target now counts in the overalls below
as a 10 at its difficulty weight (it was left out before), which pulls each
network's overall toward 10: (Σ w·s + w_tie × 10) ÷ (Σ w + w_tie). When every
network has the same ranked targets their order does not change; when some lack
a target (`not_enough_data`) ranks can move. The Index Score, its ranks and
Speed read no target score, so they do not move.

