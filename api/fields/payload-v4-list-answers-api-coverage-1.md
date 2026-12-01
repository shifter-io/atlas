## Payload v4 list answers (API-COVERAGE-1)

- A network answer's `productGroups` is its summary's `criteria.groups` (a summary
  without it counts as one), and `requestedCountries` its
  `criteria.requested_countries`, upper case and sorted; the all-networks answer
  sums the groups and joins the countries;
- `requestedCountryStatus[]` (COUNTRY-MIN-IPS-1, #1137, #1253) is each requested country's
  `{country, status, uniqueIps}` from the summary's `criteria.country_status`, in
  country order: `status` (code set `country_status`) `counts` when the network's latest
  daily test there found at least the methodology's `country_min_ips` unique IPs (1 since
  #1253, was 10), or when it is the first test under that minimum of a country that had 50 or
  more (two days in a row, LOWAVAIL-1, #1181: so `counts` can come with `uniqueIps` under the
  minimum, even 0), `too_few_ips` when it found fewer, shown as "low availability" (the
  country's data is left out of every figure until a daily test finds the minimum),
  `no_exits` when it found none at all, shown as "no exits" (left out too), `no_daily_test`
  before the first one (left out too); `uniqueIps` that test's unique IPs (null without
  one). Over several groups a country counts when it counts in one (the most IPs of those),
  else it is `too_few_ips` when a group found some IPs, then `no_exits`, then `no_daily_test`;
  the all-networks answer joins every network's, so there a country `counts` when it counts
  for any network. Empty from a build without the methodology's `country_verdicts`;
- The 24h range's places (COUNTRIES-24H-SPAN-1, #1278) follow the latest daily test, as in 7d
  and 30d: a network's country whose latest daily test before the cutoff counts and started in
  the hour before the 24 hours (25 to 24 hours back: the previous test of the cutoff's hour,
  whose next one is imported after the build, about 50 minutes into the hour) keeps that test in
  the 24h range as a whole. Its exit IPs, places and requests are in the 24h `countries`,
  `regions`, `cities`, `asns` (`exitCountries`, `pool.countries` and the rest), the country,
  region, city, ASN and City × ASN rows, the Coverage rows, the requests and request success
  and the success score's plain-web tries (`success_overall`), so a country tested once a day counts in
  24h whenever its latest verdict at the range's end counts (`requestedCountryStatus`
  `counts`). A country whose latest test does not count is not reached back to. Its time slots
  start before the range, so they do not vote on the time-weighted success rate (as any slot
  cut by the range's start); the 5-minute series, the daily averages and the distinct IPs
  counted over several groups (a network's `uniqueIps`, the `*` totals) stay inside the 24
  hours. A network's last day (`days[]`) is its 24h range, with the same tests. 7d and 30d do
  not change;
- A network's provider `asns` is every ASN row of its 30d network list with IPs,
  most IPs first (then Python's `str()` order).

A build reads every list answer from the compact network lists, their rows read
from the database when needed (API-MEM-1): it keeps no place row per list row. A place list (`/places`, `/v1/countries/{cc}/cities`
and `/regions`, `/v1/networks/all/places`) is its networks' compact lists, merged
and ordered as before (rows of one place key add up; most IPs first, then key,
then network and kind) only when a page is asked for. The build keeps each list's
row count and its first page without `q` as rows (at most 50 a list, about 6 MB
at QA-1; a Coverage list's first page likewise). Every page, the first included,
is rendered when first asked, at fast compression, and kept in the version's page
cache (1,024 pages) until the next build; a first page the cache drops is rendered
again from the rows the build keeps, without merging the list. The Coverage answers
read the City × ASN rows from the list, in list order.

Requests and latency of a place row (MEASURED-FIELDS-1): a country row
(`ranges.<range>.countries[]`, `/places?dimension=country`, country pages) carries the
requests, successes and light-load p50 of the tests that requested that country (daily tests
record their requests per run, not per exit address: the calculator counts a run without
exit-place rows towards its requested country, merged into that country's row) and of the
pulses' rows that exited there. A region, city or ASN row has requests and latency only where
a test records them per place (pulses); for daily tests it has `requests: 0` and a null
`latencyP50`, listed in the page's `na` with `not_measured_per_place`
(api/answers/README.md). A `.../places` page carries `na`, `naReason` and `naReasons` for its
rows (`rows[].latencyP50`); a Coverage row's null `latencyP50` has the
same reason.

On the two test days (the #815 load on `proxy_reviews`) these rows are generated test data
(PLACE-LATENCY-TEST-1, model `place-v1`, scripts/scale/SIMULATE.md "Per-place buckets of the
daily tests"). Each daily test's requests, successes and latency are split over its exit
places in the requested country. So the region, city and ASN rows' `requests`, `successes`
and `latencyP50`, and the Coverage rows' `latencyP50` (`rows[i][7]`), are set where the row
has successes, and null where it has none. The country rows keep their requests and
successes. In production these rows stay as above: `requests: 0`, a null latency,
`not_measured_per_place`.

Latency on the two test days is generated test data too (LATENCY-TRUTH-1, model
`real-median-v1`, scripts/scale/SIMULATE.md "Real latency medians on the stored days"). Each
network's level follows its real successes-only median, so the light-load and under-load
`latencyP50`/`P90`/`P99`, the `speed` breakdown and its rank, and the place, Coverage and tape
latency figures keep the real order of the networks. Exceptions: a network without a real
median keeps a generated level, and networks within about 7 % of each other can swap places
under load, since the generated load runs' factor (1.4) moves by up to ±0.05 per network and
day. Everywhere,
the latency counts successful requests only; a failed request has no latency.

Answers of the network lists (contract K11):

Every page of them that is not a body the build or an LRU holds is cut on request, as are
`/v1/search` and the events answers built on request. At most `--uncached-limit` such answers
(default half the processors, at least 1) are computed at once, and the events fallback's
database reads use at most `--db-requests` connections (default 2). A request that gets neither
within 100 ms answers 503 `busy` with `Retry-After: 1`: retry it then. Cached answers never wait
(SEC-COST-1; the reasons for both defaults are in README, Caching: the guard on uncached work).

| Path | Answer |
|---|---|
| `/v1/networks/{slug}/coverage?kind=&range=&q=&country=&page=` | One page (50 rows) of the network's City × ASN rows with IPs (the headline group's list), most IPs first, ties in list order: `network`, `kind`, `range`, `query`, `page`, `pageSize`, `total`, `pages`, `columns`, `rows`. `columns` names a row's positions (PLACE-CODES-1): `[countryCode, region, city, asn, asnName, usageType, ips, latencyP50, latencyRank, latencyPeers, ipsRank, ipsPeers]` (12 values, below; the country's name went with #992: write it from `countryCode`); read the values by these names. A row is an array of these values: IPs follow K8 (× `breakdown_scale`, rounded half up), `latencyP50` is the row's p50 (null when it has none), the country rank and peers are the provider's `countryLatencyRanks` value of the row's country (null rank, 0 peers when the country has none), and `ipsRank`, `ipsPeers` are the row's own IP rank at its City × ASN, with or without `q`. `q` keeps rows where every word occurs, case-insensitive, in the country code, region, city, `AS<n>` (or the bare ASN number) or ASN name (not the country's name, PLACE-CODES-1); `country` (a two-letter code, any case; 400 otherwise) keeps that country's rows; with `q` or `country` the answer also has `totals` `{ips, countries, cities, asns}` over every matching row (IPs summed as the rows show them, distinct country codes, cities and ASN numbers). |
| `/v1/countries/{cc}/regions?range=&q=&page=` | One page of the country's regions across networks, in the shape and rules of `/cities`. |
| `/v1/places/region/{key}?range=` and `/v1/places/city/{key}?range=` | `generatedAt`, `dimension`, `key`, `range` and `rows`: every network's row in that region or city (the place key of the place lists, an opaque id: pass it URL-escaped as a list row gives it, never parse it), in list order, with `ipsSumRank` and `latencyRank` among the networks of the same kind, as a country answer ranks them. 404 when no network has that key in that range, known from the place keys the build gathers, without reading a row (SEC-COST-1). |
| `/v1/networks/{slug}/places?kind=&dimension=country\|region\|city\|asn&range=&q=&country=&page=` | `q` keeps rows whose code, region, city or ASN name or `AS<number>` contain every word (not the country's name); `country` (a two-letter code, any case; 400 otherwise) keeps that country's rows (an ASN row has none, so none is kept). Each row also has `ipsRank: {rank, peers}` (COVERAGE-IPS-RANK-1), next to its `successScore`: the network's IP rank at that place, from the same stored values as a Coverage row's `ipsRank` and `ipsPeers` (below). The key is absent where the build has no stored rank: a list written before calculated v15, a row without IPs, a list merged from several network lists (the all-networks lists), a country's lists and the rows that have `ipsSumRank` instead (`/v1/countries/{cc}`, `/v1/places/{dim}/{key}`). It is also on the network answer's `ranges.<r>.countries[]`, which are the first rows of its country list. The dataset file's place rows do not carry it. |

A row of a list across networks names its network (API-DOCS-1): the rows of
`/v1/countries/{cc}` (`ranges.<range>[]`), `/v1/countries/{cc}/cities` and `/regions` and
`/v1/places/{region|city}/{key}` each have `network` (the network's slug), `networkName`
(its `name`, the one every answer that names a network uses: `site.providers.name`, else
the snapshot product's `name`, else the capitalised id; "Provider" above) and `kind` (the
row's product category). `places.go` `tagged` and `placelists.go` write the three from the
network's overview row. A network's own lists (`/v1/networks/{slug}/places`,
`ranges.<r>.countries[]`) and `/v1/networks/all/places` leave the three keys out.

A City × ASN row's 12 values, by position:

| # | Name | Meaning |
|---|---|---|
| 0 | `countryCode` | The place's country code. |
| 1 | `region` | The region (state) name. |
| 2 | `city` | The city name. |
| 3 | `asn` | The ASN number (null when unknown). |
| 4 | `asnName` | The ASN's name. |
| 5 | `usageType` | The ASN's usage type (below). |
| 6 | `ips` | The network's distinct exit IPs there (K8: × `breakdown_scale`). |
| 7 | `latencyP50` | The row's latency p50 in ms (null when none). |
| 8 | `latencyRank` | The row's **country's** latency rank (below). |
| 9 | `latencyPeers` | The networks ranked in that country (below). |
| 10 | `ipsRank` | This network's place by distinct exit IPs among the networks seen at the same country, region, city and ASN, in the same kind and range: 1 = most IPs. |
| 11 | `ipsPeers` | The number of networks with IPs at that place, this one included. |

`ipsRank` follows `rankOf` (`api/internal/build/ranks.go`): 1 + the number of
networks with strictly more IPs, so ties share the better rank (500, 500 and
100 IPs rank 1, 1 and 3, all of 3 peers), the same rule as `/v1/places`'
`ipsSumRank`. A place this network alone is seen at is 1 of 1, which is
truthful (a page may hide a rank of 1 of 1). The calculation computes both once
per build when it writes the network lists (calculated v15, `ips_rank` and
`ips_peers` of `calculated_list_rows`, `calculated/ips_rank.sql`: SQL
`rank()` and `count(*)` over the build's network lists of the same kind and
window, by the stored, unscaled IPs). A place is the API's place key
(`placeKeyOf`: country code, region code, region, city, ASN number), not one
stored label: a network's rows of one place (an ASN under two usage types or
names, a country under two names) are summed first, and each of them carries
the place's rank. So the API does no ranking for them. Every Coverage row has IPs, so both
are set on a v15 build; on a list written before v15 both are null.

In a City × ASN row (NET-COUNTRY-RANK-NOTE, NET-USAGE-LABEL):

- `latencyRank` and `latencyPeers` are the row's **country's**
  latency rank among the networks of the same kind, cohort and period, the
  same for every row of that country; they are not a rank of the City × ASN
  row itself. A page that prints the rank under the row's latency should say
  it is the country's.
- `usageType` is the IP database usage type of the ASN as enrichment stored it
  (lower case, null when unknown); the API serves no display label. The
  values seen are `residential`, `consumer`, `business`, `cellular` and
  `hosting` (the calculator also treats `datacenter` as hosting:
  `HOSTING_USAGE_TYPES`). A page maps them, for example `residential` and
  `consumer` to "Residential", `hosting` and `datacenter` to "Hosting",
  `cellular` to "Mobile" and `business` to "Business".

