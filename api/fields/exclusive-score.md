### Exclusive score

EXCLUSIVE-SCORE-1 (#1242, the owner's request of 2026-11-16) and
EXCLUSIVE-ESTIMATE-1 (#1283, the owner's decision of 2026-11-16). `exclusiveIps`
is a network's exit IPs that no other measured network of its kind saw in the
range, on the same pool every other answer shows: `poolIps × exclusiveShare`,
rounded, where `poolIps` is the range's `uniqueIps` (`stats.<r>.uniqueIps`, the
hour formula of K8, `poolBasis` `unique_ips`). The share is the measured one:
the overlap is counted per network, not per country, so the network's measured
share scales the network's `uniqueIps`. A network's 30d at the 2026-11-16 19:10
build: 29.8% of 6,908,022 unique IPs is 2,056,332 only here (the measured
count was 832,416 of 2,796,410 observed IPs).

The measured figures stay: `observedPoolIps` is the pool the shares were
counted on (the overlap rows' `ips_ours`, the window's distinct IPs of the
network's runs, the set `pool.unique_ips` counts; the window's
`pool.unique_ips` for a network with no pair) and `observedExclusiveIps`
`observedPoolIps × exclusiveShare`, rounded (the `exclusiveIps` served before
#1283). A window without the hour formula's figure (census-pulse groups, no
released hour) has `poolIps = observedPoolIps` and the old `poolBasis`
(`overlap_ips_ours`, or `window_unique_ips` with no pair), as its `uniqueIps`
is its measured pool too. `exclusiveIps + sharedShare × poolIps = poolIps`
(within rounding), and each pair's `sharedIps` is on the network's own pool:
`shareOfOurs × poolIps`, rounded, so the two rows of one pair can differ
(each network's `uniqueIps` has its own hour formula) while `shareOfOurs`,
`shareOfTheirs`, `label`, `likelyUpstream` and every share stay the measured
ones. The market's counts (`sumOfPools`, `sharedIps`, `distinctIps`) are on
the same pools: `sumOfPools` is Σ `poolIps`, `observedSumOfPools` Σ
`observedPoolIps`, and `sharedIps` and `distinctIps` are the measured counts ×
`sumOfPools ÷ observedSumOfPools`, so `duplicatedShare` is the measured one.

`exclusiveScore = {score, rank, rankedOf, status}` (`successScore`'s shape
without `targets` and `weights`) puts it on the 1-10 scale against the leader
of the kind in the range, as the Index Score's ratio-to-leader components:
`score = max(1, 10 × exclusiveIps ÷ the kind's highest exclusiveIps)`,
unrounded. The leader reads 10 and a network with no exclusive IP 1 (every
network of the kind reads 1 when none has one). `rank` places it by
`exclusiveIps` among the networks of the kind with a value, a tie sharing the
average place (as `successScore`); `rankedOf` is how many have a value, and
`status` is `ranked`. A network without `exclusiveIps` has a null
`exclusiveScore` with `exclusiveIps`' reason (`insufficient_data`, or
`no_run_in_window` without a run); so has every network of a kind where none
has a value. A network alone in its kind is its own leader: 10, rank 1 of 1.
Served on `/v1/overlap` `networks[]`, every per-range figure (`/v1/rankings`
rows, `/v1/networks/{slug}` `stats.<r>`), `/v1/networks` rows and
`/v1/networks/{slug}` `network` (the headline group's 30d; the all-networks
answer's are null, `not_applicable`), `/v1/home` `insights.exclusivity[]`
(which it orders) and the dataset file's copies. Display only: no Index Score
component, rank or cost reads it.

Estimated shares (OVERLAP-EST-1, the owner's decision of 2026-12-01). A network
that limits our account shows us only a small repeating set of addresses while
other customers get fresh ones, so a network whose pool overlaps it would look
more exclusive than it is. For a network whose range overlaps a period in which
another network of its kind limited our account, `exclusiveShare`,
`sharedShare`, `exclusiveIps`, `exclusiveScore`, its rank and the `label` are
estimated. The rule: the share of the network's addresses no normal network saw,
times one minus the part the limited network caught of the network's addresses
in its normal days, at most the share no network at all saw. That part is
carried as it was measured, with no correction for the network's newer
addresses (the setting keeps an age factor, set to 1). `observedPoolIps`, the
pools and the market's `distinctIps` and `duplicatedShare` stay counted, and
`observedExclusiveIps` is `observedPoolIps ×` the served share, so it is
estimated with it. The fields, their shape and the methodology id are
unchanged, and no field marks a value as an estimate: it is explained only in
these docs; the snapshot keeps the counted figures beside the estimate, and they
are not served (the database setting `overlap_estimate`, `estimated` or
`counted`, chooses which the build serves; the methodology page, "Network
scores, ranks and overlap", gives the check for a limited network).

The pair rows follow the same normal-days rule (OVERLAP-EST-13): for a pair with
a network that limits our account, each share of `peers` is the larger of the
counted share and the share measured in that network's normal days, each side's
`sharedIps` on its own pool, `market.sharedIps` counts each pair once on its
larger side, and `likelyUpstream` keeps its rule on these rows
(`answers/overlap.md`, "Pairs with a network that limits our account").

