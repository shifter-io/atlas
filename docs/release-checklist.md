# Release checklist

Every production deploy of the API follows these steps. They exist because a change can pass
every test and still break the website: a redirect loop on one URL form that only the website
requests is enough to take every page down. The check below requests every URL the website
uses, in the exact forms it uses, before and after each deploy.

## Which commit

Releases and production deploys come from the `last-known-good` branch, never from the newest
`main`: it is the newest `main` commit where every full-testing job (`full-testing.yml`: lint,
every test, the coverage gates) passed, and Maestro moves it forward only. Pull requests gate
only on a build check, so a newer `main` commit may not have passed full testing yet. An
urgent change whose pull request body carries an `Expedite: <reason>` line may be deployed from
its own `main` commit before `last-known-good` reaches it, with the architect's approval (the
owner's for anything public); a full-testing failure on it is fixed forward, never reverted.

## The site check

`scripts/site-check.sh` requests every URL in `scripts/site-check.urls` (each network from
`/v1/networks`, each range) and, with `--site`, the website's own pages. A URL passes when it
answers 200 with at most one redirect hop and no redirect to itself; an API URL must also answer
valid JSON, and a page must not contain the text "temporarily unavailable". The script prints a
summary line and a Markdown table and exits 0 only when every URL passes.

```sh
scripts/site-check.sh --site <website base> <API base>          # failures and redirects
scripts/site-check.sh --site <website base> --full <API base>   # every URL
scripts/site-check.sh --list <API base>                          # the URL list only
```

When the website starts or stops requesting a URL, update `scripts/site-check.urls` in the same
change: it is the one list of the URLs to check.

## A release with a schema migration

A release whose `SCHEMA_VERSION` (`src/atlas/storage.py`) is higher than the database's is
migrated first, then deployed: the new code refuses the older database (its catalog seed stops
`scripts/server-setup.sh`), and the migration takes exclusive locks, so it runs with the
orchestrator stopped. `server-setup.sh` itself never migrates (SETUP-MIGRATE-1). Before it checks
out the commit or touches the venv it reads the database's version, read-only: an older database
stops it with nothing changed, printing this order for the environment; a newer one stops it,
naming the down step.

Staging first, the whole sequence; then production, the same:

1. Stop the orchestrator: `systemctl --user stop atlas[-staging]-orchestrator.service`.
2. Check that no calculation runs: `systemctl --user is-active atlas[-staging]-calculate.scope`
   prints `inactive`.
3. `bash scripts/server-setup.sh <env> --ref <commit> --migrate-only`. It refuses unless the
   orchestrator and the calculate scope are inactive (checked again before each try), builds the
   commit's own venv in a temporary folder (the same lockfile and Python), runs its
   `atlas db-migrate` with `lock_timeout=3s`, up to 3 tries 30 s apart (the pulse and hourly
   processes may still hold short transactions on `batch_runs`; a run that still cannot get the
   lock after 3 tries waits for the next quiet moment, never forces it), checks that the database
   records the commit's version and checksum, removes the temporary venv and prints the next
   step. It never touches the live venv, the checkout, the units, the API or the droplet wheel.
   `--dry-run` prints the plan.
   A migration runs always via `server-setup.sh --migrate-only`, never a bare `atlas db-migrate`:
   that one sets no `lock_timeout` and can wait for ever on a lock, with others queued behind it.
4. `bash scripts/server-setup.sh <env> --ref <commit>`: the full deploy, as for any release.
5. Start the orchestrator (`systemctl --user start atlas[-staging]-orchestrator.service`) and
   check that it runs and the next calculation passes.

Without `--release` the check compares the base schema only (with it, both layers: the next
section). No other `server-setup.sh` step and no orchestrator start refuses a calculated layer older
than the code (`src/atlas/calculated/store_steps.py`'s
`SCHEMA_VERSION`; the catalog seed checks only `schema_versions`), but the calculation needs it:
`atlas db-migrate` brings it up too, so a release that changes only the calculated layer runs the
same sequence (`--migrate-only` then runs `db-migrate` with the base versions equal).

Rolling back over a migration: stop the orchestrator, check that no calculation runs, run the
down step (`scripts/db/down-v<new>-to-v<old>.sql`, its dry run and then `-v apply=1`), run
`server-setup.sh <env> --ref <old commit>`, start. A full run to the old commit before the down
step stops, naming it.

