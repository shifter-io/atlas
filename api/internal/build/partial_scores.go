package build

import (
	"math"
	"slices"
	"strings"

	"github.com/shifter-io/atlas/api/internal/snap"
)

// Partial success scores (PARTIAL-RANK-1). A success overall (a window's or
// a day's) computed from fewer card targets than ScoreMinTargets, and than
// the most any score of its group has, is partial: status "partial", and it
// is in no group's best. A window's is filled from its longer ranges first
// (partial_fill.go, PARTIAL-FILL-1): filled, it ranks with the full scores
// by its value; still partial (a target in no range), it ranks last, every
// partial one of the group on the same place, counted in rankedOf. A day's
// partial score is not filled and has no rank: the daily chart shows only
// what that day's tries measured.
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
// own; so does a filled one. A group without a partial or filled score is
// left as it is. Held windows, and
// the days of a network whose 30d window is held, are in no group (as in
// shiftSuccessScores): their scores stay as stored, and rankHeld, which
// runs next, ranks a frozen one among the full scores. The series points'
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
// success overalls in place, minTargets the targets a ranked score needs; a
// window's partial overall is filled from its longer ranges first
// (fillPartial, PARTIAL-FILL-1).
func rankPartialScores(s *snap.Snapshot, minTargets int) {
	if s == nil {
		return
	}
	groups := map[string][]*snap.SuccessOverall{}
	owners := map[*snap.SuccessOverall]fillOwner{}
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
				owners[w.SuccessOverall] = fillOwner{p, label}
			}
		}
		if p.Window("30d").Held() {
			continue
		}
		for _, d := range p.Days { // a kind's same day, as score_days() groups them
			add("day|"+p.Kind+"|"+d.Start, d.SuccessOverall)
		}
	}
	for key, g := range groups {
		need, window := partialNeed(g, minTargets), strings.HasPrefix(key, "window|")
		if window {
			fillPartial(g, owners, need)
		}
		rankPartialGroup(g, need, window)
	}
}

// partialNeed is the targets a full score of group g needs: minTargets, or
// the most any of the group has when fewer (a target no network was tried
// on, a kind without it or a day it was left out for all, makes no score
// partial).
func partialNeed(g []*snap.SuccessOverall, minTargets int) int {
	need := 0
	for _, o := range g {
		need = max(need, len(o.Targets))
	}
	return min(need, minTargets)
}

// rankPartialGroup applies the partial rule to one group's scored overalls,
// need the targets a full one has. A filled overall (PARTIAL-FILL-1) is
// ranked with the full ones by its score but never sets the best; with
// residualLast (a window group) a partial one ranks last, every partial one
// on the place after the ranked ones and counted in rankedOf, else it has no
// rank. A group without a partial or filled overall is left as it is.
func rankPartialGroup(g []*snap.SuccessOverall, need int, residualLast bool) {
	var full, filled, partial []*snap.SuccessOverall
	for _, o := range g {
		switch {
		case len(o.Targets) < need:
			partial = append(partial, o)
		case len(o.Filled) > 0:
			filled = append(filled, o)
		default:
			full = append(full, o)
		}
	}
	if len(partial)+len(filled) == 0 {
		return
	}
	offset := shiftFull(full)
	for _, o := range slices.Concat(filled, partial) {
		moveScore(o, Num(math.Min(bestShownScore, o.Score.F()+offset)))
	}
	ranked := slices.Concat(full, filled)
	values := make([]float64, len(ranked))
	for i, o := range ranked {
		values[i] = o.Score.F()
	}
	of := Num(len(ranked))
	if residualLast {
		of = Num(len(g))
	}
	for i, rank := range averageRanks(values) {
		ranked[i].Rank, ranked[i].RankedOf = Num(rank), of
	}
	for _, o := range partial {
		o.Rank, o.RankedOf, o.Status = nan, nan, scorePartial
		if residualLast {
			o.Rank, o.RankedOf = Num(len(ranked)+1), of
		}
	}
}

// shiftFull shifts the full scores so the best of them reads exactly 10
// (10 and no offset without one), and returns that offset.
func shiftFull(full []*snap.SuccessOverall) float64 {
	top := Num(bestShownScore)
	for i, o := range full {
		if i == 0 || o.Score > top {
			top = o.Score
		}
	}
	offset := bestShownScore - top.F()
	for _, o := range full {
		if o.Score == top {
			moveScore(o, bestShownScore) // exactly 10, never 9.999… from the addition
		} else {
			moveScore(o, o.Score+Num(offset))
		}
	}
	return offset
}

// moveScore sets o's score to v and moves its previous score as far, so its
// delta stays the measured change (a partial score held at 10 moves less
// than its group's offset).
func moveScore(o *snap.SuccessOverall, v Num) {
	if o.PreviousScore.OK() {
		o.PreviousScore += v - o.Score
	}
	o.Score = v
}
