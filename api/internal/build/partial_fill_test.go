package build

import (
	"encoding/json"
	"fmt"
	"maps"
	"slices"
	"testing"

	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
)

// PARTIAL-FILL-1: a range's card target we did not run takes its score from
// the network's shortest longer range that has it, so the score is ranked.

// fillCard is the kind's 8 card targets: the 2 HTTP ones and 6 browser ones.
var fillCard = []string{"generic_http", "generic_https", "b1", "b2", "b3", "b4", "b5", "b6"}

// fillTestOverall is a calculation success overall on targets (weight 1 each)
// with its stored (shifted) score, rank among of, and previous score.
func fillTestOverall(targets map[string]Num, score, rank, of, previous Num) *snap.SuccessOverall {
	weights := map[string]Num{}
	for t := range targets {
		weights[t] = 1
	}
	status := scoreRanked
	if len(targets) < len(fillCard) {
		status = scorePartialTargets
	}
	return &snap.SuccessOverall{Score: score, Rank: rank, RankedOf: of, Status: status, Targets: targets, Weights: weights, PreviousScore: previous}
}

// even is every card target at v.
func even(v Num) map[string]Num {
	out := map[string]Num{}
	for _, t := range fillCard {
		out[t] = v
	}
	return out
}

// fillNetwork is a residential network with an overall per range.
func fillNetwork(slug string, windows map[string]*snap.SuccessOverall) snap.Product {
	p := snap.Product{Provider: slug, Kind: "residential", Cohort: "c", Windows: map[string]snap.Window{}}
	for label, o := range windows {
		w := snap.EmptyWindow()
		w.SuccessOverall = o
		p.Windows[label] = w
	}
	return p
}

// proxyCheap is the 8 Dec production case on a fixture: three networks
// measured on all 8 targets (mean distances 9, 8 and 7), and proxy-cheap
// whose browser entry is paused, tried in its 24h and 7d ranges only on the
// 2 HTTP targets (9.7 and 10: mean 9.85, the calculation's best, so the
// others read 0.15 more), and on all 8 in 30d, its browser targets at 6.
// Each range is stored as the calculation shifts and ranks it.
func proxyCheap() *snap.Snapshot {
	http := func() map[string]Num { return map[string]Num{"generic_http": 9.7, "generic_https": 10} }
	thirty := even(6)
	thirty["generic_http"], thirty["generic_https"] = 9.7, 10
	pc := fillNetwork("proxy-cheap", map[string]*snap.SuccessOverall{
		"24h": fillTestOverall(http(), 10, 1, 4, 9.5),
		"7d":  fillTestOverall(http(), 10, 1, 4, 9.5),
		"30d": fillTestOverall(thirty, 7.9625, 4, 4, nan), // mean 6.9625 + the 30d offset 1
	})
	out := &snap.Snapshot{Products: []snap.Product{pc}}
	for i, mean := range []Num{9, 8, 7} {
		ranges := map[string]*snap.SuccessOverall{}
		for _, label := range []string{"24h", "7d"} {
			ranges[label] = fillTestOverall(even(mean), mean+0.15, Num(i+2), 4, nan)
		}
		ranges["30d"] = fillTestOverall(even(mean), mean+1, Num(i+1), 4, nan)
		out.Products = append(out.Products, fillNetwork(fmt.Sprintf("m%d", i), ranges))
	}
	return out
}

// proxy-cheap's 7d score is filled from 30d on its 6 browser targets:
// ranked, 4 of 4, at its mean over all 8 (6.9625) plus the full networks'
// offset (0.85, their best reads 10), its delta kept; the other networks
// keep the scores and ranks they have without it, only rankedOf counts it.
// Its 24h score is filled from 30d too, not from the filled 7d. The 30d
// range, missing no target, is unchanged byte for byte.
func TestAMissingTargetIsFilledFromALongerRange(t *testing.T) {
	t.Parallel()
	s := proxyCheap()
	thirtyBefore := rangeJSON(t, s, "30d")
	rankPartialScores(s, DefaultScoreMinTargets)
	rankHeld(s)
	wants := []struct{ score, rank Num }{{7.9625, 4}, {10, 1}, {9, 2}, {8, 3}}
	for _, label := range []string{"24h", "7d"} {
		for i, p := range s.Products {
			o, w := p.Windows[label].SuccessOverall, wants[i]
			if !near(o.Score, w.score.F()) || o.Rank != w.rank || o.RankedOf != 4 || o.Status != scoreRanked {
				t.Errorf("%s %s: %v rank %v of %v %s, want %v rank %v of 4 ranked", label, p.Provider, o.Score, o.Rank, o.RankedOf, o.Status, w.score, w.rank)
			}
		}
		o := s.Products[0].Windows[label].SuccessOverall
		if !near(scoreDelta(o.Score, o.PreviousScore), 0.5) {
			t.Errorf("%s delta %v, want the measured 0.5", label, scoreDelta(o.Score, o.PreviousScore))
		}
		served := successScore(s.Products[0].Windows[label])
		want := filledFrom("30d", "b1", "b2", "b3", "b4", "b5", "b6")
		if served.TargetsScored != 8 || !slices.Equal(*served.Filled, want) || served.Weights["b1"] != 1 || served.Targets["b6"] != 6 {
			t.Errorf("%s served %+v filled %v, want 8 targets, %v", label, served, *served.Filled, want)
		}
	}
	if after := rangeJSON(t, s, "30d"); after != thirtyBefore {
		t.Errorf("30d changed:\n%s\nwant\n%s", after, thirtyBefore)
	}
}