Schema v25 (IP-RETENTION-2) ships alone, after #1588 is deployed and never in the same deploy as
another migration, and on staging first with every endpoint compared before and after
(RETENTION-REHEARSAL-1). Its migration drops `pool_ips` and `scope_ips` (16.8 GB back at the
commit) and the `ip_observations → ip_addresses` key, reading no row; its short exclusive locks
are why the orchestrator is stopped. A `--migrate-only` try that waits past 3 s for a lock changes
nothing, and the next try comes 30 s later. An anti-wraparound autovacuum on `product_ips`,
`ip_enrichment` or `ip_addresses` does not yield its lock: if every try times out, run again once
it has finished (`pg_stat_progress_vacuum`). Its rollback is `scripts/db/down-v25-to-v24.sql`. It
gives the recreated tables to the roles that use `ip_observations` (SELECT and INSERT to the
upload login, SELECT to readers) and prints each grant: check that the upload login is among them.
After it, the v24 import adds every IP to the recreated, empty pool and scope memberships again,
so `db-status` shows the frozen `unique_ips` counts of pools and scopes jumping (they count each
IP a second time). That is expected after the rollback, not data damage, and it is not
corrected.
The down step runs only with the orchestrator stopped.
CI runs PostgreSQL 17; the down step picks its foreign-key path from `server_version_num` (17:
per leaf partition; 18 and newer: the parent). Staging runs 17.12 (read 9 Dec); production's
version is recorded in the rehearsal inventory. The parent path (18+) is untested in CI: if
either database is on 18, the rehearsal's S4 rollback step is its real test.

## A release from a release branch

While main holds a schema production must not get yet, a production fix is ported, main first, to
a branch `release/vN` cut at production's commit (`release/v24` until schema v25 ships). Its
release commit (the merge commit, tagged `vN-rK`) is not on main, so `server-setup.sh` refuses it
unless it is told the branch: `--release vN`, only together with `--ref <the exact commit>`
(RELEASE-V24-1). With it the script fetches `release/vN` every time and refuses a commit not on
that branch (a commit only on main too) and one whose `SCHEMA_VERSION` is not N; the full run,
`--migrate-only` and `--api-only` all check it. Without it nothing changes: a commit off main is
refused. A release never migrates the storage layer; its calculated layer (derived data, which the
builds make again) it migrates with `--migrate-only` (RELEASE-MIGRATE-1). Both modes compare each
layer's version and checksum in the database, read-only with the live venv, with the commit's,
read from git, and print them; each table must hold exactly one row. They stop, with nothing
changed, on any storage difference, on a calculated layer ahead of the commit's (naming the down
steps) and on one the commit does not know. The order:

1. `bash scripts/server-setup.sh <env> --ref <commit> --release vN --migrate-only` comes first.
   Both layers equal: it prints `nothing to migrate (schema N, calculated M)` and exits 0, and
   needs no stopped orchestrator. The storage layers equal and the calculated layer behind by
   steps the commit knows: it migrates that layer as "A release with a schema migration" above
   describes (the orchestrator stopped and the calculation finished first, the commit's own code
   in a temporary venv, `lock_timeout=3s`, 3 tries), then checks and prints both layers again.
2. `bash scripts/server-setup.sh <env> --ref <commit> --release vN`: the full deploy. A calculated
   layer still behind stops it: run `--migrate-only --release vN` first. If step 1 stopped the
   orchestrator, start it after this step and check that the next calculation passes.
   `--dry-run` with either command prints both layers and what a real run would do, a stop
   included; it needs no stopped orchestrator, and it does not fetch, so the commit must already
   be known there and the main it names down steps from may be an old one (it says so).
3. The operator checks that the tag dereferences to the commit passed (`git rev-parse
   vN-rK^{commit}`).

The rollback is a full run at production's previous commit, with `--release vN` when that commit is
on the release branch (003ff54e, `release/v24` before calculated v25, needs `--release v24`): a
plain run refuses it as not on main. When the release migrated the calculated layer, its down steps
come first: stop the orchestrator, check that no calculation runs, run each step (for calculated v25
`scripts/db/down-calc-v25-to-v24.sql`), its dry run and then `-v apply=1`, run the full
`server-setup.sh` at the previous commit, start. A down step refuses a layer that is not at its own
version, its dry run too: rehearse the dry run after step 1's migration, or on a migrated copy,
never before the migration. The down steps are always taken from main, never from the commit going
back to, which is older than they are: with `--release vN`, a run at that commit before them stops
and names each file, in order, at main's exact commit (`git show <sha>:<file>` prints the text to
run), or says that no down step exists.

## Before asking for a production deploy

1. Deploy the release to staging (a release with a migration: the whole sequence of "A release
   with a schema migration" above).
2. Run the site check on staging. Every URL must pass.
3. Include the check's summary line and table in the deploy request. A request without them, or
   with any failure in them, is not ready.
4. Bring `api/CHANGES.md` up to date with its line files: `python3 scripts/api_changes.py --check`
   prints how many newer lines wait; when any do, run `python3 scripts/api_changes.py --write` and
   merge that change in a pull request of its own before the deploy (`api/changes/README.md`).
   Do the same for `api/FIELDS.md` with `scripts/api_fields.py`: `--check` lists the sections
   edited since its last `--write` (`api/fields/README.md`); both can go in one pull request.
   The same for the docs pages' appended paragraphs: `python3 scripts/doc_paragraphs.py --check`,
   then `--write` when any wait, in that pull request (`docs/paragraphs/README.md`).
5. Read the release's public text (release notes, `api/CHANGES.md`, documentation, the methodology
   page) for neutral wording: no network singled out, the operator of Atlas included; a ranking or
   scoring change described as a method change for every network with its reason; any before/after
   table listing all networks (AGENTS.md, Public repository rules).
