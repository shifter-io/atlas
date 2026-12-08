package build

import (
	"maps"
	"slices"

	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
)

// Filled success scores (PARTIAL-FILL-1). A card target missing from a
// window's success overall had no try in it, and that gap is always ours (a
// network's failures are still tries): a paused browser entry, say. So a
// window overall that the partial rule (rankPartialScores) would leave
// partial takes each missing card target's score from the network's shortest
// longer range that has it scored (24h, then 7d, then 30d; a held range's
// kept value counts), the value the per-target table shows for that range.
// The score is then the weighted mean over all its targets, with the group's
// weights, as the calculation's success_overall() makes it; in the
// calculation's shifted space (one offset per group) that is the stored
// score plus the change of the mean. The filled score is ranked with the
// full ones by its value but never sets its group's best (rankPartialGroup).
// Its previous score moves as far, so successScoreDelta stays the measured
// change. Which targets were filled, and from which range, is served as
// successScore.filled. A target with no score in any longer range leaves
// the score partial (the residual), ranked after the others. Days are
// never filled: a day our tries did not cover stays partial.

// fillOwner is the product and range a window overall is in.
type fillOwner struct {
	p     *snap.Product
	label string
}

// fillPartial fills each overall of window group g (one kind and range)
// with fewer than need targets from its network's longer ranges, on the
// card targets some overall of g has.
func fillPartial(g []*snap.SuccessOverall, owners map[*snap.SuccessOverall]fillOwner, need int) {
	weights := map[string]Num{}
	for _, o := range g {
		for t := range o.Targets {
			weights[t] = weightOf(o, t)
		}
	}
	for _, o := range g {
		if len(o.Targets) < need {
			fillOverall(o, owners[o], weights, need)
		}
	}
}

// fillOverall fills o's missing targets of weights from own's longer
// ranges and moves its score by the change of its weighted mean; with need
// targets it is ranked. An overall without targets, or a listed one
// (targets without scores), has no mean to move and is left as it is.
func fillOverall(o *snap.SuccessOverall, own fillOwner, weights map[string]Num, need int) {
	if len(o.Targets) == 0 {
		return
	}
	for _, v := range o.Targets {
		if !v.OK() {
			return
		}
	}
	before := weightedMean(o)
	for _, t := range slices.Sorted(maps.Keys(weights)) {
		if _, ok := o.Targets[t]; ok {
			continue
		}
		if v, from, ok := longerScore(own, t); ok {
			if o.Weights == nil {
				o.Weights = map[string]Num{}
			}
			o.Targets[t], o.Weights[t] = v, weights[t]
			o.Filled = append(o.Filled, model.FilledTarget{Target: t, Range: from})
		}
	}
	if len(o.Filled) == 0 {
		return
	}
	moveScore(o, o.Score+weightedMean(o)-before)
	if len(o.Targets) >= need {
		o.Status = scoreRanked
	}
}

// longerScore is target t's own score in the shortest range of own's
// product longer than own's that scored it, and that range.
func longerScore(own fillOwner, t string) (Num, string, bool) {
	longer := false
	for _, r := range Ranges {
		if o := own.p.Window(r.ID).SuccessOverall; longer && o != nil && scoredOn(o, t) {
			return o.Targets[t], r.ID, true
		}
		longer = longer || r.ID == own.label
	}
	return nan, "", false
}

// scoredOn is whether o has its own score on target t: not a filled one.
func scoredOn(o *snap.SuccessOverall, t string) bool {
	v, ok := o.Targets[t]
	return ok && v.OK() && !slices.ContainsFunc(o.Filled, func(f model.FilledTarget) bool { return f.Target == t })
}

// weightOf is o's weight of target t: 1 when it has none (every card
// target weighs 1, SUCCESS-ALL-8-1).
func weightOf(o *snap.SuccessOverall, t string) Num {
	if w, ok := o.Weights[t]; ok && w.OK() {
		return w
	}
	return 1
}

// weightedMean is the mean of o's target scores by their weights, summed
// in target order so a build gives the same value every time.
func weightedMean(o *snap.SuccessOverall) Num {
	var sum, total Num
	for _, t := range slices.Sorted(maps.Keys(o.Targets)) {
		w := weightOf(o, t)
		sum, total = sum+o.Targets[t]*w, total+w
	}
	if total == 0 {
		return 0
	}
	return sum / total
}

// filledTargets is o's filled targets as served: [] when none.
func filledTargets(o *snap.SuccessOverall) *[]model.FilledTarget {
	out := slices.Clone(o.Filled)
	if out == nil {
		out = []model.FilledTarget{}
	}
	return &out
}
