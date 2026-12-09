package build

import (
	"encoding/json"
	"maps"
	"slices"
	"testing"
	"time"

	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
	"github.com/shifter-io/atlas/api/internal/store"
)

// EXPIRED-LASTGOOD-1: a measured network's expired Atlas Score is ranked and
// served as its last good value, never N/A.

const (
	expiredScoredAt = "2026-12-08T10:00:00+00:00"
	// expiredMethod is the test snapshot's methodology id.
	expiredMethod = "method-now"
)

// expiredWindow is a 7d window with a balanced score of value, state, rank
// and previous rank, measured or held (status).
func expiredWindow(value Num, state string, rank, previous Num, status string) snap.Window {
	at := expiredScoredAt
	return snap.Window{
		Scores: map[string]snap.Score{RankingProfile: {Score: value, Rank: rank, PreviousRank: previous, State: state, ScoredAt: &at,
			MethodologyID: expiredMethod}},
		Standing: &snap.WindowStanding{Status: status},
	}
}

func expiredSnapshot(windows map[string]snap.Window) *snap.Snapshot {
	s := &snap.Snapshot{Methodology: snap.Methodology{ID: expiredMethod}}
	for _, id := range slices.Sorted(maps.Keys(windows)) {
		s.Products = append(s.Products, snap.Product{Provider: id, Kind: "residential", Cohort: "c", Windows: map[string]snap.Window{"7d": windows[id]}})
	}
	return s
}

// balancedRanks is each network's 7d balanced rank and previous rank.
func balancedRanks(s *snap.Snapshot) map[string][2]Num {
	out := map[string][2]Num{}
	for _, p := range s.Products {
		b := p.Windows["7d"].Scores[RankingProfile]
		out[p.Provider] = [2]Num{b.Rank, b.PreviousRank}
	}
	return out
}

func sameRanks(t *testing.T, got, want map[string][2]Num) {
	t.Helper()
	for id, w := range want {
		if g := got[id]; g[0].OK() != w[0].OK() || g[0].OK() && g[0] != w[0] || g[1].OK() != w[1].OK() || g[1].OK() && g[1] != w[1] {
			t.Errorf("%s: rank, previous %v, want %v", id, g, w)
		}
	}
}

// A measured network whose score of 60 expired, already expired in the
// build before (no stored previous rank), is ranked among the ready ones by
// 60: 2nd. The one it passes shows no move (its stored previous rank, from
// a ranking without it, moves by one); the one above keeps its own.
func TestAMeasuredExpiredScoreRanksByItsValue(t *testing.T) {
	t.Parallel()
	s := expiredSnapshot(map[string]snap.Window{
		"a":       expiredWindow(80, "ready", 1, 1, snap.StandingMeasured),
		"b":       expiredWindow(50, "ready", 2, 2, snap.StandingMeasured),
		"r":       expiredWindow(40, "retained", 3, 3, snap.StandingMeasured),
		"expired": expiredWindow(60, scoreExpired, nan, nan, snap.StandingMeasured),
	})
	rankHeld(s)
	sameRanks(t, balancedRanks(s), map[string][2]Num{"a": {1, 1}, "expired": {2, nan}, "b": {3, 3}, "r": {4, 4}})
}

// Two already expired scores, one tied with a ready one: ties share the
// better rank, a network tied with an expired score is not moved by it, and
// one below both is moved by two.
func TestTwoExpiredScoresAndATie(t *testing.T) {
	t.Parallel()
	s := expiredSnapshot(map[string]snap.Window{
		"a":   expiredWindow(80, "ready", 1, 1, snap.StandingMeasured),
		"tie": expiredWindow(60, "ready", 2, 2, snap.StandingMeasured),
		"b":   expiredWindow(50, "ready", 3, 3, snap.StandingMeasured),
		"e70": expiredWindow(70, scoreExpired, nan, nan, snap.StandingMeasured),
		"e60": expiredWindow(60, scoreExpired, nan, nan, snap.StandingMeasured),
	})
	rankHeld(s)
	sameRanks(t, balancedRanks(s), map[string][2]Num{"a": {1, 1}, "e70": {2, nan}, "tie": {3, 3}, "e60": {3, nan}, "b": {5, 5}})
}

// In the first build it is expired the calculation's previous ranks already
// count it (it was retained, and ranked, before): none moves.
func TestAJustExpiredScoreMovesNoPreviousRank(t *testing.T) {
	t.Parallel()
	s := expiredSnapshot(map[string]snap.Window{
		"a":       expiredWindow(80, "ready", 1, 1, snap.StandingMeasured),
		"b":       expiredWindow(50, "ready", 2, 3, snap.StandingMeasured),
		"expired": expiredWindow(60, scoreExpired, nan, 2, snap.StandingMeasured),
	})
	rankHeld(s)
	sameRanks(t, balancedRanks(s), map[string][2]Num{"a": {1, 1}, "expired": {2, 2}, "b": {3, 3}})
}

// A held window's expired score follows HELD-RANK-1: ranked as the same
// window with a ready score, at its floor, never by its value alone.
func TestAHeldExpiredScoreFollowsTheHeldRule(t *testing.T) {
	t.Parallel()
	ranks := func(state string) map[string][2]Num {
		s := expiredSnapshot(map[string]snap.Window{
			"a":    expiredWindow(80, "ready", 1, 1, snap.StandingMeasured),
			"b":    expiredWindow(50, "ready", 2, 2, snap.StandingMeasured),
			"held": expiredWindow(90, state, 3, 3, snap.StandingFrozen),
		})
		rankHeld(s)
		return balancedRanks(s)
	}
	want := map[string][2]Num{"a": {1, 1}, "b": {2, 2}, "held": {3, 3}}
	sameRanks(t, ranks(scoreExpired), want)
	sameRanks(t, ranks("ready"), want)
}