// filledFrom is targets filled from range from.
func filledFrom(from string, targets ...string) []model.FilledTarget {
	out := []model.FilledTarget{}
	for _, t := range targets {
		out = append(out, model.FilledTarget{Target: t, Range: from})
	}
	return out
}

// rangeJSON is every network's overall of range label, as JSON.
func rangeJSON(t *testing.T, s *snap.Snapshot, label string) string {
	t.Helper()
	var out []*snap.SuccessOverall
	for _, p := range s.Products {
		out = append(out, p.Windows[label].SuccessOverall)
	}
	b, err := json.Marshal(out)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

// A target no range scored (b6, never run) leaves the score partial: what
// can be filled is, the shortest longer range first (b1 from 7d for 24h),
// and every such network ranks last on one place, counted in rankedOf.
func TestATargetInNoRangeRanksLast(t *testing.T) {
	t.Parallel()
	seven := map[string]Num{"generic_http": 9, "generic_https": 9, "b1": 5}
	thirty := map[string]Num{"generic_http": 9, "generic_https": 9, "b1": 4, "b2": 4, "b3": 4, "b4": 4, "b5": 4}
	residual := func(slug string) snap.Product {
		return fillNetwork(slug, map[string]*snap.SuccessOverall{
			"24h": fillTestOverall(map[string]Num{"generic_http": 9, "generic_https": 9}, 9, 2, 4, nan),
			"7d":  fillTestOverall(maps.Clone(seven), 9, 2, 4, nan),
			"30d": fillTestOverall(maps.Clone(thirty), 9, 2, 4, nan),
		})
	}
	full := func(slug string, v Num) snap.Product {
		return fillNetwork(slug, map[string]*snap.SuccessOverall{"24h": fillTestOverall(even(v), v, 1, 4, nan)})
	}
	s := &snap.Snapshot{Products: []snap.Product{residual("r1"), residual("r2"), full("f1", 10), full("f2", 8)}}
	rankPartialScores(s, DefaultScoreMinTargets)
	for i, want := range []Num{3, 3, 1, 2} {
		o := s.Products[i].Windows["24h"].SuccessOverall
		if o.Rank != want || o.RankedOf != 4 {
			t.Errorf("network %d: rank %v of %v, want %v of 4", i, o.Rank, o.RankedOf, want)
		}
	}
	o := s.Products[0].Windows["24h"].SuccessOverall
	want := append(filledFrom("7d", "b1"), filledFrom("30d", "b2", "b3", "b4", "b5")...)
	if o.Status != scorePartial || !slices.Equal(o.Filled, want) || len(o.Targets) != 7 {
		t.Errorf("residual %+v, want partial with %v filled", o, want)
	}
}

// successScore gains only filled ([] when nothing is filled); challengeScore
// and a listed overall (targets without scores) are as before.
func TestFilledIsAddedToSuccessScoreOnly(t *testing.T) {
	t.Parallel()
	w := snap.EmptyWindow()
	w.SuccessOverall = fillTestOverall(even(9), 10, 1, 1, nan)
	w.ChallengeOverall = fillTestOverall(even(9), 10, 1, 1, nan)
	keys := func(v any) []string {
		b, err := json.Marshal(v)
		if err != nil {
			t.Fatal(err)
		}
		var m map[string]json.RawMessage
		if err := json.Unmarshal(b, &m); err != nil {
			t.Fatal(err)
		}
		if f, ok := m["filled"]; ok && string(f) != "[]" {
			t.Errorf("filled %s, want []", f)
		}
		return slices.Sorted(maps.Keys(m))
	}
	before := []string{"rank", "rankedOf", "score", "status", "targets", "targetsScored", "weights"}
	if got := keys(successScore(w)); !slices.Equal(got, slices.Sorted(slices.Values(append(slices.Clone(before), "filled")))) {
		t.Errorf("successScore keys %v, want %v and filled", got, before)
	}
	if got := keys(challengeScore(w)); !slices.Equal(got, before) {
		t.Errorf("challengeScore keys %v, want %v", got, before)
	}
	source := fillNetwork("n", map[string]*snap.SuccessOverall{"30d": fillTestOverall(even(4), 5, 1, 1, nan)})
	for _, o := range []*snap.SuccessOverall{{Score: 5, Targets: map[string]Num{"generic_http": nan}}, {Score: 5}} {
		fillOverall(o, fillOwner{&source, "24h"}, map[string]Num{"b1": 1}, 8)
		if len(o.Filled) != 0 || o.Score != 5 {
			t.Errorf("a listed overall or one without targets was filled: %+v", o)
		}
	}
}
