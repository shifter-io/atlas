# Browser coverage, 17 Nov 2026 about 04:00 UTC (read-only)

Sources:

- the production database (browser batches and runs, US verdicts);
- production's browser settings file and the three Mac minis' copies;
- the queue planner of main f088f9a1, which simulates the plan.

Nothing was changed.

## (a) The 24h window of production build 62 (as of 17 Nov 03:10): who is missing, last run, next run

A run "counts" when it is done, stored, and the network's US verdict counted at its start. Times are UTC, day and
hour. "Last" is the finish of the last counted run; "next" is the next planned start.

| Target | Present | Missing (last counted, then next start) |
|---|---|---|
| amazon_pdp | 17/18 | proxy-cheap (none yet; next 17 07:25) |
| google_search | 14/18 | nodemaven (16 01:56; next 17 05:29), proxy-cheap (none; 17 13:38), proxyempire (15 22:23; 17 05:38), shifter (16 01:38; 17 05:21) |
| linkedin_public | 13/18 | proxy-cheap (none; 17 18:05), proxyempire (15 02:45; 17 10:05), rayobyte (16 02:48; 17 06:05), soax (16 02:27; 17 05:47), webshare (16 02:37; 17 05:56) |
| instagram_web | 14/18 | evomi (16 03:00; 17 06:49), fleetproxy (16 03:09; 17 06:58), geonode (16 02:53; 17 06:41), proxy-cheap (counted 17 03:19, just after the window) |
| x_web | 15/18 | infatica (16 00:48; 17 04:36), iproyal (16 00:38; 17 04:27), proxy-cheap (none; 17 04:45) |
| cloudflare_challenge | 14/18 | massive (16 01:42; 17 05:03), oxylabs (16 01:27; 17 04:54), proxy-cheap (none; 17 09:12), proxy-seller (16 01:47; 17 05:12) |
| ai_overview | 17/18 | proxy-cheap (none; 17 11:52) |
| ai_chatgpt | 14/18 | evomi (16 00:30; 17 04:09), fleetproxy (16 01:02; 17 04:18), geonode (16 00:25; 17 04:01), proxy-cheap (none; 18 04:18) |
| ai_gemini | 14/18 | byteful (16 02:59; 17 06:32), dataimpulse (16 02:47; 17 06:23), decodo (16 02:40; 17 06:14), proxy-cheap (none; 17 22:32) |

What explains the gaps:

- **The daily queue's 28-hour revisit.** For example, shifter google_search started 16 01:21 and is next at
  17 05:21, 28 hours later. The 24h window misses the pair for about 4 of every 28 hours.
- **proxyempire** also lost the night of 15–16 Nov to its earlier pause. There were no browser entries from
  15 21:38 to 16 10:32, so linkedin_public goes from 15 02:05 to 17 10:05.
- **proxy-cheap** counts only from 17 Nov 01:00 (its first US verdict, see c).

## (b) The production settings step for #1268 (22-hour queue) and #1255 (x_web on Chrome)

**Prepared.** `~/atlas/tmp/browser_settings_patch.py` makes the change. It was dry-run on the manager's file and on
browser-1's file, and both show exactly the expected diff:

- `queue_period_minutes` 1440 → 1320;
- `queue_start = 2026-11-18T00:00:00Z` added;
- all nine `every_minutes` 1440 → 1320;
- x_web: engine camoufox → chrome, `browser_seconds` 710 → 740.

**Order:**

1. Deploy the code first. The old code refuses `queue_start` as an unknown field and would plan nothing.
2. Install the file on the manager and on the 3 minis before the chosen midnight.
3. #1268 says restarting the minis is not urgent.

**If the release comes after 18 Nov 00:00 UTC**, `queue_start` must move to the next coming midnight, for example
`2026-11-19T00:00:00Z`. If the file is installed after its `queue_start`, the new queue starts at once and skips the
entries already past in its first period.

**From when every 24h window shows all targets** (the planner of f088f9a1, simulated with the real hosts; this
assumes every planned run succeeds and counts):

- with `queue_start` 18 Nov 00:00: from **18 Nov 00:20 UTC** on;
- with `queue_start` 19 Nov 00:00: from **19 Nov 00:20 UTC** on.

proxy-cheap's own failing runs can still leave single holes.

## (c) Proxy-Cheap

- **First US daily test:** 17 Nov 01:00:00–01:01:12, 1,029 requests, 93% successful, stopped by the unique-IP
  rule.
- **Verdict:** decided 17 Nov 01:00, **counting**, 359 unique IPs. It is the first US verdict proxy-cheap has.
- **Its browser runs count from 17 Nov 01:00** (runs that start after the verdict). The first counted one is
  instagram_web, started 02:58 and finished 03:19.

