### Codes (`/v1/codes`)

Every code an answer sends is in one registry (`api/internal/build/codes_*.go`, CODES-CATALOG-1),
served as `/v1/codes` and written to [CODES.md](CODES.md) with the conventions every answer
follows; every field in [answers/codes.md](answers/codes.md). A task that adds a code, or a
field that holds codes, registers it there in the same change (`build.RegisterCodeSet` from an
`init()` in its area's file), and `TestEveryServedCodeIsRegistered` fails on a value at a
registered path that is not a code of its set. `/v1/version` and `/v1/codes` carry `contract`,
the date of the last breaking change; [CHANGES.md](CHANGES.md) lists every field added, changed
or removed under its date.

