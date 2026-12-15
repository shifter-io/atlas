- changed (values only, no shape change): a frozen network (`measurementState.status` `frozen`) whose Atlas Score had
  already expired when it froze (`scoreState` `expired`, so the framework stored no rank to keep it at) is ranked by its
  value with the measured networks, as a measured network's expired score (EXPIRED-LASTGOOD-1), never N/A: `rank`,
  `standing.rank`, `peers` and `standing.peers` (`/v1/rankings` and `/v1/home` `networks[]`, `/v1/networks/{slug}`
  `profile.score`, the dataset file's copies) and its list position, where `rank` and `standing.rank` were null. The
  networks below it keep their `previousRank` place (moved one per such network above), its own `previousRank` stays the
  stored one (null), and the `/v1/changelog` movers place a build with one by the same rule, so it shows no jump. Its
  `scoreState` stays `expired` and `scoredAt` the time of its value; the `/v1/codes` `score_state` `expired` text names
  frozen networks too. A frozen score with a stored rank keeps HELD-RANK-1's rule, a stopped one ranks last, and an
  expired score without a value, or whose value is by an earlier methodology, stays unranked; the Success x/10,
  challenge, browser and target score ranks are not affected. API-only, no recount (HELD-EXPIRED-RANK-1; `api/FIELDS.md`,
  "An expired score of a measured network"). Not breaking: the contract stays 2026-11-19.