// No expired window with a value, one without a value (never ready), or
// one whose value is by an earlier methodology (expired from historical:
// retain() keeps it expired) leaves every rank as published, even ranks no
// rule would give.
func TestWithoutALastGoodScoreRanksAreLeftAsPublished(t *testing.T) {
	t.Parallel()
	old := expiredWindow(85, scoreExpired, nan, nan, snap.StandingMeasured)
	score := old.Scores[RankingProfile]
	score.MethodologyID = "method-before"
	old.Scores[RankingProfile] = score
	s := expiredSnapshot(map[string]snap.Window{
		"old":   old,
		"a":     expiredWindow(80, "ready", 2, 5, snap.StandingMeasured),
		"b":     expiredWindow(90, "retained", 1, 1, snap.StandingMeasured),
		"never": expiredWindow(nan, scoreExpired, nan, nan, snap.StandingMeasured),
		"h":     expiredWindow(95, "historical", nan, nan, snap.StandingMeasured),
	})
	before, _ := json.Marshal(s)
	rankHeld(s)
	if after, _ := json.Marshal(s); string(after) != string(before) {
		t.Errorf("moved:\n%s\nwas\n%s", after, before)
	}
}

// The served score carries its stored state and the time of its value; a
// score without a value has no time, and a network without a score neither.
func TestTheServedScoreSaysHowOldItIs(t *testing.T) {
	t.Parallel()
	v := scoreView(expiredWindow(60, scoreExpired, 2, nan, snap.StandingMeasured).Scores[RankingProfile])
	if model.SV(v.ScoreState) != scoreExpired || model.SV(v.ScoredAt) != "2026-12-08T10:00:00.000Z" {
		t.Errorf("state %q, scoredAt %q", model.SV(v.ScoreState), model.SV(v.ScoredAt))
	}
	v = scoreView(expiredWindow(nan, "incomplete", nan, nan, snap.StandingMeasured).Scores[RankingProfile])
	if model.SV(v.ScoreState) != "incomplete" || v.ScoredAt != nil {
		t.Errorf("no value: state %q, scoredAt %v", model.SV(v.ScoreState), v.ScoredAt)
	}
	if v = scoreView(snap.EmptyScore()); v.ScoreState != nil || v.ScoredAt != nil {
		t.Errorf("no score: %+v", v)
	}
}

// The rankings list a measured network with an expired score of 75 by it,
// with its rank, its state and the time of its value, the networks below it
// shown not moving.
func TestTheRankingsServeAnExpiredScore(t *testing.T) {
	t.Parallel()
	pg := heldPages(t, heldScores, func(doc map[string]any) {
		for slug, rank := range map[string]any{"net00": 1, "net01": nil, "net02": 2, "net03": 3} {
			editWindow(doc, slug, "7d", func(w map[string]any) {
				b := w["scores"].(map[string]any)["balanced"].(map[string]any)
				b["rank"], b["previous_rank"], b["state"], b["scored_at"] = rank, rank, "ready", expiredScoredAt
				b["methodology_id"] = doc["methodology"].(map[string]any)["id"]
			})
		}
		editWindow(doc, "net01", "7d", func(w map[string]any) {
			w["scores"].(map[string]any)["balanced"].(map[string]any)["state"] = scoreExpired
		})
	})
	r7 := pg.Rankings["7d"]
	for i, slug := range []string{"net00", "net01", "net02", "net03"} {
		r := rowOf(t, r7, slug)
		if r.Position != i+1 || r.Rank != Num(i+1) || r.Standing.Rank != Num(i+1) || r.Peers != 4 || slices.Contains(r.NA, "rank") {
			t.Errorf("%s: position %d, rank %v, standing %+v, peers %v, na %v", slug, r.Position, r.Rank, r.Standing, r.Peers, r.NA)
		}
		if slug != "net01" && (r.PreviousRank != Num(i+1) || model.SV(r.ScoreState) != "ready") {
			t.Errorf("%s: previous %v, state %q", slug, r.PreviousRank, model.SV(r.ScoreState))
		}
	}
	e := rowOf(t, r7, "net01")
	if e.Score != 80 || model.SV(e.ScoreState) != scoreExpired || model.SV(e.ScoredAt) != "2026-12-08T10:00:00.000Z" {
		t.Errorf("expired row: score %v, state %q, scoredAt %q", e.Score, model.SV(e.ScoreState), model.SV(e.ScoredAt))
	}
}

// The movers' earlier rank places a build's last good score by its value,
// as the API ranked it then; a build without one keeps its stored ranks.
func TestTheMoversEarlierRankPlacesAnExpiredScore(t *testing.T) {
	t.Parallel()
	then := time.Date(2026, 11, 28, 12, 0, 0, 0, time.UTC)
	rows := []store.RankRow{
		{AsOf: then, Network: "a", Kind: "residential", Rank: 1, Score: 80},
		{AsOf: then, Network: "b", Kind: "residential", Rank: 2, Score: 50},
		{AsOf: then, Network: "expired", Kind: "residential", Score: 60, Expired: true},
		{AsOf: then.Add(time.Hour), Network: "b", Kind: "residential", Rank: 2, Score: 50},
	}
	for i, want := range map[int]Num{0: 1, 1: 3, 2: 2, 3: 2} {
		if got := placedRank(rows[i], rows); got != want {
			t.Errorf("%s at %s: %v, want %v", rows[i].Network, rows[i].AsOf, got, want)
		}
	}
}
