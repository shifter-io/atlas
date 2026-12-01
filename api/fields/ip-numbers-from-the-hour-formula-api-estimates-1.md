## IP numbers from the hour formula (API-ESTIMATES-1)

A daily test's product group whose windows (24h, 7d, 30d) hold released
estimated hours carries the framework's `estimated` block beside its measured
figures (atlas `estimates/window.py`). The API serves every IP count it
derives from such a window as the hour formula's daily estimate, a plain whole
number (rounded half up) in the same fields as before: no answer has an
`estimated` key, flag or label, and the window's measured distinct IP count is
not served for that window (contract K8, owner decision Q6).

| API value | From the window's `estimated` block |
|---|---|
| A window's unique IPs: provider `pool.uniqueIps24h`/`uniqueIps30d`, window statistics `uniqueIps`, network totals `uniqueIps` and `ipsSum`, the unique-IP tile and its rank, the dataset totals built from them | `unique_ips.value` |
| A place or breakdown row's IPs: `geo[].ips` (and its share), `asns[].ips` (and its share), window statistics `datacenterIps` (and `ranges.<r>`, rankings and home rows), network and country place rows `ipsSum` (country, region, city, ASN), their ranks, `/v1/countries` `ipsSum` | the measured row's IPs × `breakdown_scale` |
| The 24h IP chart (`series.uniqueIps24h`, chart and window `pool`) | one point per released hour (`series[]`, `t` from the hour's start) |
| A 7d/30d daily IP point (`series.uniqueIps30d`, chart and window `pool`, network `days[]`) | the measured day's IPs × `breakdown_scale`, like a place row (hourly figures are not added up: an IP seen in several hours would count once per hour); the scale is the 30d window's in both ranges (CHART-DAYS-1, #1441: one value per UTC day); a held 7d chart serves the current 30d window's days (API-HELD-CHART-1, #1453) |

A test's figure is a whole day's unique IPs, so a 24h window counts each
requested country once: its most recent daily test with a released hour in
the window. The previous day's test, whose later hours also reach into the
window, is left out of the 24h figure (UNIQUE-IPS-24H-1, #1117; before, both
counted and the 24h figure could reach about twice a day's). The 7d and 30d
windows count every test, an IP seen on several days once. The 24h IP chart
keeps one point per released hour of either test.

A test counts for, and is scaled by, the hour it was scheduled for (the daily
campaign's slot), not the hour its run started: a catch-up or a country that
waited on its droplet keeps its own hour (ESTIMATE-SCHED-1, #1152). Its day
figure is the measured IPs x the daily factor over that hour's factor, never
over a factor below 0.5, so no test is scaled by more than twice its daily
factor (IPRoyal's catch-up of 2026-11-15 ran at a night hour of 0.14).

The window figure is never more than the window's successful requests (its
`metrics.successes`, the daily tests and pulses of the group: the `successes`
served beside it). A capped window scales its countries' figures by the same
ratio, and its `breakdown_scale` follows, so place rows, tiles and ranks are
capped alike (ESTIMATE-CAP-1, #1152).

A daily group's cohort is one requested country, so its per-country figure
(`countries[]`) is its window figure. Requests, success, latency, uptime,
outages and overlap stay measured. A window without the block (census-pulse
groups, a window with no released hour) keeps its measured IPs, and so do a
row or daily point when the block has no `breakdown_scale`, and the
every-group fleet figures of `/v1/networks/all`.

A window with no run of its group (no completed request in it) has no IP
figure (NO-RUN-WINDOW-1): its unique IPs, `ipsSum` and IP chart points are
null or empty, with the reason `no_run_in_window` (`answers/README.md`,
"Missing data"), even when the block holds an estimate for it. A window with a
run keeps the mapping above.

Coverage rows (`/v1/networks/{slug}/coverage`, `lists.*.city_asn`) follow the same
mapping as any breakdown row: their `ips` are the measured row's IPs × `breakdown_scale`.

The tape keeps a row per released hour (event kind `estimate_hour_released`,
an event, not a value) with that hour's IPs in `values`: no
answer text names the estimate (owner decision on the API-ESTIMATES-1 review): its
raw kind on a tape row (`event`) is `hour_released`.
A `/v1/events` row has the tape row's shape since #993: `kind` the group (`census`),
`event` the tape's code (`hour_released`), and `event=hour_released` filters them (#984).

**One row per incident (EVENTS-MERGE-1).** The detector writes one event per
target, so an outage seen by the `generic_http` and `generic_https` pulses of
a slot is two events. Every list a page reads (`/v1/events` without
`target=`, the dataset's and so the home and network tapes) shows the rows of
one non-routine kind with a target and the same product, country, region and
pulse slot (the batch's `scheduled_for`, else the same `at`) as one row: the
`generic_http` row, else the first written, with the group's largest `id` and
`targets` (new on `/v1/events` rows: the group's targets, sorted; a single
row's own target, `[]` without one). `/v1/events/stats` counts merged rows.
Routine rows (census, `pulse_finished`) stay one per target. The stored
events are untouched.

**Paging back and `more` (EVENTS-BEFORE-1).** `/v1/events` lists rows newest
first by `at`, then `id`. `before=<id>` gives the next `limit` rows below the
row with that id (with every filter, `since` too), newest first, so a client
pages back by passing each page's last row id. A merged row stands where its
group's newest row stands (its `id` is the group's largest, which may stand
lower), and a page never splits a group, so a boundary never repeats or skips a
row. A `before` that names no event answers 400 `unknown_cursor`; `before` with
`after` answers 400 `conflicting_parameters`. `more` is true when matching rows exist below the page
(on a newest-first page: the default, `since`, `kind`, `event`, `before`;
on the default prioritized pick, when a matching row is left out); with
`after` (oldest first) it keeps telling that rows follow `cursor`.

