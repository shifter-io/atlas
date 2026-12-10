### Window statistics of a measured provider

`windowStats` (`/v1/rankings` rows, `/v1/networks/{slug}` `stats` and its
`/chart` answers) reads the snapshot window: `latencyP50/P90/P99` the `generic_http` target's headline latency, its
`latency_ms` (normal requests, the pulses', concurrency 25; HEADLINE-PULSE-1; a network's over
its country basket since LATENCY-BASKET-1, `latencyBasketCovered` below),
`lightLatencyP50/P90/P99` the same `latency_ms`, always equal to the headline (kept so
that no client breaks; null where the headline is),
`latencyTarget` `"generic_http"`,
the `latency` series only where the window's latency is that target's alone, `costPer1kSuccess = wireCostPer1k(listRate, metrics)` of that window
(internal, not served since 2026-11-13),
`uptimePct = metrics.uptime × 100` (over the measured time, as `performance.uptimePct`
above: a 7d window with 2 measured days and 13.2 min down is 1 − 13.2 ÷ 2,880 = 99.54%, not
1 − 13.2 ÷ 10,080) and `downtimeMinutes` as `performance.downtimeMinutes24h` above, for that
window; the two do not reconcile ("uptimePct and downtimeMinutes" below).
With outages published (v2), `bands` and `incidentCount` come from `incidents`
(each outage's overlap with the window, as a
fraction of it, with its `severity`, an `incident_severity` code, and its `country`, an
ISO code; UNREAD-TEXT-1, #977), so the charts shade real outages.
For a v1 snapshot `incidentCount` and `downtimeMinutes` are null and `bands` is
empty.

**Churn: new means not seen in the previous 31 days** (IP-RETENTION). `churnRate`
(`windowStats.churnRate` of each window, and `pool.churnRate`) is the window's new IPs ÷ its
unique IPs. An IP is new when its first sighting by the network falls in the window, and the
database keeps a network's IPs (`product_ips`) only 31 days after their last sighting. So an IP
that the network has not seen in the previous 31 days counts as new, also one it saw before
that: "new" is "not seen in the previous 31 days", no longer "never seen". The value changes
only for IPs that come back after more than 31 days, from the first daily retention sweep on;
no other field changes. The calculator's per-IP state (unique IPs, recurring share) already
keeps 31 days.

**Capped incident lists** (CAP-INCIDENTS-1). The snapshot lists only the newest 50
outages overlapping the 30d window (`profile.incidents[]`), so in a window that reaches
back past the oldest listed one, older outages are missing from the list.
`incidentsTruncated` (`true`/`false`, every `stats.<r>` and its copies) is `true` when
the list is at its cap of 50 and its oldest outage started inside the window; then
`incidentCount` counts the listed outages only (at least that many happened), and
`incidentsTotal` is null with `not_published`. Otherwise `incidentsTotal` equals
`incidentCount`, the window's total. It is null with `no_evidence` where `incidentCount` is
(a v1 snapshot). The exact total of a truncated window needs the snapshot to publish it,
a calculator change left for the next planned recount; until then no answer has it.
In a truncated window the chart's `bands` also cover the part older than the oldest
listed outage: one band per run of adjacent series points (UTC hours for 24h, days
otherwise) whose `availability` is under 1, from the point's start to the next point's,
cut at the window's start and at the oldest listed outage's start; such a band has
`severity` `major` and `country` null (a point holds every country's outage time). The
window's partial oldest hour or day has no series point, so no band covers it.

