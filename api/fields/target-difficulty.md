### Target difficulty

TARGET-DIFFICULTY-FIXED-1 (#901): every target's difficulty, 1 (easy) to 5
(hard), is a **fixed value the owner set** (2026-11-12). It is never derived
from results (success rates, ranks or outcomes) and changes only when the owner
says so. One source of truth, `configs/methodology.toml`:

| target | difficulty | table |
|---|---|---|
| `generic_http`, `generic_https` | 1 | `[http_difficulty]` |
| `amazon_pdp` | 2 | `[browser_difficulty]` |
| `social_web` and its sources `instagram_web`, `x_web` | 3 | `[browser_difficulty]` |
| `google_search`, `cloudflare_challenge` | 4 | `[browser_difficulty]` |
| `linkedin_public` | 5 | `[browser_difficulty]` |
| `ai_answers` and its sources `ai_overview`, `ai_chatgpt`, `ai_gemini` | 5 | `[browser_difficulty]` |

The site catalog (`targets[].difficulty`: every deploy seeds it from these tables,
`atlas db-seed --only targets`; `api/scripts/catalog-targets.sql` holds the same rows)
holds the same values; `tests/test_target_difficulty.py` fails when the
methodology, the catalog or the served head differ from them. Both tables are
part of the methodology id. Where they weigh:

- `scoreWeight` (`/v1/meta`, `/v1/targets` `targets[]`) is the target's weight
  in the **browser** overall (`browserOverall`): the eight browser targets'
  `[browser_difficulty]`. `generic_http` and `generic_https` stay null by
  contract (in no `na`, on both routes): they are not part of the browser overall at all.
- In the **all-targets** challenge overall (`challengeScore`), each browser
  target weighs its `[browser_difficulty]` and each HTTP target its
  `[http_difficulty]`, 1.
- The **success score** (`successScore`, SUCCESS-ALL-8-1) reads no difficulty:
  the 8 card targets weigh the same (`successScore.weights`, 1 each).
- `home_insights.go` fills a target's missing catalog difficulty from these
  weights: config, not results.