6. Check that the API gained or lost no key (API-KEYSETS-1). Capture the public answers into a
   folder before the staging deploy and into a second folder after it, one JSON file per answer
   under the same names in both (for example `overlap-7d.json`, `home-24h.json`,
   `net-<slug>.json`), then run `python3 scripts/api_keysets.py <before folder> <after folder>`.
   It exits 0 when no file has a difference; it prints each difference (a key added or removed,
   a value changing type, a file in one folder only) and exits 1 otherwise. Its docstring gives
   the rules: list items are compared by the union of their keys, event `values` per event kind,
   and `null` or an empty list is no evidence either way. It ignores N/A reasons (API-KEYSETS-2):
   `na`, `naReason` and `naReasons` are data, never keys (`--verbose` lists their changes), and
   an object turned `null` is a difference only when that capture's `na`/`naReasons` does not
   list it. A difference the release means to make
   is listed in `api/CHANGES.md`; any other blocks the deploy. Put its summary line in the deploy
   request, with its `WARN` lines (a key now missing from some items of a list) if there are any.

## Right after the production deploy

1. Run the site check on production with `--site` and the production website base.
2. Open the website's start page and one network page in a browser.
3. If anything fails, roll back to the previous release at once, then investigate. Do not try a
   fix forward on production first.
   A release whose `atlas db-migrate` raised the schema version can only be rolled back after
   its down step (a migration is forward-only; an older release refuses the newer schema). Schema
   v25 has one, `scripts/db/down-v25-to-v24.sql`, and v24 has `scripts/db/down-v24-to-v23.sql`:
   stop the orchestrator, check that no calculate scope is running, run its dry run and then
   `-v apply=1`, install the older release, start (docs/campaign.html, "Rolling back over a
   schema migration"). After the v25 one the frozen pool and scope `unique_ips` counts jump,
   as the section above says.
   The calculated layer has versions of its own: a rollback over calculated v25 (HOUR-TOTALS-1)
   also runs `scripts/db/down-calc-v25-to-v24.sql`, at the same point and the same way.
4. Post the check's summary line and table with the deploy report.
5. Read the deploy's output for `NOTICE: ... differs from this release's unit` (UNIT-DRIFT-1). A
   deploy never installs the orchestrator's unit: the notice lists the lines where the installed
   unit differs from the release's (`- ` installed only, `+ ` release only). It compares the unit
   file only, never its drop-ins: on production `+ Environment=MALLOC_ARENA_MAX=4` keeps showing
   while the operator's drop-in supplies it, and that line is expected. Put them in the deploy
   report. Installing them is a separate step with the owner's go: `campaign manager
   orchestrator-enable --apply` (it restarts the orchestrator). It refuses until `browser-trust
   --apply` has installed the CA bundle and the revocation list the unit's `--client-crl` loads.
   Never copy or render the unit onto the server by hand. A line that cannot wait for that step
   (as `MALLOC_ARENA_MAX=4` on 29 Nov 2026) goes in as an operator drop-in, with its start check,
   and is named in the deploy report (docs/campaign.html, "Which units a deploy installs").
6. A deploy that stops with `the installed atlas in <venv> is not <commit>'s src/atlas; nothing
   was switched` failed the installed-package check (`scripts/server-setup.sh`, `installed`;
   DEPLOY-CHECK-1). It compares the venv's `atlas` package, file for file and byte for byte,
   with what the commit's wheel ships: every file of `src/atlas`, plus each
   `[tool.hatch.build.targets.wheel.force-include]` entry of `pyproject.toml` whose target is
   inside the package (`configs/*` as `atlas/configs/*`, `scripts/db/overlap-combos.sql` as
   `atlas/overlap/overlap-combos.sql`; a folder entry stands for its files). Only `__pycache__`
   is left out. The lines above the message name each file: `differs`, `missing` (in the
   source, not installed), `extra` (installed, not in the source) or `no source` (a
   force-include whose source file the commit lacks). The wheel is checked before anything is
   installed (DEPLOY-CHECK-2): before `uv sync`, the deploy builds the commit's wheel and runs the
   same check on its `atlas/` folder; a stop with `the built atlas wheel of <commit> is not its
   src/atlas; nothing was installed` left the venv, the API and the droplet wheel on the old
   commit, so there is nothing to roll back: report the lines. The droplets get that same
   checked wheel. The check after `uv sync` stays; if only it fails, the orchestrator may already
   run the new code while the API and the droplet wheel stay on the old commit: roll back as in
   step 3 and report the lines.
   `tests/test_installed_check.py` runs the same check on the repository's own wheel in CI, so
   a `pyproject.toml` or file layout the deploy would refuse fails there first.