Next run of each target (today's daily queue), so the time from which each one counts if it succeeds:

| Target | Next start (UTC) |
|---|---|
| x_web | 17 04:45 |
| amazon_pdp | 17 07:25 |
| cloudflare_challenge | 17 09:12 |
| ai_overview | 17 11:52 |
| google_search | 17 13:38 |
| linkedin_public | 17 18:05 |
| ai_gemini | 17 22:32 |
| ai_chatgpt | 18 04:18 |
| instagram_web | already counted 17 03:19 (next 18 06:58) |

All 9 count by about 18 Nov 05:55 (ai_chatgpt starts at 04:18 and takes about 97 minutes), if each run succeeds.

## (d) Checklist: anything switched off or missing

- **Settings file:** the manager's `browser-pulse.toml` and the three minis' `settings.toml` are identical
  (SHA-256 starting `c325d4ca4bb574f9`). Each mini's browser daemon is running, as browser-1, browser-2 and
  browser-3.
- **Hosts:**
  - browser-1: decodo, geonode, iproyal, oxylabs, shifter, soax;
  - browser-2: dataimpulse, evomi, infatica, massive, nodemaven, webshare;
  - browser-3: byteful, fleetproxy, proxy-cheap, proxy-seller, proxyempire, rayobyte.

  That is 18 networks, and none is missing a host.
- **Targets:** all 9 are scheduled, every 1440 minutes; the queue plan; country US; proxy-cheap untargeted (no
  country flag).
- **Paused:** nothing. `pulse/paused-networks.json` is `{}` and `daily/formulas-paused` is empty, both since 16 Nov
  09:05; ProxyEmpire's pause ended then. No login-pause (#1209) alert has ever been raised.

**Last counted run of each network and target** (finish, day hour:min UTC; "-" none yet):

| Network | amazon_pdp | google_search | linkedin_public | instagram_web | x_web | cloudflare | ai_overview | ai_chatgpt | ai_gemini |
|---|---|---|---|---|---|---|---|---|---|
| byteful | 16 11:38 | 16 18:02 | 17 02:47 | 16 07:09 | 16 08:56 | 16 13:45 | 16 16:09 | 16 04:38 | 16 02:59 |
| dataimpulse | 16 11:29 | 16 17:54 | 17 02:39 | 16 07:12 | 16 08:46 | 16 13:35 | 16 16:04 | 16 04:27 | 16 02:47 |
| decodo | 16 11:23 | 16 17:40 | 17 02:27 | 16 06:54 | 16 08:37 | 16 13:22 | 16 15:47 | 16 04:21 | 16 02:40 |
| evomi | 16 07:30 | 16 13:45 | 16 18:39 | 16 03:00 | 16 04:47 | 16 09:40 | 16 11:56 | 16 00:30 | 17 02:58 |
| fleetproxy | 16 07:39 | 16 13:58 | 16 18:49 | 16 03:09 | 16 04:57 | 16 09:46 | 16 12:10 | 16 01:02 | 17 03:09 |
| geonode | 16 07:21 | 16 13:45 | 16 18:35 | 16 02:53 | 16 04:37 | 16 09:24 | 16 11:56 | 16 00:25 | 17 02:52 |
| infatica | 16 03:31 | 16 09:55 | 16 14:44 | 17 03:09 | 16 00:48 | 16 05:39 | 16 08:05 | 17 00:30 | 16 19:10 |
| iproyal | 16 03:19 | 16 09:47 | 16 13:50 | 17 02:58 | 16 00:38 | 16 05:27 | 16 07:52 | 17 00:23 | 16 18:58 |
| massive | 17 03:31 | 16 05:53 | 16 10:39 | 16 19:15 | 17 00:47 | 16 01:42 | 16 04:06 | 16 16:30 | 16 15:11 |
| nodemaven | 16 19:33 | 16 01:56 | 16 06:39 | 16 15:20 | 16 16:50 | 17 01:41 | 17 00:02 | 16 12:34 | 16 11:05 |
| oxylabs | 17 03:21 | 16 05:39 | 16 10:30 | 16 19:01 | 17 00:37 | 16 01:27 | 16 03:47 | 16 16:20 | 16 14:17 |
| proxy-cheap | - | - | - | 17 03:19 | - | - | - | - | - |
| proxy-seller | 17 03:40 | 16 06:03 | 16 10:43 | 16 19:31 | 17 00:57 | 16 01:47 | 16 04:09 | 16 16:42 | 16 15:09 |
| proxyempire | 16 20:27 | 15 22:23 | 15 02:45 | 16 15:18 | 16 16:57 | 17 01:49 | 17 00:08 | 16 12:23 | 16 11:07 |
| rayobyte | 16 15:42 | 17 02:04 | 16 02:48 | 16 11:15 | 16 12:54 | 16 17:48 | 16 20:27 | 16 08:38 | 16 06:49 |
| shifter | 16 19:18 | 16 01:38 | 16 06:30 | 16 14:50 | 16 16:38 | 17 01:27 | 17 03:47 | 16 12:21 | 16 10:48 |
| soax | 16 15:22 | 17 01:37 | 16 02:27 | 16 10:55 | 16 12:36 | 16 17:28 | 16 19:47 | 16 08:20 | 16 06:47 |
| webshare | 16 15:34 | 17 01:51 | 16 02:37 | 16 11:09 | 16 12:47 | 16 17:39 | 16 19:57 | 16 08:31 | 16 06:55 |
