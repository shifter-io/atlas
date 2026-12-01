## Removed on 2026-11-14 (target text)

TARGET-TEXT-REMOVE-1 (#989). Targets and ranking profiles are ids and codes in
every answer: the website words them from its own translations keyed by `id` and
by the category code (its commit e858eca8, its switch W2). Their English stays in
the catalog (`site.targets`, `site.ranking_profiles`, `public.targets`) and in
`/v1/codes` (sets `target` and `ranking_profile`, reference text only).
`TestNoRemovedProseField` (`internal/server/prose_scan_test.go`) fails if one
comes back.

**Removed**:

| Field | Where it was | Read instead |
|---|---|---|
| `targets[].label` | `/v1/targets`, `/v1/meta`; dataset `targets[]` (and its `pages`) | `targets[].id` |
| `targets[].passCondition` | `/v1/targets`, `/v1/meta`; dataset `targets[]` (and its `pages`) | `targets[].id` |
| `insights.hardest.label`, `insights.hardest.passCondition` | `/v1/home` (and dataset `pages`) | `insights.hardest.id` |
| `profiles[].label` | `/v1/home`, `/v1/meta`, `/v1/rankings`; dataset `profiles[]` (and its `pages`) | `profiles[].id` |

**Changed in place**: `targets[].category` (`/v1/targets`, `/v1/meta`, dataset
`targets[]`) is a `target_category` code: `baseline`, `ecommerce`, `search`,
`social`, `anti_bot`, `ai_answers` (was `"Baseline"`, `"E-commerce"`, `"Search"`,
`"Social"`, `"Anti-bot"`, `"AI answers"`). `api/scripts/catalog-targets.sql` writes
the codes; the build maps an older row's English name to its code, so the answers
are codes before the catalog is refreshed. Any other value is null (`catalog`).

