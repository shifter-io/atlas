### Tape and event values (TAPE-VALUES-1)

Every tape row (`/v1/home` `tape[]`, the network answer's `tape[]`, the dataset's
`tape`) and every `/v1/events` row carries `values`: the event's numbers, made by one
function (`build/event_values.go` `eventValues`) from its raw kind and `data`, so a
tape row and the same event's `/v1/events` row always agree. No answer serves the raw
`data` (`/v1/events` `data` went in #993): its `baseline` is a success share on `down`,
`success_drop` and `recovered` but milliseconds on `latency_spike`, so the normalised
numbers have their own object. Every `values` object, of every kind, carries the same 8 keys
`{requests, successes, p50, baseline, value, uniqueIps, sharedIps, hour}`, so a
client reads one key set, plus its kind's own keys below; the success kinds `pulse_finished`,
`down`, `success_drop` and `recovered` carry 6 of them, without `value` and `baseline`
(their success shares, removed on 2026-11-14, SUCCESS-CURVE-1, #1072: read `successes` of
`requests`); a key the kind or its
raw data lacks is null, never left out (null by contract: a tape row's `na` lists
none of `values`, `country`, `region`, `target` or `severity`). `value` is the
row's numeric headline (column "`value`"; the text `value` was removed on 2026-11-13, prose). `p50`, `previousP50` and `baseline` (where it is a latency)
are ms; every share is 0 to 1; `hour` is an ISO time, the start of the event's hour,
wherever its `data` has one (a release's `day` and `hour`, an audit's `hour`; #984).
`durationSeconds` was `durationS` until 2026-11-13 (#984).

| `event` (raw kind) | category | `values` (beyond the 8) | `value` | from `data` |
|---|---|---|---|---|
| `pulse_finished` | pulse | `{challenges, blocks, previousP50, previousSuccesses, previousRequests}` | none: the success share went on 2026-11-14 (#1072) | no `baseline` (a pulse has no baseline, only the previous pulse; it was always null); `previousP50` (ms), `previousSuccesses` and `previousRequests` are `previous.p50`, `previous.successes` and `previous.requests`: the previous pulse's counts, never its rate (TAPE-VALUES-2, #912). Events stored before 2026-11-12 do not carry the previous pulse's counts: there both are null (reason `not_measured`), never derived from the stored rate |
| `latency_spike` | incident | | p50 in ms (raw `value`) | `baseline` is the series' baseline p50 in ms; `p50` falls back to `value` |
| `down`, `success_drop`, `recovered` | incident | on `recovered` `durationSeconds` | none: the success share went on 2026-11-14 (#1072) | no `baseline` (it was always null) and no `baselineRate` (the raw `baseline`, the baseline success share, went on 2026-11-14, #1072); `durationSeconds` is a census outage's length (null after a pulse incident) |
| `block_spike` | incident | `{blockShare, baselineBlockShare}` | the block share (raw `value`) | `baseline` is null; `blockShare` is `value`, `baselineBlockShare` the raw `baseline` |
| `estimate_hour_released` (served as `hour_released`) | census | `{countries}` | the unique IPs | `hour` from `day` and `hour` (`"2026-11-02T07:00:00.000Z"`); `countries` is a count |
| `daily_test_started` | census | `{countries}` | the countries count | the length of `countries` |
| `daily_test_finished` | census | `{countries, durationSeconds}` | the unique IPs | `countries` is the length of `countries`; a failed test is `signal` -1, severity `minor` |
| `ip_overlap` | audit | `{share, peers, runs}` | the shared share (raw `value`, as `share`) | `sharedIps` and `uniqueIps` are `shared_ips` and `unique_ips`; `hour` is the audited hour (`data.hour`); `share` is `value` (0 to 1); `peers` is how many other networks share addresses; `runs` is the hour's test runs of the network (null for a census slot's overlap) |
| `new_hosting_asn` | audit | `{asn}` | the IPs on that ASN (raw `ips`) | null today: the raw data holds no IP count |
| `pulse_down` | pulse | `{errors, windowMinutes, regions}` | null (the text reads "Down") | |
| `pulse_recovered` | pulse | `{durationSeconds}` | null (the text reads "Recovered") | |
| `pulse_end_not_measured` | pulse | `{durationSeconds}` | null (the text reads "Not measured") | The end of a network outage closed as not measured (TAPE-NOTMEASURED-1, below): `durationSeconds` is the time it was measured down |
| `end_not_measured` | incident | `{durationSeconds}` | null (the text reads "Not measured") | The same for a per-country outage, with its `country` and `region` |
| `latency_rise` | incident | | p50 in ms | both ms (`baseline` the daily test's p50) |
| `census_finished` | census | `{durationSeconds}` | the unique IPs | |
| `census_started`, `census_retry`, `census_skipped`, `node_offline`, `no_node`, any other kind | | | null | no numbers: the 8 keys, all null |

**An outage closed as not measured (TAPE-NOTMEASURED-1).** An outage the framework closes as
not measured (its network was not measured any more: a pulse window without its data, or a
country no longer tested) has no `pulse_recovered` or `recovered`: nothing was measured to
recover. Its end is a row of its own at the time it ended: `pulse_end_not_measured` after a
`pulse_down`, `end_not_measured` (with `country` and `region`) after a `down` no `recovered`
follows. Both are neutral (`signal` 0, `severity` `info`) and claim no recovery; `durationSeconds`
is the time the outage was measured down. The ends of outages closed before 2026-12 are written
only by an operator backfill (`scripts/tape_end_not_measured.py`).

`title`, `detail` and `value` were removed on 2026-11-13 (prose). The text left
is names (`providerName`,
`product`), ids (`id`, `kind`, `event`, `providerSlug`, `country`, `region`,
`target`), enums (`severity`, `source`) and `at`.

