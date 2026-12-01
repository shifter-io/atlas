## Removed on 2026-11-14 (coverage country)

COVERAGE-COUNTRY-REMOVE-1 (#992). The last English country name: a Coverage row
is its country code only. The website reads the rows by `columns`, writes the
country's name from `countryCode` and sends a typed country name as `country=`
(its commit c550c8c1, its switch W5). The dataset file's `city_asn` rows never
had the name, so they do not change. The English guard
(`TestNoEnglishInAnswers`) fails if the name comes back.

**Removed**:

| Field | Where it was | Read instead |
|---|---|---|
| `rows[][1]`, column `country` (`columns[1]`) | `/v1/networks/{slug}/coverage` (every range, page, `q` and `country=`) | `countryCode` (`rows[][0]`); every later value moves one position left: read them by `columns` |
| code `country` | `/v1/codes` set `place_column` | none: no list has the column |

