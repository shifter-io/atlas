# Atlas on the Canada server: overnight report (13–14 November 2026)

Local file for the owner (never on GitHub). Server addresses and passwords are not written
here: they are in your private runbook and your secrets folder.

## In short (state at 07:55 UTC, 14 November)

- **The public names work** from the Canada server: `atlas.shifter.io` (production) and
  `staging.atlas.shifter.io` (staging), through Bunny, which fetches from plain HTTP ports
  8080 and 9080 (no secret header, your choice). Both run `main` 5724495d with the values-only
  API (contract 2026-11-14; every removed field is gone).
- **Production's API reads the new database** (since 06:51 UTC). It holds no results yet, so
  the site shows empty values until the first calculation; the 1-hour CDN cache is off until
  then (30 s). **Staging** reads the two test days (old database server's `proxy_reviews`).
- **Nothing measures yet.** Both managers are installed and **off**. No hourly tests, pulses,
  census, browser runs or archive. The 3 Mac minis are prepared and stopped.
- **DigitalOcean:** London, Toronto staging and the old API server were copied, checked file by
  file, photographed (snapshots) and **deleted**; none of our servers is left there.
- **Slack** reports production's services (restarts, failures, recoveries); staging's alerts
  were removed on your decision.

## Which code runs where (checked 09:00 UTC, 14 November)

| | Production | Staging |
|---|---|---|
| API (serving colour) | `main` **ddee4bc5**, blue, health "ok", CDN cache off until the first publish (30 s) | `main` **ddee4bc5**, blue, health "ok", default cache 30 s |
| Manager code on disk | `main` ddee4bc5 (`~/atlas/production/venv`, command `atlas`) | `main` ddee4bc5 (`~/atlas/staging/venv`) |
| Manager running | no (checked once at 22:16 UTC on 13 Nov, then disabled) | no (never started) |
| Manager database | new server, `proxy_reviews` | old server, `proxy_reviews` (since 14 Nov 05:5x; manager off) |
| API database | **new server, `proxy_reviews`** (since 14 Nov 06:51 UTC; empty until the first calculation), read-only login | old server, `proxy_reviews` (the test days), read-only login |
| Mac minis | `main` ddee4bc5 installed (browser fixes #1065/#1066), production settings and keys, service stopped | |

History: fcd3f43 (13 Nov 21:56), 23ade3d (the Atlas rename, 22:24), af02cada (14 Nov 03:19:
the security tasks and the CDN purge), abf052f8/7252d05 (05:5x–06:33: the English-text
removals), **5724495d** (06:46–06:48: plain HTTP origins, Slack for production only). After
each install every check was repeated. The repository is `Zeus-Development/atlas`; the server's
own copy (`~/atlas/repo.git`) is at ddee4bc5 (14 Nov 08:54–08:58: success-rate % fields removed, #900;
the network answers gain `attemptsPerSuccess` and `challengeScore`).

**DigitalOcean now (06:38 UTC):** none of our servers is left; the other droplets on the
account are short-lived test and build machines of the development tools.

## 1. The new production database (done 20:52 UTC)

What was there: 88 empty tables (0 rows each, counted one by one) left by an earlier copy of
the structure, which the install tools refuse to reuse.

What I did, with the orchestrator's approval:
- The runbook said "drop the whole `public` folder of the database and rebuild it". That
  folder also holds a monitoring add-on (`pg_stat_statements`) that belongs to the database
  server's administrator, which we could not have put back. So instead, in one step that
  would have undone itself on any surprise, I re-checked that all 88 tables were empty,
  removed **only our own** empty tables, and kept the add-on, the folders and their
  permissions. A copy of the permissions and of the empty structure is on the Canada server
  (`~/atlas/tmp/dbcheck/`).
- Then, as the runbook says: structure version 15 (both parts), reference data (11 targets,
  249 countries, 8 regions plus the browser region), one key per network for the 3 Mac minis
  (18 keys, stored owner-only on the server, never shown), the permissions the check asked
  for, the website's catalog, the 18 price lists and 72 price records, and the settings
  (location data, raw files and browser settings paths; archive, browser runs, census and
  pulses all **off**). Final check: no missing permission, 18 networks.

## 2. DigitalOcean: copied, checked, deleted (done 21:09 UTC)

| Server | Copy on the Canada server | Check | Snapshot (kept) | Deleted |
|---|---|---|---|---|
| London manager `pi-camp-manager-20261103-c6ee` (id 615418271) | `~/atlas/archive/london` | 26,458 files and 48 links, 804,190,341 bytes: the SHA-256 lists made on DigitalOcean and on the copy are identical | `pi-camp-manager-20261103-c6ee-final-20261113` (id 254456206, lon1) | 21:02 UTC |
| Toronto staging manager `pi-camp-stg-manager-20261109-c124` (id 617413485) | `~/atlas/archive/toronto` | 104,510 files and 186 links, 4,882,860,918 bytes: identical lists | `pi-camp-stg-manager-20261109-c124-final-20261113` (id 254456225) and the later `…-final2-20261113` (id 254456521), tor1 | 21:08 UTC |

- Copied: everything in `/opt` (also the test folders `replay-614`, `sim-718`, `api-up-830`
  and `real-815` with the database copy taken before the test days), `/root` without download
  caches, our `/tmp` files, the service files and a full log export
  (`root/atlas-export/journal-short-iso.txt`).
- Not copied, as the plan says: passwords and keys. Each one was compared by fingerprint
  (never shown) with your secrets folder or keychain and matches: database logins, the
  DigitalOcean key, the storage key, the Shifter login. The only keys found nowhere else
  belonged to those servers alone (their own certificate, browser certificate authority,
  test-machine key, admin password): useless now that the servers are gone.
- The London server held the private production **browser settings file**; it is in the copy
  (`~/atlas/archive/london/files/opt/proxy-index-campaign/.secrets/browser-pulse.toml`).
- The first Toronto copy differed in 4 files because another worker was still using that
  server (an API deploy check). The orchestrator had it stop; I copied again, the lists then
  matched, and I took a fresh snapshot before deleting.
- Nothing else was deleted that night: not the test-machine images, firewalls, storage
  (Spaces), tags or any other server.
- **Old API server** (deleted 14 Nov 06:38 UTC on your decision, once the domains were set):
  no website traffic since its name stopped resolving; final copy of its configuration in
  `~/atlas/archive/api-final-20261114` (18 files, identical lists), an earlier full copy in
  `~/atlas/archive/api-baseline-20261113`, final snapshot `pi-api-tor1-20261103-final-20261114`.
  The operator scripts are next to your private runbook (`atlas-canada-operator-scripts-2026-11-13`).

## 3. The install (done 13 Nov 22:29 UTC, updated 14 Nov 03:24 UTC)

- **Both environments** installed with `scripts/server-setup.sh` and the manager deploy:
  tools in `~/atlas/bin`, code in `~/atlas/<env>/src`, the API in blue/green services, one
  Caddy for both, Slack alerts every 2 minutes.
- **Checks passed (both environments):** the API's health report is "ok"; six answers return
  200 (version, rankings, Shifter's network page, overlap, search, the dataset download);
  through Caddy the answer is 200 with the secret header and 403 without it or with a wrong
  one, also from outside the server. The manager ports do not answer from outside.
- **Slack:** "alerts installed" was posted for both environments. Restart test: I killed the
  staging API once; it came back by itself within 10 s and Slack got "restarted" and
  "recovered". (It also got a "could not restart" message at the moment of the kill, which
  is wrong: a follow-up for the alerts task.)
- **Production manager:** started once at 22:16 UTC with every planner, the browser queue and
  the archive off and the hourly calculation held, checked healthy (no alerts; every job
  either skipped as intended or ok), then switched off at 22:18: disabled, no process, ports
  closed, the hourly test timer cannot start. No DigitalOcean machine was created (list
  before and after: only the old API server).
- **Staging manager:** installed but **not started** (orchestrator's decision): its database at
  the time (`proxy_reviews_staging`) held 752 old planned batches and a calculation 3 days
  behind, which the manager would have processed at once on the shared old database server.
- **Staging database:** its calculated part was one version behind the current code, so the
  staging API could not start. With the orchestrator's approval I upgraded it in place
  (version 14 to 15: two empty columns added, 6 seconds, check passed). Production's old
  database was not touched.
- The origin keys for Bunny are in your secrets folder: `bunny-origin-key-production.txt` and
  `bunny-origin-key-staging.txt`.
- **API login on the new database (security task #1013):** the check now asks that the API's
  login read only the tables the API uses. I applied every statement our admin login may run
  (one transaction, new database only), then proved the API still works with that login on
  the new database: all 57 of its database statements run, and a temporary API on the server
  answered "ok" and 200 on every page (stopped again). The old database, which serves the
  website, was not changed. What only the database server's administrator can do is in the
  morning list.
- **Re-check at 05:06 UTC (the auditor reported the API login could read all tables again):**
  not so on the new database: as `proxy_api` on the new server, `ip_addresses`,
  `ip_observations`, `nodes`, `settings` and `test_runs` are refused and the API's tables
  allowed. The server's statement log shows no grant after the 22:37 revokes, and the catalog,
  price and migration scripts contain no grant. The finding matches the **old** server's
  `proxy_reviews` (same name; the logins in `.secrets/production/` point there), where the API
  login still reads everything because that database was left unchanged on purpose.
- **New database, website catalog (#986, #987):** the site part of the database was upgraded
  (versions 4 and 5: provider headquarters and use cases as codes, trial prices as numbers),
  then the catalog and all 18 price lists were loaded again. Result as the tasks describe:
  15 of 18 networks have a headquarters country (nodemaven, proxy-cheap and Shifter state
  none), all 18 have use cases, 10 have trial numbers (Shifter on purpose none), all 181 plans
  have an audience and pool kinds.
- **Live security check** (`scripts/server-security-check.sh`, run at 03:20–03:36 UTC from a
  short-lived test server outside OVH, both environments, the new database server only):
  passed: no open UDP port; without the secret header an empty 403; plain HTTP refused (400)
  without details; TLS 1.2/1.3 only; certificate names nothing but `atlas-origin`; the upload
  ports closed. **Failed, all fixed by your morning steps 1, 2 and 9:** remote login port 2222
  open to everyone; remote login still accepts passwords; the new database server's port 5432
  open to everyone and still asking for a password on unencrypted connections. Not testable
  from outside: the panel firewall against other OVH machines. The CDN part waits for DNS.
- Private files on the server (folder `~/.config/atlas/<env>/`, owner-only): each manager's
  database login (production: the new database; staging: the old server's `proxy_reviews`),
  each API's read-only login (production: the new database; staging: the old server's
  `proxy_reviews`),
  the 18 networks' logins (production) or Shifter's (staging), the DigitalOcean key, the
  storage key (production), the Slack webhook. The deploy inputs are in your secrets folder
  under `atlas-canada/` (inventories, database files, the recorded go for the check).
- The temporary administrator logins I used for the database work were deleted from the
  Canada server at the end (22:40 UTC); no service needs them. `~/atlas/tmp/` holds only
  tools, an old code copy and the database undo files.

## What did not work or was left

- **The 3 Mac minis** could not be reached overnight; after you installed our key they were
  prepared this morning (see "Mac minis").
- **Staging manager health check:** not done (see above).
- **Production manager after the rename:** its service files were written on 13 Nov at 22:16 with the
  old command name `proxy-index`, which the rename replaced by `atlas`. They are disabled and
  cannot start; before launch, `orchestrator-enable --apply` (in the :15–:50 window, with your
  go) rewrites them for `atlas`.
- **CDN purge at each publish** (#1006) is not switched on: it needs the Bunny API key on the
  server (you chose no key for now), so after a new build Bunny can show the old answers for up
  to the cache time. The 1-hour cache itself is off until the first real publish.
- A setup-script fault (it checked a removed answer, `/v1/search-index`) stopped the first
  install; it was fixed on main (PR #1042) before the install you have now.

## CDN origin and cache (14 Nov, owner's simple setup)

- **Plain HTTP origins for Bunny:** `http://<Canada address>:8080` (production) and `:9080`
  (staging) answer without any header (no secret header, no Bunny key, owner's decision). Added
  by hand to the running Caddy at 06:18 UTC so Bunny worked at once; since 06:48 UTC the setup
  script writes them itself (PR #1061 merged, both environments set up again from 5724495d) and
  the hand-made files are gone. Public names `atlas.shifter.io` and `staging.atlas.shifter.io`
  verified: contract 2026-11-14, every field the changelog removed is gone, no vendor name,
  `/v1/home` 117 kB.
- **Cache:** both environments now send the default 30 s (production's 1-hour setting,
  `s-maxage=3600` with tag `atlas-data`, is set aside until the first publish, see below);
  `/v1/version` 5 s; `/healthz` and errors are never cached. There is no purge on publish (no
  Bunny key).
- **Slack alerts:** staging's are removed (owner's decision); production's still run.

## Production API on the new database (14 Nov 06:51 UTC, owner's decision)

- The production API now reads the new database server's `proxy_reviews`. It holds no
  calculation yet, so the site shows empty values (the API answers 200 with empty content; it
  does not crash). The 1-hour CDN cache is **off** until the first real publish, so Bunny keeps
  those empty answers only 30 s. Pages Bunny had cached before 06:51 kept the test-day copy
  until about 07:50 UTC (or until a purge in the Bunny panel).
- **Turn the 1-hour cache back on after the first published calculation (and at launch):**
  `mv ~/.config/atlas/production/api.env.cdn-1h-20261114 ~/.config/atlas/production/api.env`,
  then a blue/green switch.
- **Rollback to the test days:** no longer a running colour (the 08:54 deploy restarted both
  colours on the new database); to go back, restore `~/.config/atlas/production/database-api.toml.olddb-20261114`
  as `database-api.toml` and do a blue/green switch.

## Mac minis (prepared 14 Nov 06:1x UTC; service stays stopped)

| Mini | Host | Before | Now |
|---|---|---|---|
| mac-mini-one | browser-1 | code a3cc6d50 (7 Nov), old 24-hour-test settings (8 browsers, every 2–4 h), London tokens and certificates; system service installed but disabled; 4 other small servers of yours running (untouched) | code `main` abf052f8 with the browser extra; production settings; the new production network keys; the Canada manager's certificate; check passed |
| mac-mini-two | browser-2 | same code and settings; **no** system service installed | same as above; check passed |
| mac-mini-three | browser-3 | same as mini-one (service installed, disabled) | same as above; check passed |

- Every replaced file is kept beside the new one as `*.bak-london-20261114`; the old app
  versions are kept in `~/proxy-index-browser/app/`; nothing was deleted.
- The settings are the repository's production template (2 browsers per mini, each network
  and target once a day, 100 tries) with the real inputs from London's copy; the same file is
  the production manager's `~/.config/atlas/production/browser-pulse.toml`.
- `atlas browser-node --check` passed on all three: 6 networks each, Camoufox 158.0.1-beta.41
  opens, daily load 74%.
- **Not yet:** each mini's client certificate. The tool issues it only while the production
  manager is switched on, so it is a launch step (below). The system service file needs your
  administrator password, so a ready copy waits in each mini's
  `~/proxy-index-browser/service/com.proxyindex.browser-node.daemon.plist.atlas-canada`
  (the `atlas` command and the Canada manager on port 8444).

**Minis at launch** (after `orchestrator-enable --apply` for production):
1. For each mini: `atlas campaign manager browser-cert --inventory .secrets/atlas-canada/production-manager.json --host browser-<n> --out <private folder>`,
   then copy `browser-<n>.key` and `.crt` to that mini's `~/proxy-index-browser/` (mode 600).
2. **Done for you (14 Nov 15:52 UTC), with your agreement to use the minis' password from your
   keychain (never shown):** on each mini the service now has its new name, `io.atlas.browser-node`;
   it is installed and switched off, and the old `com.proxyindex.browser-node` is removed. At launch
   we switch it on ourselves; you type nothing.
3. The Canada server's OVH firewall must admit port 8444 from the minis' home address.

## At launch (what is left; each needs your go)

1. **Production manager:** `atlas campaign manager orchestrator-enable --inventory .secrets/atlas-canada/production-manager.json --owner-go <your go file> --apply`
   in a :15–:50 window. It also rewrites the manager's service files (since 14 Nov 15:39 UTC
   they already use the `atlas` command; before that they named `proxy-index` and could not start). Hourly tests are a separate go
   (`hourly-enable`).
2. **Mac minis:** the client certificates, then we switch the service on (see "Minis at launch").
3. **CDN cache: nothing to do.** Since the first calculation (14 Nov 18:06 UTC) each answer
   tells Bunny to keep it exactly until the next update (about once an hour), so readers never
   see an old calculation. The fixed 1-hour setting is not needed and stays switched off.
4. Already done this morning, no launch step left: staging reads the test days (05:5x UTC);
   production's API reads the new database (06:51 UTC).

## Your morning list

1. **Database servers: access lists** (needs the database administrator login, which we do
   not have). On each of the two database servers, in `pg_hba.conf`:
   - allow encrypted connections only (`hostssl`) from the Canada server's address and from
     your office (the old API server is gone and no longer needs access);
   - then reject everything else (`host all all 0.0.0.0/0 reject` and
     `hostnossl all all 0.0.0.0/0 reject`), then `SELECT pg_reload_conf();`;
   - in the OVH panel, open 5432 on each database server to the same addresses only (the
     audit found OVH's panel does not filter OVH-internal traffic, so `pg_hba` is the real
     gate). The London and Toronto managers are gone, so they no longer need access.
2. **Canada server, OVH panel firewall:** remote login on **port 2222** (not 22) from your
   office only; **8080 and 9080 from everyone** (Bunny's origin; 8445/9445 may stay closed now
   that Bunny uses plain HTTP); 8444 from the minis' home address only; "TCP established";
   everything else denied. (Password logins for
   remote login: **done by you** this morning; key login checked working, a password attempt
   is refused.)
3. **Bunny: DONE by you** (plain HTTP origins 8080/9080, no secret header, no API key). If you
   later want the purge at each publish, put the Bunny API key into `.secrets/bunny-api-key.txt`
   and the operator installs it.
4. **DNS: DONE by you** (`atlas.shifter.io`, `staging.atlas.shifter.io` work).
5. **Old API server: DONE** (14 Nov 06:38 UTC, on your decision once the domains were set):
   `pi-api-tor1-20261103` (615533460) deleted after a final checked copy
   (`~/atlas/archive/api-final-20261114`) and a final snapshot
   (`pi-api-tor1-20261103-final-20261114`). Its firewall `pi-api-tor1-20261103-fw` is now
   attached to nothing; you may delete it. The two old `pi-api-tor1-pre-resize*` snapshots are
   yours to keep or delete.
6. **Mac minis:** prepared this morning (see "Mac minis" above); left for launch: the client
   certificates; the service on each mini (new name `io.atlas.browser-node`) is switched on by us.
7. **Staging manager** (installed, never started): since 05:5x UTC it points at the old
   server's `proxy_reviews` (the two test days). Starting it would plan, check and calculate
   in that database, so decide first whether the test days may change; until then it stays off.
8. **Snapshots** to delete after 13 December (30 days):
   `atlas-camp-manager-20261103-c6ee-final-20261113`,
   `atlas-camp-stg-manager-20261109-c124-final-20261113`, `…-final2-20261113` and
   `atlas-api-tor1-20261103-final-20261114` (about $1–2 a month together; renamed from `pi-…`
   on 14 Nov, same ids).
9. **New database server, administrator statements** (needs the `postgres` login on the new
   server; printed by `atlas db-server check --sql` at 03:2x UTC, file
   `~/atlas/tmp/dbcheck/gaps-af02.sql` on the Canada server):
   - `REVOKE SELECT ON public.pg_stat_statements FROM "proxy_api";` and the same for
     `pg_stat_statements_info`;
   - `ALTER ROLE "proxy_api" CONNECTION LIMIT 20;` and `SET statement_timeout = '30s'`,
     `idle_in_transaction_session_timeout = '60s'`, `temp_file_limit = '1GB'`;
   - `REVOKE EXECUTE ON FUNCTION pg_catalog.lo_creat(integer), lo_create(oid),
     lo_from_bytea(oid, bytea) FROM PUBLIC;`
   - for the databases `postgres`, `proxy_scale` and `template1`: `REVOKE CONNECT ... FROM
     PUBLIC` and `GRANT CONNECT` to `proxy_admin` and `proxy_reviews` (see the file).
   (`default_transaction_read_only = 'on'` is already set there.) The production API reads the
   new database since 06:51 UTC: after the `ALTER ROLE` lines, restart its serving colour
   (`systemctl --user restart atlas-api@$(cat ~/atlas/production/api/serving)` as `dev-a`).
   The same check should later run on the old database server too, but only after the
   website no longer reads it.
10. **DigitalOcean firewalls: done** on your word (05:32 UTC): `pi-camp-manager-fw`
   (6a1ccc69-…) and `pi-camp-stg-manager-fw` (384b5175-…) were attached to nothing and are
   deleted. Kept: `atlas-camp-worker-fw`, `atlas-camp-stg-worker-fw` (the test machines'; renamed from `pi-camp-…` on 14 Nov) and
   `pi-api-tor1-20261103-fw` (the old API server's, now attached to nothing: you may delete it). The old inventories
   (`.secrets/pi-account/campaign-manager.json`, `.secrets/campaign-manager-staging.json`)
   still name the deleted servers; the new ones are in `.secrets/atlas-canada/`.
11. **Risk to read:** the new production database is called `proxy_reviews`, like the old
    test-days database. The test and cleaning tools recognise production by that name, so
    they treat **both** as production (the safe direction: nothing treats the new one as a
    test copy). The optional server-identity check from the plan would tell them apart.
12. **The Atlas names in DigitalOcean (done 14 Nov 15:37 UTC).** The project is now called
    "Atlas"; the test machines' firewalls, their labels ("tags"), the 6 SSH keys and 6 saved
    copies ("snapshots") now start with `atlas-` instead of `pi-` (same ids). The archive now
    uses a new storage folder ("bucket") `atlas-archive`, with its own key that can open only
    that folder; your copy of its settings is `.secrets/atlas-canada/production-spaces-atlas-archive.toml`.
    **Your decision:** the old folder `proxy-index-archive` is not empty: it holds 368 files
    (323 MB) of browser test results from 7–8 November. Keeping it costs nothing extra; we
    recommend keeping it until you no longer need those test days, then deleting it.
