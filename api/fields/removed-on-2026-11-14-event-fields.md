## Removed on 2026-11-14 (event fields)

EVENTS-OLD-REMOVE-1 (#993). A `/v1/events` row has the live tape row's shape: `kind`
is the group, changed in place, `event` the code, `values` the numbers. The website
stopped reading these with its W6 switch; `TestNoRemovedProseField` keeps them out of
every `/v1/events` row.

| Field | Where it was | Read instead |
|---|---|---|
| `events[].category` (`"incident"`) | `/v1/events` | `events[].kind`, now the group |
| `events[].data` (the event's raw stored data) | `/v1/events` | `events[].values` |
| `events[].provider` (the framework provider id) | `/v1/events` | `events[].providerSlug`, `events[].providerName` |
| the query `category=` (now 400 `unknown_parameter`) | `/v1/events` | `kind=<group>` |
| an event code in the query `kind=` (now 400 `invalid_parameter`) | `/v1/events` | `event=<code>` |

