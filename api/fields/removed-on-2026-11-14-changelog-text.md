## Removed on 2026-11-14 (changelog text)

CHANGELOG-TEXT-REMOVE-1 (#990). The website writes every changelog line from the
entry's `event` code and `values` (its commit 7ea75831, its switch W3), with numbers
in the visitor's format and country names from the ISO codes; for a coded event it
reads none of these fields. `TestNoRemovedProseField` keeps them out of every
answer, list page and the dataset file's `pages`.

| Field | Where it was | Read instead |
|---|---|---|
| `title` (`{key, params}`: `pool_grew`, `{"v1": "30.0%"}`) | `/v1/changelog` `entries[]`; `/v1/networks/{slug}` `changelog[]`; the dataset file's `pages` copies | `event` (the same code) and `values` |
| `detail` (`{key, params}`: `not_seen_7d`, `{"v1": "Mayotte, Syria"}`) | the same | `values` (`lostCountryCodes`, `uniqueIps`, `fromRate`, `toRate`, ...) |
| `delta` (1 dp) | the same | `values.delta` or `values.deltaPct` (the same number) |
| `unit` (`pts`, `%`, `countries`) | the same | the unit of the `values` key in `/v1/codes` set `change_event` |

A catalog row (`site.changelog`, `event` `catalog`) loses its `delta` and `unit` too;
its headline and detail were already not served (#962). It keeps `kind`, `network`,
`severity`, `agoSeconds`, `source` and its kind's `values`, each null (`catalog`). The
dataset file's own `changelog[]` rows (`ChangeEvent`) keep `delta` and `unit`.
The code sets `change_title`, `change_detail` and `change_unit` are gone from
`/v1/codes` with the fields they coded.

