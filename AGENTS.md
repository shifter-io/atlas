## What this repository is

One repository, two parts:

- The framework: the Python library and CLI in `src/atlas/` (tests in `tests/`,
  scripts in `scripts/`, configs in `configs/`, guides in `docs/`). See `README.md`.
  A docs section with a generated part: add a file in its `docs/paragraphs/` folder, never edit the generated section.
- The API: the Go service `siteapi` in `api/` behind the Atlas website, with its
  tests, migrations and documentation (`api/README.md`, `api/FIELDS.md`). It moved here
  from the `proxy-index-api` repository with its history; that repository is frozen and
  takes no new changes. `api/fixtures/` is test input only; `api/` is not part of the
  Python package.

The website is built and deployed from its own repository and reads nothing but the
API; do not add website code here. New numbers the website needs go into the API
(`api/internal/build`, documented in `api/FIELDS.md`).

## Building and testing

Build and test on remote machines (CI or a disposable test server), never on a
workstation.

Precheck: `scripts/precheck.sh`

- The quick check before a push (PRECHECK-1), optional since FAST-MAIN-1: a worker may run
  the line above on a disposable server (Maestro's `maestro-run "scripts/precheck.sh"`) to
  catch lint and coverage findings before full testing does it after the merge. It runs the
  static checks the change needs with CI's own commands, which
  `scripts/ci/precheck.py` reads from `ci.yml` and `api.yml`: privacy, AI attribution,
  neutral wording, commit identities and gitleaks on every change; for Python ruff, ruff
  format, C901, the source limits and the 85% changed-line floor on the tests that name the
  changed modules (not judged when they need the database); for `api/` `gofmt` and `go vet`.
  A file outside these areas, or no git history to list the changed files, runs every check.
  A check it cannot run there is printed as `not checked`: that is not a pass, CI runs it.
  A pushed head may not have run it: the PR's gate is `build`, and full testing after the
  merge runs every check.

Careful paths: `src/atlas/calculated/`, `src/atlas/detect.py`, `src/atlas/traffic.py`, `src/atlas/browser/__init__.py`, `src/atlas/verdicts.py`, `src/atlas/no_exit_answers.py`, `src/atlas/*.sql`, `api/internal/store/migrations/`, `src/atlas/browser/contracts.py`, `src/atlas/orchestrator/browser_ingest.py`, `src/atlas/dbserver/ingest.py`, `src/atlas/providers/credentials.py`, `src/atlas/providers/dbconnect.py`, `src/atlas/proxy_login.py`, `scripts/db/ingest-role*`, `scripts/server-setup.sh`, `scripts/server-setup/`, `src/atlas/campaign/host_deploy.py`, `src/atlas/campaign/host_layout.py`, `src/atlas/campaign/assets/`, `src/atlas/overlap/estimate.py`, `src/atlas/overlap/pairs.py`

- Review lanes (LEAN-1, LEAN-3, Maestro's `RULES.md`): the lean lane is the default: a `docs` or `normal` pull request gets one reviewer who does review and QA in one pass and sets both `maestro/review` and `maestro/qa`. The pull request's tests run after the merge
  (fast main, below): the reviewer judges them by reading them, and full testing on `main` runs
  them; a red round there reverts the merged pull request.
  Only a pull request touching a path above (`*` also matches `/`) is `careful` (a reviewer, then a separate QA run): the paths are the narrow places where a mistake costs production data or security: the calculator inputs that force a full recount, storage formats and migrations, the node-to-server upload format, keys and credentials, the release set-up and unit files, and the two files behind the published exclusive-IP estimate.

- Fast main (FAST-MAIN-1, Maestro's `docs/ci-split.md`): a pull request's only CI gate is
  `build` (`.github/workflows/build.yml`: Python compiles, `uv.lock` matches, the Go code and
  its tests build; under 3 minutes), on the pull request and in the merge queue. Lint, every
  test and the coverage gates run as full testing (`.github/workflows/full-testing.yml`) on
  every push to `main`, one round at a time on the newest `main`, and nightly: it calls
  `ci.yml`, `api.yml` and `public.yml` below, whose check runs are then named `ci / tier1`,
  `api / api`, `public / public-python (1/6)` and so on. A failed round reverts the merged pull
  request (the job names its push's commits as `suspects:`), and the newest commit that passed
  all of it becomes the `last-known-good` branch. Until the required checks move to `build`
  (FAST-MAIN-2), `tier1` and `api` still run on pull requests and in the queue as well.
- Framework: `.github/workflows/ci.yml` (`tier1`) runs on every ready pull request:
  privacy, commit-message, commit-identity and secret checks for every change, then
  for framework code `uv sync --locked`, ruff, the source limits, pytest with a
  PostgreSQL (database tests must not skip) and changed-line coverage of at least 85%
  (in full testing: of every line changed since `last-known-good`).
- API: `.github/workflows/api.yml` runs when `api/`, the framework's SQL
  (`src/atlas/**/*.sql`), the configuration its tests read or a CI file changes:
  `gofmt`, `go vet` and `go test`
  with the database tests against a throwaway PostgreSQL 17 and the framework schema
  read from `src/atlas/` of the same checkout. A framework schema change that
  breaks the API's database tests fixes them in the same pull request. It is one job on
  a 32-CPU server: `gofmt` and `go vet` in the background while every package's tests
  run in parallel, then the latency test `TestServeFromDatabase` (p99 < 2 ms) alone in
  its own process, after everything else, and after it the page latency test
  `TestPageLatency` the same way. `TestPageLatency` enforces `bench.CIGuard`, 5 times
  the staging budgets, with one retry of a request or page over it; a shared CI server
  is too noisy for the strict ones. The strict `bench.StagingBudgets` are measured on
  the staging siteapi by `siteapi bench` (#716) and judged in the final report (#720);
  over one in CI is only a `STAGING-BUDGET` warning in the job summary. See "Tests" in
  `api/README.md`.
- Tests never depend on the runner's speed: fake clocks, waits for the condition, no
  real sleeps or wall-clock upper bounds deciding a result. See
  `docs/testing-time.md`.
- Always build `siteapi` from the current checkout (`cd api && go build
  ./cmd/siteapi`); `api/bin/` is ignored and never committed. An old binary serves
  only the routes it was built with and writes its own migration checksums.
- API migrations are checksummed: never edit an applied migration, even a comment;
  add a new one.

## Live tests without touching production

A live test runs on temporary servers made for it and removed after it; production
keeps running untouched. Details: "Deploy and operating guide" in
`docs/campaign.html` (the staging manager is its `#staging` paragraph, teardown its
section 6).

- Test servers: Maestro's `maestro-run "<cmd>"` creates a disposable server, syncs the
  checkout, runs the command and destroys the server. A server lives for one job:
  chain every step (the PostgreSQL below, then the tests) in that one command.
  `do_test_server.py` (Maestro's tools) is what it runs: `exec` is the same job with
  more options (`--fetch`, `--timeout-minutes`), `destroy` removes a server left by
  `--keep-on-fail`, and `list --project atlas` shows what is still up.
- A staging manager: `atlas campaign manager deploy --environment staging
  --inventory .secrets/campaign-manager-staging.json --mac-key
  ~/.ssh/atlas-campaign-staging …`. Staging has its own inventory, its own Mac
  key, and only `atlas-camp-stg-` resources: the tags `atlas-camp-stg-manager` and
  `atlas-camp-stg-worker`, the firewalls `atlas-camp-stg-manager-fw` and
  `atlas-camp-stg-worker-fw`, and its dated keys. The worker image is production's and
  only read: plan with production's `--images` inventory. Pass the staging
  `--inventory` to every later `campaign` and `campaign manager` step.
- A throwaway PostgreSQL on the test server, never the local one:
  `python scripts/postgres_local.py init --bin-dir <pg bin> --port <free port>
  --ephemeral` (as `ci.yml` does), then point `PG_TEST_ADMIN_FILE` at its
  `.secrets/postgres-admin.toml`. It goes with the server.
- Teardown: `atlas campaign manager teardown --inventory
  .secrets/campaign-manager-staging.json [--after-collect <report> …]`. Add
  `--keep-worker-assets` only to replace the staging manager between runs: it removes
  the manager and its firewall and keeps `atlas-camp-stg-worker-fw` and the staging keys,
  which only the next full teardown removes. End with a full teardown, then check that
  nothing is left: its proof counts all 0 for every `atlas-camp-stg-` tag and the
  campaigns' tags, `unassigned_managers` is empty, and `do_test_server.py list
  --project atlas` shows none of your servers. A failed removal is rerun, never
  done by hand.
- Never touch production: its inventory (`.secrets/campaign-manager.json`) and its
  manager (`atlas-camp-manager-…`), the worker images and `.secrets/campaign-images.json`
  beyond reading them, its database (the local cluster under `.state/postgres` and
  `.secrets/database.toml`), and its firewalls (`atlas-camp-manager-fw`,
  `atlas-camp-worker-fw`). Every `campaign manager` step of a test names the staging
  `--inventory`, and its `deploy` also `--environment staging`.

## How a change reaches main

Code, branches and pull requests live in this repository; every task is one issue in a
separate private issues repository (Issues are off here). Its name is the repository variable
`MAESTRO_ISSUES_REPO` (`gh variable get MAESTRO_ISSUES_REPO`). Read and change issues with
`gh issue ... -R <issues repository>`. A pull request's body starts with
`Closes <issues repository>#<issue>`; a bare `#<n>` names a pull request of this repository
and closes nothing (`maestro-policy` fails it while `MAESTRO_ISSUES_REPO` is set). Issue
numbers kept their old values when the issues moved. GitHub rewrote older pull request
descriptions and comments from `#<n>` to `<issues repository>#<n>` (same number); titles,
reviews, commit messages and documents still say `#<n>`, which is that issue when it was one.

The repository moved from its former organization to `shifter-io` on 18 November 2026; the old
address redirects. Update a local clone with `git remote set-url origin https://github.com/shifter-io/atlas.git`.

Nobody pushes to `main`. Every change is a pull request that GitHub's merge queue
merges (squashed), so `main` is only ever what the queue built; every push to `main` then
runs full testing (`full-testing.yml`, fast main above). What the checks run and how long
they may take: the CI paragraph in `README.md`.

1. Open a ready (not draft) pull request. On its head these must pass: `build`
   (`build.yml`), `maestro-policy` (size, privacy, attribution; `maestro-policy.yml`),
   and the `maestro/review` and `maestro/qa` statuses the reviewer and QA set on that
   same commit; until FAST-MAIN-2 also `tier1` (`ci.yml`) and `api` (`api.yml`). `api`
   runs and is required on every pull request
   and every queue test (CI-GATE-1): when a pull request touches neither `api/`, the
   framework's SQL, the configuration the Go tests read nor a CI file, it finishes green
   in seconds on GitHub's runner, without a CI server or database; otherwise it runs the
   Go build and tests. A new push, a merge of `main` into the branch included, needs review and
   QA again for the new head.
   `maestro-policy` warns above 400 changed production lines and fails above 800 unless the
   body has an owner-approved `Size-exception:` line. The number on a `Size-exception:` line
   is written as `<N> lines` (granted number first) and is maestro-policy's count, added plus
   deleted production lines; maestro-policy fails the PR above that number or when the line
   has no number.
2. Join the queue: `gh pr merge <pr> --auto`. The queue's merge method is squash, so
   pass no method flag. It enters the queue once every check is green.
3. The queue builds the change on top of `main` and the entries ahead of it: `build`
   (until FAST-MAIN-2 also `tier1` and `api`) runs again for the merge commit
   (`merge_group` event), and the queue gate
   (`maestro-queue.yml`) reports `maestro/review`, `maestro/qa` and `maestro-policy`
   for it after checking that they passed on the pull request's head. Nothing is
   re-reviewed. If the combined test fails, the entry leaves the queue and `main` is
   unchanged.
4. Wait without polling GitHub:
   `maestro-wait pr --repo <this repository> --pr <pr> --head <sha>`
   reports `merged`, `checks-failed`, `conflict` or `left-queue`.

`tier1` and `api`'s build and tests each run as one job on their own fresh 32-CPU CI
server (`ci-32cpu`), all their work in parallel there. Both write their slowest tests and
their test step's time to the job summary and the `ci-timing` / `api-timing` artifact;
they warn when a test takes over 60 s or the step over 90 s, and fail when a test takes
90 s or more or the step over 240 s. Trends across runs:
`python3 scripts/ci/timing_history.py [--workflow api] --event merge_group`.

What a run tests (CI-SPLIT-1): the merge queue, dispatches and `api`'s nightly run run
every test. A pull request runs the tests its change can affect, as
`scripts/ci/affected.py` decides it, and writes that scope to its job summary: `tier1`
the test files that import a changed module (directly or not) and the tests that run
subprocesses or read the source tree, and for a change under `api/` (other than its
Markdown) the tests that read `api/` files (the full-coverage gate of whole files then
waits for the queue);
`api` the changed Go packages and every package importing them. Any change the tests
can read that is not a module (configuration, fixtures, SQL, scripts, CI files,
lockfiles), a module `tests/conftest.py` reaches, or `internal/build` or
`internal/server` among the Go packages, runs everything; so does a scope that cannot be
worked out, never "nothing". Lint, format, type, limit and coverage checks always cover the
whole change. Today the `atlas` package imports most modules on import, so nearly every
framework change still runs every test.

Post-merge jobs (FAST-MAIN-1 replaces LEAN-2's "none"): every job of `ci.yml`, `api.yml`
and `public.yml` runs after the merge as full testing, never as a required check. On the 30
queue runs of 1 and 2 December 2026, before the switch,
`tier1` took a median 242 s (p90 252 s) and `api` 217 s (p90 228 s), side by side on their
own servers, and the queue gate's checks a few seconds. `tier1`'s time is its 6,472 tests
spread evenly over 32 workers (each busy 166–192 s, the slowest test 65 s), not a separate
slow part; `api`'s latency tests (about 90 s, alone at its end) finish before `tier1`.

Releases and production deploys come from the `last-known-good` branch by default, the
newest `main` commit where every full-testing job passed (Maestro moves it forward, never
back). An urgent change gets an `Expedite: <reason>` line in its pull request body and may
then be deployed from its `main` commit before the branch reaches it, with the architect's
approval (the owner's for anything public); a failure in its full testing is fixed forward,
never reverted. See `docs/release-checklist.md`.

## Changing an API field

The owner's rule for every change to a served field (HTTP-COST-RETIRE-1, item 14):

- When a calculation changes, update the existing field in place.
- If a new field is unavoidable, remove the old one in the same change, once the website
  has confirmed it switched.
- Never leave two fields with the same meaning.
- Register every new code, and every field that holds codes, in the codes registry
  (`api/internal/build/codes_<area>.go`, so `api/CODES.md` follows), and add one line per
  field added, changed or removed to the API changelog; a breaking change moves
  `build.Contract` to its date.
- The changelog's lines are one file each: add a file in the folder
  `api/changes/<contract date>/`, named `<issue number>-<short name>.md`, never edit the
  combined file `api/CHANGES.md` (`scripts/api_changes.py` writes it; how:
  `api/changes/README.md`). `tier1` fails a hand edit of `api/CHANGES.md`. A list or count
  many pull requests edit is one file per entry, put together by a script (SHARED-LISTS-1).
- `api/FIELDS.md` is one file per section: edit or add it in `api/fields/` (SHARED-LISTS-2).

`api/FIELDS.md` lists what was removed and when (for example "Removed on 2026-11-13
(item 14)"); a scan test keeps each removed field out of every answer.

## Commits

No local paths, emails, private keys, tokens or real IP addresses in a change (the
privacy step), no AI attribution in commit messages, and GitHub noreply addresses only
for authors, committers and co-authors. `tier1` checks all of them on every change,
`api/` included.

## Public repository rules

This repository is public. Everything in it, and everything around it on GitHub, can be read
by anyone and copied at once.

- **Nothing private in public text.** Commits, pull request titles and bodies, reviews and
  comments contain no secrets, credentials, server addresses, hostnames, local paths, private
  organisation names and no details of a security weakness. A weakness is reported, discussed
  and tracked only in the private issues repository. Public text says what was hardened, never
  how it could have been abused.
- **No draft release-candidate pull requests.** A release candidate is tested with
  `workflow_dispatch` on a branch with a neutral name, not by opening a pull request for it.
- **Neutral wording: never single out one network.** In public text (commits, pull request
  titles and bodies, reviews, comments, issue text that can become public, `api/CHANGES.md`,
  documentation and the methodology page) no network is singled out, the operator of Atlas
  included. A ranking or scoring change is described as a method change that applies the same to
  every network, with its reason (fairness, accuracy, coverage), never by its effect on one
  network. A before/after table in public text lists all networks neutrally. Effects on one
  network are discussed only in private issues and private reports. `tier1` checks pull request
  bodies and commit messages for a network name next to a ranking-effect word
  (`scripts/ci/neutral_wording.py`).
- **Production changes need the owner's explicit confirmation**, given for that change.
- **The whole-website check runs before and after every production change**:
  `scripts/site-check.sh`, as `docs/release-checklist.md` describes; a change whose check fails
  is not released, or is rolled back.
- **Issues, the first line of a pull request body and the Maestro commands** follow "How a
  change reaches main" above: issues in the private issues repository, the body starting with
  `Closes <issues repository>#<issue>`, and `maestro-wait`, `maestro-ask` and `maestro-answer`
  run with this repository as `--repo`.

## Private measurement results

- Never commit, push, or publish real IP-bearing measurement results from any provider.
  This includes raw observations, exports, sampled-IP fixtures, logs, and reports;
  GitHub issues, pull requests, and CI artifacts are also prohibited destinations.
- Keep these files in the ignored private local folders (`results/`, `artifacts/`,
  `reports/`, `onboarding-networks/`, `.secrets/`, `.state/`) and on the authorized test
  servers. Never use `git add -f` for results. Permission to push source code does not
  grant permission to publish measurement data.
- Never copy real exit IPs into test fixtures; use reserved documentation addresses
  when substituting for private measurements.

## Local layout

The owner's local checkout (a folder inside the old API clone) is the only working checkout of
this repository; commit and push every change, framework or API, from it. The folder around it
is the old API clone: commit nothing there. Never move the checkout (or its local-only
`.secrets/`, `.state/`, `db-ip/` and Postgres data) anywhere else unless the owner
asks for it.
