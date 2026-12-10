# Snapshot and compare every API endpoint

`scripts/api/endpoint_snapshot.py` (ENDPOINT-COMPARE-1) asks an API every endpoint with
every parameter variant, saves each answer, and compares two such snapshots field by field.
It proves that a change (the IP-retention rehearsal, RETENTION-REHEARSAL-1, or any release)
leaves every answer of the API as it was.

## Use

```sh
# On the server, with the binary under test: the route list.
siteapi routes --json > routes.json

# Before the change, after it: one snapshot each, to private folders.
python3 scripts/api/endpoint_snapshot.py snapshot --base <api base URL> --routes routes.json --plan
python3 scripts/api/endpoint_snapshot.py snapshot --base <api base URL> --routes routes.json --out <private dir>/before
python3 scripts/api/endpoint_snapshot.py snapshot --base <api base URL> --routes routes.json --out <private dir>/after

# Every request, field by field.
python3 scripts/api/endpoint_snapshot.py compare <private dir>/before <private dir>/after
```

- **`snapshot`** asks with GETs only, `--rate` per second (default 5), each request retried
  `--retries` times (default 4) on 429, 5xx and connection errors (an error answer whose body
  is cut short counts as one), waiting `Retry-After` or 1, 2, 4 ... seconds. Run it again with
  the same `--out` to resume: only requests whose saved answer is missing or not 2xx are asked
  again. It prints a summary (`requests`, `resumed`, `non2xx`, `bytes`, `variants`, `notAsked`,
  `unvaried`, `asOf`) and exits 1 when any answer is not 2xx or a route got no request (a
  source the API under test lists nothing for).
- **`--plan`** prints the requests each route will get and the time at `--rate`, then stops.
  Extra pages and the place answers are found while asking, so they come on top of the count.
- **`--max-values N`** keeps the first N values of each index list (networks, countries,
  targets, place keys), **`--max-pages N`** the first N pages of each paged answer: for a quick
  run. A rehearsal uses neither: every value and every page.
- **`compare`** prints one line per route (`ok` or `DIFF`, variants compared, differing
  variants, the five most frequent differing fields as paths such as `.rows[].ipsSum`) and a
  total, writes every difference (path, before, after, values cut at 200 characters) to
  `compare-report.json` in the after folder (or `--report`, refused inside the repository like
  `--out`), and exits 1 on any difference, any request in one snapshot only, any answer that is
  not 2xx in either, and two snapshots whose as-of differ or is unknown (below). `--allow-status
  404` takes a 404 that both snapshots got as an answer (a variant the data has nothing for);
  it is printed with the total and is a reviewed choice, never a default.
- **`--routes`**: without it the tool runs `go run ./cmd/siteapi routes --json` in `api/`,
  which needs a Go toolchain: only on a development checkout. On a server always pass the
  deployed binary's list, so the routes are exactly those of the API under test.
- **The as-of.** `**.asOf` is volatile, so a snapshot of a build at another time would compare
  equal. So `snapshot` asks `/v1/meta` first and last and records its `snapshot.asOf` as
  `asOf` in `snapshot.json` (written at the start too, so a stopped run keeps it): null when
  there is none, when the two differ (a build landed during the run) or when a resume finds
  another as-of in the folder. `compare` prints
  both and fails unless they are the same; `--allow-asof-change` (printed) compares two builds
  at different times on purpose.

The API under test must not change between the two snapshots except by the change being
tested: on staging, stop ingest and the campaign for the whole rehearsal and build at a fixed
`--as-of`, or every events answer (`/v1/events`, `/v1/events/stats`) differs.

## What is asked

The routes come from the API itself (`api/internal/server/routelist.go`, printed by
`siteapi routes --json`): every GET route of the mux, so no hand-kept list. A registered
answer (`api/answers/README.md`) is listed from its own `Key`: the tool learns the query
parameters it takes (each name of `server.ParamNames` that `Key` does not refuse as
`unknown_parameter`) and, for one with a fixed list, its values (the `allowed` list of the
`invalid_parameter` that `Key` gives a value outside it). A new answer is therefore covered
with no edit here; `TestEveryRouteIsListed` fails when a mux route is not listed and
`TestEveryListedParameterIsTaken` when a listed parameter is refused or another is taken. A
new built-in route (served before the registry) is added to `builtinRoutes`.

Each route is asked with:

- every combination of its path values: each network of `/v1/networks` and `all`, each
  country of `/v1/countries`, each provider of `/v1/coverage`, both place dimensions with every
  place key the place lists gave in that range, the dataset file `/v1/dataset` names and the
  methodology file `/v1/meta` names;
- every `range` (`24h`, `7d`, `30d`) times every `kind` (a network's own kinds; the proxy kinds
  where no network is named), none given included;
- every other parameter alone, at each of its values: codes from the route list, or the
  networks, countries and targets the API lists, a list search (`q`) by the first country code;
- every page of a paged answer (its `pages`).

A parameter with no value source (`since`, `after`, `before`, `product`: times, cursors, free
text) is listed under `unvaried` and never sent.

## What is saved, and where

One file per request under `<out>/answers/` (named by the SHA-256 of the request), holding the
request, its route, status, byte count and the body normalised: parsed JSON (numbers as
numbers, written with sorted keys) without the volatile fields. `<out>/snapshot.json` lists
every request asked. The dataset file and the methodology file are paired by route, not by
their content-hash names.

Snapshots hold the API's full answers: keep them in a private folder outside the repository.
The tool refuses an `--out` inside the checkout, makes the folder mode 700 and every file 600,
and never writes the base URL or an answer body to its output. Delete the folders when the
comparison is reviewed; never commit or attach them.

## The volatile list

`scripts/api/volatile-fields.txt` names the fields removed before an answer is saved and again
before two are compared, one per line: `<route> <path>  # <reason>`. `<route>` is a route
pattern (`/v1/networks/{slug}`) or `*`; `<path>` is keys joined by `.`, with `[]` for any list
item, `*` for any key and `**` for any depth (`**.generatedAt`). A line without a reason is
refused.

Only a field that changes between two builds of the same data belongs there (the build time,
the calculation's ids, the binary's revision). Anything else that differs is a finding. Adding
a line needs review: the pull request that adds it says why the field moves without a data
change.
