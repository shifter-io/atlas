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
// the kind's best: on its window and its day it is partial, and the three
// full networks are shifted so the best of them reads 10 and ranked 1, 2.5
// and 2.5, their gaps and deltas kept. With no longer range to fill it from
// (PARTIAL-FILL-1), its window ranks last, 4 of 4; its day is unranked and
// the full days are ranked of 3.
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
	days := []want{{10, nan, nan, scorePartial}, {10, 1, 3, scoreRanked}, {9, 2.5, 3, scoreRanked}, {9, 2.5, 3, scoreRanked}}
	windows := []want{{10, 4, 4, scorePartial}, {10, 1, 4, scoreRanked}, {9, 2.5, 4, scoreRanked}, {9, 2.5, 4, scoreRanked}}
	for i, p := range s.Products {
		for name, o := range map[string]*snap.SuccessOverall{"24h": p.Windows["24h"].SuccessOverall, "day": p.Days[0].SuccessOverall} {
			w := days[i]
			if name == "24h" {
				w = windows[i]
			}
			if o.Score != w.score || o.Status != w.status || fmt.Sprint(o.Rank, o.RankedOf) != fmt.Sprint(w.rank, w.of) {
				t.Errorf("network %d %s: %v rank %v of %v %s, want %+v", i, name, o.Score, o.Rank, o.RankedOf, o.Status, w)
			}
		}
	}
	for i := range 2 { // a full score moved by the offset, a partial one held at 10: both keep 0.5
		o := s.Products[i].Windows["24h"].SuccessOverall
		if !near(scoreDelta(o.Score, o.PreviousScore), 0.5) {
			t.Errorf("network %d delta %v, want the measured 0.5", i, scoreDelta(o.Score, o.PreviousScore))
		}
	}
	if got := successScore(s.Products[0].Windows["24h"]); got.TargetsScored != 2 || got.Status != scorePartial {
		t.Errorf("served %+v, want 2 targets scored, partial", got)
	}
}

// A partial score below the best full one keeps its distance to it; when no
// score of the group has 8 targets the most any has is the minimum (a
// target left out for every network makes no score partial); the minimum is
// the flag's.
func TestAPartialScoreMovesWithTheFullOnes(t *testing.T) {
	t.Parallel()
	s := &snap.Snapshot{Products: []snap.Product{partialNetwork(7, 8, 3, nan), partialNetwork(8, 10, 1, nan), partialNetwork(8, 9, 2, nan)}}
	fewer := &snap.Snapshot{Products: []snap.Product{partialNetwork(2, 10, 1, nan), partialNetwork(6, 9, 2, nan), partialNetwork(6, 8, 3, nan)}}
	rankPartialScores(s, DefaultScoreMinTargets)
	rankPartialScores(fewer, DefaultScoreMinTargets)
	if o := s.Products[0].Days[0].SuccessOverall; o.Score != 8 || o.Status != scorePartial || o.Rank.OK() {
		t.Errorf("7 of 8 targets: %+v, want 8 unranked partial", o)
	}
	if o := s.Products[2].Days[0].SuccessOverall; o.Score != 9 || o.Rank != 2 || o.RankedOf != 2 {
		t.Errorf("a full day %+v, want 9, rank 2 of 2", o)
	}
	for i, p := range fewer.Products { // no network had 8 targets: 6 is the most, so 6 are full
		o, want := p.Days[0].SuccessOverall, [][2]Num{{10, nan}, {10, 1}, {9, 2}}[i]
		if o.Score != want[0] || fmt.Sprint(o.Rank) != fmt.Sprint(want[1]) || (i == 0) != (o.Status == scorePartial) {
			t.Errorf("a group whose most is 6 targets, network %d: %+v, want %v", i, o, want)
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

// In the build's order, the held ranks placed after the partial rule
// (HELD-RANK-1): the full ones are shifted among themselves, the frozen
// one, at its kept score and stored rank 2, ranks among them with its kept
// status, and the partial one, with no longer range to fill it from, ranks
// last, counted in rankedOf (PARTIAL-FILL-1).
func TestAPartialScoreBesideAHeldOne(t *testing.T) {
	t.Parallel()
	held := partialNetwork(8, 9.5, 2, nan)
	w := held.Windows["24h"]
	w.Standing = &snap.WindowStanding{Status: snap.StandingFrozen}
	held.Windows["24h"] = w
	s := &snap.Snapshot{Products: []snap.Product{held, partialNetwork(2, 10, 1, nan), partialNetwork(8, 9, 3, nan), partialNetwork(8, 8, 4, nan)}}
	rankPartialScores(s, DefaultScoreMinTargets)
	rankHeld(s)
	type want struct {
		score, rank, of Num
		status          string
	}
	wants := []want{{9.5, 2, 4, scoreRanked}, {10, 4, 4, scorePartial}, {10, 1, 4, scoreRanked}, {9, 3, 4, scoreRanked}}
	for i, p := range s.Products {
		o, w := p.Windows["24h"].SuccessOverall, wants[i]
		if o.Score != w.score || o.Status != w.status || fmt.Sprint(o.Rank, o.RankedOf) != fmt.Sprint(w.rank, w.of) {
			t.Errorf("network %d: %v rank %v of %v %s, want %+v", i, o.Score, o.Rank, o.RankedOf, o.Status, w)
		}
	}
}
