package build

import (
	"math"

	"github.com/shifter-io/atlas/api/internal/snap"
)

// Partial success scores (PARTIAL-RANK-1). A success overall (a window's or
// a day's) computed from fewer card targets than ScoreMinTargets is partial:
// status "partial", rank and rankedOf null, and it is in no group's best.
// The calculation ranks it with the full scores and lets it set its group's
// best (calculated/target_scores.py success_overall()), so a day with 2
// targets could read 10, rank 1 of 18. This is a serving-level stand-in for
// the exact fix in the calculation: in each group (a kind's window, or a
// kind's day) holding a partial score, the full scores are shifted again so
// the best full one reads 10, and ranked again among themselves, ties
// averaged as _rank() does. The calculation's shift is one offset per group,
// so this undoes the partial score's part in it exactly; its tries still
// count in each target's best rate, so a full score's target scores can sit
// a little lower than the calculation would make them. A partial score moves
// with its group's offset (never above 10), and a previous score with its
// own. A group without a partial score is left as it is. Held windows, and
// the days of a network whose 30d window is held, keep their stored values
// and are in no group (as in shiftSuccessScores). The series points'
// success_score has no target count and keeps the calculation's values.

// DefaultScoreMinTargets is the card targets a success score needs to be
// ranked by default: all 8.
const DefaultScoreMinTargets = 8

// ScoreMinTargets is the card targets a success score needs to be ranked;
// siteapi's --score-min-targets sets it.
var ScoreMinTargets = DefaultScoreMinTargets

// scorePartial is the status of a score with fewer than ScoreMinTargets card
// targets: shown, not ranked.
const scorePartial = "partial"

// rankPartialScores applies the partial rule to the snapshot's window and day
// success overalls in place, minTargets the targets a ranked score needs.
func rankPartialScores(s *snap.Snapshot, minTargets int) {
	if s == nil {
		return
	}
	groups := map[string][]*snap.SuccessOverall{}
	add := func(key string, o *snap.SuccessOverall) {
		if o != nil && o.Score.OK() {
			groups[key] = append(groups[key], o)
		}
	}
	for i := range s.Products {
		p := &s.Products[i]
		for label, w := range p.Windows {
			if !w.Held() {
				add("window|"+p.Kind+"|"+label, w.SuccessOverall)
			}
		}
		if p.Window("30d").Held() {
			continue
		}
		for _, d := range p.Days { // a kind's same day, as score_days() groups them
			add("day|"+p.Kind+"|"+d.Start, d.SuccessOverall)
		}
	}
	for _, g := range groups {
		rankPartialGroup(g, minTargets)
	}
}

// rankPartialGroup applies the partial rule to one group's scored overalls.
func rankPartialGroup(g []*snap.SuccessOverall, minTargets int) {
	var full, partial []*snap.SuccessOverall
	for _, o := range g {
		if len(o.Targets) < minTargets {
			partial = append(partial, o)
		} else {
			full = append(full, o)
		}
	}
	if len(partial) == 0 {
		return
	}
	top := Num(bestShownScore) // the best full score; 10 (no offset) without one
	for i, o := range full {
		if i == 0 || o.Score > top {
			top = o.Score
		}
	}
	offset := bestShownScore - top.F()
	values := make([]float64, len(full))
	for i, o := range full {
		if o.Score == top {
			o.Score = bestShownScore // exactly 10, never 9.999… from the addition
		} else {
			o.Score += Num(offset)
		}
		values[i] = o.Score.F()
	}
	for i, rank := range averageRanks(values) {
		full[i].Rank, full[i].RankedOf = Num(rank), Num(len(full))
	}
	for _, o := range partial {
		o.Score = Num(math.Min(bestShownScore, o.Score.F()+offset))
		o.Rank, o.RankedOf, o.Status = nan, nan, scorePartial
	}
	for _, o := range g {
		if o.PreviousScore.OK() {
			o.PreviousScore += Num(offset)
		}
	}
}
