## The dataset file of a v4 build (API-DATASET-2, DATASET-SIZE-2)

A v4 build's dataset file holds what the pages use (contract K11, the owner's
rule on DATASET-SIZE-1): every page answer, and of every network list its first
page, its exact total and its page count (owner decision on DATASET-SIZE-2,
2026-11-06: option 1). Every further page, a search and the lists built across
networks are read from the API, which still serves every page.

- **`providers`:** from the network summaries. A network's City × ASN rows are
  its Coverage answer's (`lists.*.city_asn` holds its first page).
- **`pages`:** as before (see "Page answers in the dataset file"), plus
  `/v1/countries` and every `/v1/countries/<CC>`, byte for byte.
- **`lists`:** between `pages` and `snapshot`:
  `lists[slug][kind][range][dimension]`, ranges `24h`, `7d` and `30d`, dimensions
  `country`, `region`, `city`, `asn` and `city_asn` in that order. Each is one
  list, `{"total": <rows>, "pages": <pages>, "columns": [<name>, ...], "rows": [<row>, ...]}`:
  `total` and `pages` are the list answer's own (`pages` = `total` ÷ 50, rounded
  up, 0 for an empty list), `columns` the names of a row's positions (codes of
  `place_column`; a scored place row adds `successScore`) and `rows` its first
  page (at most 50 rows), each row an array without the country's name
  (PLACE-CODES-1):

| Dimension | Row | List |
|---|---|---|
| `country` | `[countryCode, ipsSum, requests, successes, latencyP50, successScore]` | `/v1/networks/{slug}/places?kind=&dimension=&range=` without `q` |
| `region` | `[countryCode, regionCode, region, ipsSum, requests, successes, latencyP50, successScore]` | The same |
| `city` | `[countryCode, regionCode, region, city, ipsSum, requests, successes, latencyP50, successScore]` | The same |
| `asn` | `[asn, asnName, ipsSum, requests, successes, latencyP50, successScore]` | The same |
| `city_asn` | `[countryCode, region, city, asn, asnName, usageType, ips, latencyP50, latencyRank, latencyPeers, ipsRank, ipsPeers]` | `/v1/networks/{slug}/coverage?kind=&range=` without `q`: the City × ASN rows with IPs of the network's headline list, most IPs first (ties in list order) |

A place row is the answer's row (merged across the network kind's lists, in
the answer's order: most IPs first, then key) with the fields the place rows of
`/places` show, in that answer's key order, without the derived `key` and without the fields a dimension never has. Its `countryCode`
is the upper-case code of the key; IPs are the served values (K8: × the window's
`breakdown_scale`, rounded half up); `requests` is the row's completed requests;
a missing number or name is `null`. Networks (by slug) and their kinds are in
the order the all-networks list merges them, the snapshot's; a published group
of a provider kept off the site (`listed = false`) has no network and so no
lists here, although the all-networks list counts it.

How a reader regenerates a list's first page (`TestTheDatasetFileHoldsEveryListsFirstPage`
does exactly this, from the file alone, and reads every further page from the
answers):

- **Place key:** `country`: the country code; `region`: `CC|regionCode|region`;
  `city`: `CC|regionCode|region|city`; `asn`: the number.
- **The page:** `scope` `<slug>/<kind>`, `query` `""`, `page` 1, `pageSize` 50,
  and the list's `total`, `pages` and rows; a Coverage page has `network` and
  `kind` instead of `scope`.
- **Page 2 and on, searches (`q`), `/v1/networks/all/places`,
  `/v1/countries/{cc}/cities` and `/regions` and `/v1/places/{dimension}/{key}`:**
  from the API. The file no longer holds every row, so it cannot regenerate them.

The file's lists are the first pages the build keeps (`build.DatasetLists`), so
writing it reads no list row from the database. It is compressed at gzip level 6
and brotli quality 5 (4 MB window). At SUM-MEM-1's run A shape (18 networks ×
249 countries, `TestTheRunADatasetFileIsSmallAndQuickToWrite`) the file is about
9.2 MB (gzip 0.5 MB) and is written, with its `.gz` and `.br`, in about 0.3 s; the
test fails above 15 MB or 2 s. With every list row it was about 0.5 GB.
