## Removed on 2026-11-13 (place codes)

PLACE-CODES-1 (#978). A country is its ISO 3166-1 code only: every language has
the names (browsers' `Intl.DisplayNames`), so the API sends no English country
name. Region, city and network-operator (ASN) names stay: they are names as the
location source writes them. None of these answers is read by the website.

**Removed** (each place keeps its `countryCode`, a country row its `key`):

| Field | Where it was | Read instead |
|---|---|---|
| `rows[].country` | `/v1/networks/{slug}/places` (every dimension), `/v1/networks/all/places`, `/v1/countries/{cc}/cities` and `/regions`, `/v1/places/{region\|city}/{key}` | `rows[].countryCode` |
| `ranges.<range>.countries[].country` | `/v1/networks/{slug}`, `/v1/networks/all` (and their dataset `pages`) | `countryCode` |
| `countries[].country` | `/v1/countries` (and dataset `pages`) | `countryCode` |
| `country`, `ranges.<range>[].country` | `/v1/countries/{cc}` (and dataset `pages`) | `countryCode` |
| `geo[].country` | dataset `providers[].geo[]`, `providers[].productMeasurements.<kind>.geo[]` | `geo[].countryCode` |
| the country-name position of every row | dataset `lists.<slug>.<kind>.<range>.<dimension>.rows[][]` | the list's `columns` (below) |

**Added**: `columns` on `/v1/networks/{slug}/coverage` and on every dataset-file
list: the names of the rows' positions (codes of the `place_column` set,
`api/CODES.md`), so a reader takes each value by its name. `country=XX` on
`/v1/networks/{slug}/coverage` and `/places` (below).

**Changed**: `q` on `/coverage` and `/places` matches codes and served names
(country code, region, city, ASN name, `AS<number>`), no longer English country
names; a page sends a typed country name as `country=`.

The Coverage row's country name (position 1, column `country`) stayed until
the website read the rows by `columns`: "Removed on 2026-11-14 (coverage
country)", below.

A place `key` (`US|NY|New York|New York`) is an opaque id: use it in URLs, never
parse it. `regionCode` joined to `countryCode` with a hyphen (`US` and `NY`:
`US-NY`) is the region's ISO 3166-2 code.

