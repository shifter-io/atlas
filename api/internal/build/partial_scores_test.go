package build

import (
	"encoding/json"
	"fmt"
	"testing"

	"github.com/shifter-io/atlas/api/internal/snap"
)

// partialOverall is a calculation success overall over n card targets with
// its score, rank of 4 and previous score.
func partialOverall(n int, score, rank, previous Num) *snap.SuccessOverall {
	targets := map[string]Num{}
	for i := range n {
		targets[fmt.Sprintf("target_%d", i)] = 9
	}
	status := scoreRanked
	if n < DefaultScoreMinTargets {
		status = scorePartialTargets
	}
	return &snap.SuccessOverall{Score: score, Rank: rank, RankedOf: 4, Status: status, Targets: targets, PreviousScore: previous}
}

// partialNetwork is a residential network whose 24h window and one day have
// the overall over n targets, as the calculation ranked it among four.
func partialNetwork(n int, score, rank, previous Num) snap.Product {
	w := snap.EmptyWindow()
	w.SuccessOverall = partialOverall(n, score, rank, previous)
	day := snap.Day{Start: "2026-11-28T18:10:00+00:00", SuccessOverall: partialOverall(n, score, rank, nan)}
	return snap.Product{Kind: "residential", Windows: map[string]snap.Window{"24h": w}, Days: []snap.Day{day}}
}

// A test network scored on 2 of the 8 targets read 10, rank 1 of 4, and set
// the kind's best: on its window and its day it is partial, unranked, and
// the three full networks are shifted so the best of them reads 10 and
// ranked 1, 2.5 and 2.5 of 3, their gaps and deltas kept.
func TestAPartialScoreIsNotRankedAndSetsNoBest(t *testing.T) {
	t.Parallel()
	s := &snap.Snapshot{Products: []snap.Product{
		partialNetwork(2, 10, 1, 9.5), partialNetwork(8, 9, 2, 8.5), partialNetwork(8, 8, 3.5, nan), partialNetwork(8, 8, 3.5, 8),
	}}
	rankPartialScores(s, DefaultScoreMinTargets)
	type want struct {
		score, rank, of Num
		status          string
	}
	wants := []want{{10, nan, nan, scorePartial}, {10, 1, 3, scoreRanked}, {9, 2.5, 3, scoreRanked}, {9, 2.5, 3, scoreRanked}}
	for i, p := range s.Products {
		for name, o := range map[string]*snap.SuccessOverall{"24h": p.Windows["24h"].SuccessOverall, "day": p.Days[0].SuccessOverall} {
			w := wants[i]
			if o.Score != w.score || o.Status != w.status || fmt.Sprint(o.Rank, o.RankedOf) != fmt.Sprint(w.rank, w.of) {
				t.Errorf("network %d %s: %v rank %v of %v %s, want %+v", i, name, o.Score, o.Rank, o.RankedOf, o.Status, w)
			}
		}
	}
	w1 := s.Products[1].Windows["24h"].SuccessOverall
	if !near(scoreDelta(w1.Score, w1.PreviousScore), 0.5) {
		t.Errorf("delta %v, want the measured 0.5", scoreDelta(w1.Score, w1.PreviousScore))
	}
	if got := successScore(s.Products[0].Windows["24h"]); got.TargetsScored != 2 || got.Status != scorePartial {
		t.Errorf("served %+v, want 2 targets scored, partial", got)
	}
}

// A partial score below the best full one keeps its distance to it; with no
// full score in the group nothing is shifted and nothing ranked; the minimum
// is the flag's.
func TestAPartialScoreMovesWithTheFullOnes(t *testing.T) {
	t.Parallel()
	s := &snap.Snapshot{Products: []snap.Product{partialNetwork(7, 8, 3, nan), partialNetwork(8, 10, 1, nan), partialNetwork(8, 9, 2, nan)}}
	alone := &snap.Snapshot{Products: []snap.Product{partialNetwork(3, 10, 1, nan), partialNetwork(2, 7, 2, nan)}}
	rankPartialScores(s, DefaultScoreMinTargets)
	rankPartialScores(alone, DefaultScoreMinTargets)
	if o := s.Products[0].Days[0].SuccessOverall; o.Score != 8 || o.Status != scorePartial || o.Rank.OK() {
		t.Errorf("7 of 8 targets: %+v, want 8 unranked partial", o)
	}
	if o := s.Products[2].Days[0].SuccessOverall; o.Score != 9 || o.Rank != 2 || o.RankedOf != 2 {
		t.Errorf("a full day %+v, want 9, rank 2 of 2", o)
	}
	for i, p := range alone.Products {
		if o := p.Days[0].SuccessOverall; o.Score != []Num{10, 7}[i] || o.Status != scorePartial || o.RankedOf.OK() {
			t.Errorf("partial-only group %d: %+v, want its score, unranked", i, o)
		}
	}
	lower := &snap.Snapshot{Products: []snap.Product{partialNetwork(7, 6, 3, nan), partialNetwork(8, 8, 1, nan)}}
	rankPartialScores(lower, 7)
	if o := lower.Products[0].Days[0].SuccessOverall; o.Status != scorePartialTargets || o.Rank != 3 {
		t.Errorf("7 targets with a minimum of 7: %+v, want as calculated", o)
	}
}

// Without a partial score the snapshot is unchanged, byte for byte; a held
// window and the days of a network whose 30d window is held are in no group
// and keep their stored values.
func TestNoPartialScoreChangesNothing(t *testing.T) {
	t.Parallel()
	held := partialNetwork(2, 10, 1, nan)
	w := held.Windows["24h"]
	w.Standing = &snap.WindowStanding{Status: snap.StandingFrozen}
	held.Windows["24h"] = w
	held.Windows["30d"] = w
	s := &snap.Snapshot{Products: []snap.Product{partialNetwork(8, 10, 1, 9), partialNetwork(8, 8, 2, nan), held}}
	before, err := json.Marshal(s)
	if err != nil {
		t.Fatal(err)
	}
	rankPartialScores(s, DefaultScoreMinTargets)
	after, err := json.Marshal(s)
	if err != nil {
		t.Fatal(err)
	}
	if string(before) != string(after) {
		t.Errorf("snapshot changed:\n%s\nwant\n%s", after, before)
	}
	rankPartialScores(nil, DefaultScoreMinTargets)
}
