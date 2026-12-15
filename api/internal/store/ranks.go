package store

import (
	"context"
	"time"

	"github.com/jackc/pgx/v5"
)

// RankRow is one network's 30d balanced rank and score in a kept published
// build older than the current one: the changelog's movers compare a
// network's rank now with its rank at the start of each range
// (api/answers/changelog.md).
type RankRow struct {
	AsOf    time.Time
	Network string // the head network's id, the snapshot product's ID
	Rank    int32
	Score   float64 // NaN when the payload has none
	// Kind is the network's kind, and Held whether its 30d window was held
	// in that build (STANDING-FREEZE-1): the build's ranks are placed again
	// by the API's rule for a held window, from the scores (HELD-RANK-1,
	// build/held_ranks.go). Expired is whether its 30d window was measured
	// or frozen with an expired balanced score that has a value, unranked by
	// the calculation (Rank 0) and ranked by its score by the API
	// (EXPIRED-LASTGOOD-1, HELD-EXPIRED-RANK-1, build/expired_ranks.go).
	Kind    string
	Held    bool
	Expired bool
}

// RankHistoryDays is how far back the rank read goes: the longest range.
const RankHistoryDays = 30

// rankHistorySQL is every ranked head network of each published build of the
// RankHistoryDays before the build $1, oldest first, and every one the API
// ranks by its expired last good score (RankRow.Expired: a measured or
// frozen 30d window, its rank 0, its value by the build's methodology). The calculator keeps one published build a day for
// 30 days (calculated/store_retention.py).
const rankHistorySQL = `SELECT b.as_of, n->>'id', coalesce((n->'windows'->'30d'->'scores'->'balanced'->>'rank')::integer, 0),
 coalesce((n->'windows'->'30d'->'scores'->'balanced'->>'score')::float8, 'NaN'::float8),
 coalesce(n->>'kind', ''), coalesce(n->'windows'->'30d'->'standing'->>'status' IN ('frozen', 'stopped'), false),
 jsonb_typeof(n->'windows'->'30d'->'scores'->'balanced'->'rank') IS DISTINCT FROM 'number'
 FROM public.calculation_builds b JOIN public.calculated_snapshots s ON s.build_id = b.build_id
 CROSS JOIN public.calculation_builds cur
 CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(s.payload->'networks') = 'array'
  THEN s.payload->'networks' ELSE '[]'::jsonb END) n
 WHERE cur.build_id = $1 AND b.published AND b.as_of < cur.as_of
  AND b.as_of >= cur.as_of - make_interval(days => $2)
  AND (jsonb_typeof(n->'windows'->'30d'->'scores'->'balanced'->'rank') = 'number'
   OR (n->'windows'->'30d'->'scores'->'balanced'->>'state' = 'expired'
    AND jsonb_typeof(n->'windows'->'30d'->'scores'->'balanced'->'score') = 'number'
    AND n->'windows'->'30d'->'scores'->'balanced'->>'methodology_id' = b.methodology_id
    AND coalesce(n->'windows'->'30d'->'standing'->>'status', 'measured') <> 'stopped'))
 ORDER BY b.as_of, 2`

// loadRanks reads the rank history (RankRow) of the snapshot's build; none
// without a snapshot.
func (in *Inputs) loadRanks(ctx context.Context, tx pgx.Tx) (err error) {
	if in.Snapshot == nil {
		return nil
	}
	in.Ranks, err = collect(ctx, tx, rankHistorySQL, func(r pgx.Rows, v *RankRow) error {
		return r.Scan(&v.AsOf, &v.Network, &v.Rank, &v.Score, &v.Kind, &v.Held, &v.Expired)
	}, in.Snapshot.BuildID, RankHistoryDays)
	return err
}
