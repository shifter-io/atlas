package build

import (
	"slices"
	"sort"

	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
	"github.com/shifter-io/atlas/api/internal/store"
)

// Held ranks (HELD-RANK-1). A held window (snap.Window.Held: a network not
// measured, STANDING-FREEZE-1) is ranked with the measured ones, never left
// without a rank. A frozen window ranks by its kept score, the held copy's,
// by the calculation's rule (calculated/standing.py rerank() and place()):
// the measured networks in score order, each frozen one after every better
// score and never above its stored rank. That rank is the build's own, which
// starts at the rank of the build its values are from and only falls when a
// measured network passes it, so a frozen network never moves up while held.
// The calculation then lifts a frozen rank back to that floor, which can put
// two networks on one number; here the order is numbered again by place,
// 1..N, only adjacent equal scores sharing, by each ranking's tie rule: the
// balanced Atlas Score (window_scoring.py rank(): ready or retained scores,
// ties share the better rank, none with fewer than two), and the Success
// x/10, challenge and browser overalls and each target's scores
// (target_scores.py _rank(): ties share the average place, rankedOf how
// many). A stopped window (no kept values) ranks last, every stopped one on
// the place after the ranked ones, counted in rankedOf. A held window's
// statuses are its kept ones. Re-ranked here, in the snapshot, before any
// answer reads it and after the partial rule (rankPartialScores: a filled
// score ranks by its value, a partial one last with the stopped ones). The published value rank is placed by the same
// rule (placeHeldValueRanks); the answers' own ranks (uptime, the targets'
// cells, latency) rank a held value among the current ones, with no floor.
// Each network keeps its stored previous rank: the calculation's ranks are
// this order, so a network that kept its place is not shown moving. A kind,
// cohort and range with no held window is left as published, unless its
// balanced ranking holds a measured network's expired last good score
// (expired_ranks.go, EXPIRED-LASTGOOD-1). A frozen window whose balanced
// score was already expired when it froze has no stored rank: it is ranked
// by its value with no floor, by the same rule (HELD-EXPIRED-RANK-1).

// NAHeld was the reason of a held range's null rank (FREEZE-HELD-2). Since
// HELD-RANK-1 no rank is null for being held; the code stays in /v1/codes.
const NAHeld = "held"

// scoreHeld was the status of a held range's ranked score
// (API-HELD-STATUS-1). Since HELD-RANK-1 a held score keeps its own status;
// the code stays in /v1/codes.
const scoreHeld = "held"

// heldGroup is the windows ranked together: one kind, cohort and range.
type heldGroup struct{ kind, cohort, label string }

// rankHeld ranks, in place, every kind, cohort and range of s that holds a
// held window or a last good one (lastGoodRule).
func rankHeld(s *snap.Snapshot) {
	if s == nil {
		return
	}
	groups := map[heldGroup][]snap.Window{}
	for _, p := range s.Products {
		for label, w := range p.Windows {
			g := heldGroup{p.Kind, p.Cohort, label}
			groups[g] = append(groups[g], w)
		}
	}
	lastGood := lastGoodRule(s.Methodology.ID)
	for _, ws := range groups {
		if slices.ContainsFunc(ws, snap.Window.Held) || slices.ContainsFunc(ws, lastGood) {
			rankHeldGroup(ws, lastGood)
		}
	}
}

// rankHeldGroup ranks one group's balanced scores, overalls and target
// scores; a ranking without a held member (the balanced one: nor a last good
// one) keeps the calculation's ranks.
func rankHeldGroup(ws []snap.Window, lastGood func(snap.Window) bool) {
	balanced, others, above := &heldRanking{}, map[string]*heldRanking{}, expiredAbove(ws, lastGood)
	for _, w := range ws {
		if s, ok := w.Scores[RankingProfile]; ok {
			balanced.add(w, scoreRef{s.Score, s.Rank, balancedRanked(w, s, lastGood), true, false, lastGood(w), balancedSetter(w, above(s.Score))})
			balanced.held = balanced.held || lastGood(w)
		}
		for key, ref := range scoreRefs(w) {
			if others[key] == nil {
				others[key] = &heldRanking{}
			}
			others[key].add(w, ref)
		}
	}
	balanced.rank(false, 2)
	for _, r := range others {
		r.rank(true, 1)
	}
}

// balancedSetter sets window w's balanced rank, and moves its stored
// previous rank by shift (expiredAbove). A frozen window's previous
// rank is at most its rank: a frozen network never moves up, and its stored
// previous rank is the calculation's, which a tie or a floor past the last
// place can leave one worse than this numbering.
func balancedSetter(w snap.Window, shift Num) func(rank, of Num) {
	return func(rank, _ Num) {
		s := w.Scores[RankingProfile]
		s.Rank = rank
		if s.PreviousRank.OK() {
			s.PreviousRank += shift
		}
		if w.Held() && s.PreviousRank > rank {
			s.PreviousRank = rank
		}
		w.Scores[RankingProfile] = s
	}
}

// scoreRef is one ranked score of a window: its score and stored rank,
// whether a measured one is ranked (a frozen one is when it has a stored
// rank), whether a stopped window ranks last on it (the Atlas Score and the
// overalls; a target score of a stopped window has no value to rank),
// whether it is a partial overall (ranked last, PARTIAL-FILL-1), whether a
// frozen one without a stored rank is ranked by its value (an expired
// balanced score, HELD-EXPIRED-RANK-1), and how to set its rank and
// rankedOf.
type scoreRef struct {
	score, rank                      Num
	eligible, last, partial, byValue bool
	set                              func(rank, of Num)
}

// scoreRefs is window w's overall and target scores by ranking: an overall
// is ranked by its score unless partial (PARTIAL-RANK-1; then last,
// PARTIAL-FILL-1), a target score when the calculation ranked it.
func scoreRefs(w snap.Window) map[string]scoreRef {
	out := map[string]scoreRef{}
	for key, o := range map[string]*snap.SuccessOverall{"success": w.SuccessOverall, "challenge": w.ChallengeOverall} {
		if o != nil {
			out[key] = scoreRef{o.Score, o.Rank, o.Status != scorePartial, true, o.Status == scorePartial, false, func(rank, of Num) { o.Rank, o.RankedOf = rank, of }}
		}
	}
	for engine, b := range w.BrowserOverall {
		out["browser|"+engine] = scoreRef{b.Success.Score, b.Success.Rank, b.Success.Status != scorePartial, true, b.Success.Status == scorePartial, false, func(rank, of Num) {
			b := w.BrowserOverall[engine]
			b.Success.Rank, b.Success.RankedOf = rank, of
			w.BrowserOverall[engine] = b
		}}
	}
	for id, t := range w.Targets { // the scores are pointers: set in place
		targetRefs(out, "target|"+id, t.Scores)
		if br := t.Browser; br != nil {
			targetRefs(out, "browser-target|"+id, br.Scores)
			for engine, e := range br.Engines {
				targetRefs(out, "engine-target|"+id+"|"+engine, e.Scores)
			}
		}
	}
	return out
}

// targetRefs adds a target's success, challenge and block scores under key.
func targetRefs(out map[string]scoreRef, key string, s *snap.TargetScores) {
	if s == nil {
		return
	}
	for metric, m := range map[string]*snap.MetricScore{"success": &s.Success, "challenge": &s.Challenge, "block": &s.Block} {
		out[key+"|"+metric] = scoreRef{m.Score, m.Rank, m.Rank.OK(), false, false, false, func(rank, of Num) { m.Rank, m.RankedOf = rank, of }}
	}
}

// heldRanking is one ranking of a held group: its ranked members and the
// rank setters of its stopped windows; held is whether it is ranked again
// (it holds a held window, or a last good one).
type heldRanking struct {
	members []member
	stopped []func(rank, of Num)
	held    bool
}

// add adds window w's score ref to r: a stopped window last, a frozen one
// with a stored rank at its floor, a measured eligible one by its score (a
// frozen one ranked by its value too), a measured partial overall last with
// the stopped ones.
func (r *heldRanking) add(w snap.Window, ref scoreRef) {
	switch {
	case w.Standing != nil && w.Standing.Status == snap.StandingStopped:
		if ref.last {
			r.stopped, r.held = append(r.stopped, ref.set), true
		}
	case !ref.score.OK():
	case w.Held() && storedRank(ref.rank):
		r.members, r.held = append(r.members, member{ref.score.F(), ref.rank.F(), ref.set}), true
	case w.Held() && !ref.byValue:
	case ref.eligible:
		r.members = append(r.members, member{ref.score.F(), 0, ref.set})
	case ref.partial: // a partial overall left after the fill (PARTIAL-FILL-1): last
		r.stopped = append(r.stopped, ref.set)
	}
}

// rank ranks r when it holds a held window (placeHeld; average: ties share
// the mean place), its stopped windows after the ranked ones; with fewer
// than least ranked members every rank stays as stored, as place() leaves
// them.
func (r *heldRanking) rank(average bool, least int) {
	n, of := len(r.members), len(r.members)+len(r.stopped)
	if !r.held || n < least {
		return
	}
	placeHeld(r.members, average, of)
	for _, set := range r.stopped {
		set(Num(n+1), Num(of))
	}
}

// member is one score of a held ranking: its value (higher is better), the
// stored rank of a frozen one (floor; 0 for a measured one), and how to set
// its rank and rankedOf.
type member struct {
	value, floor float64
	set          func(rank, of Num)
}

// placeHeld ranks members by place() of the calculation: the measured ones
// by value, then each frozen one, lowest floor first, after every better
// value and never above its floor (at most last). Then each is numbered by
// its place, adjacent equal values sharing the best place (average: their
// mean place), and of is its rankedOf.
func placeHeld(members []member, average bool, of int) {
	var order, kept []member
	for _, m := range members {
		if m.floor > 0 {
			kept = append(kept, m)
		} else {
			order = append(order, m)
		}
	}
	sort.SliceStable(order, func(i, j int) bool { return order[i].value > order[j].value })
	sort.SliceStable(kept, func(i, j int) bool { return kept[i].floor < kept[j].floor })
	for _, k := range kept {
		above := 0
		for _, o := range order {
			if o.value > k.value {
				above++
			}
		}
		order = slices.Insert(order, min(max(int(k.floor)-1, above), len(order)), k)
	}
	for start := 0; start < len(order); {
		end := start
		for end+1 < len(order) && order[end+1].value == order[start].value {
			end++
		}
		rank := float64(start + 1)
		if average {
			rank = float64(start+end)/2 + 1
		}
		for _, m := range order[start : end+1] {
			m.set(Num(rank), Num(of))
		}
		start = end + 1
	}
}

// placeHeldValueRanks places, in each kind of rows holding a frozen network
// with a published valueRankAllTargets (the value component's: the measured
// networks ranked among themselves, a frozen one at its rank of the build
// its values are from), the frozen ones by placeHeld: cheapest first, ties
// sharing the better rank, valueRanked how many.
func placeHeldValueRanks(rows []RankingRow) {
	byKind := map[string]*heldRanking{}
	for i := range rows {
		r := &rows[i]
		if r.ValueRankAllTargets == nil || r.valueRanked == 0 || !r.CostPer1kAllTargets.OK() {
			continue
		}
		if byKind[r.Kind] == nil {
			byKind[r.Kind] = &heldRanking{}
		}
		k, floor := byKind[r.Kind], 0.0
		if r.MeasurementState.held() {
			k.held, floor = true, float64(*r.ValueRankAllTargets)
		}
		k.members = append(k.members, member{-r.CostPer1kAllTargets.F(), floor, func(rank, of Num) {
			v := int(rank)
			r.ValueRankAllTargets, r.valueRanked = &v, int(of)
		}})
	}
	for _, k := range byKind {
		if k.held {
			placeHeld(k.members, false, len(k.members))
		}
	}
}

// The groups of fields a held range serves from the current window, not
// from its held copy (measurementState.currentFields; api/FIELDS.md lists
// each group's fields): the outages (the current incidents), and, when the
// window has no kept pool (calculated/standing.py COUNTED: a stopped
// window, or one frozen with standing pool_from null), the IP pool with its
// hourly estimates, the place counts and lists and the overlap. A frozen
// window keeps them since HELD-POOL-1. Everything else is the held copy's.
const (
	CurrentPool    = "pool"
	CurrentPlaces  = "places"
	CurrentOverlap = "overlap"
	CurrentOutages = "outages"
)

// heldCurrentFields is the currentFields of a held range without a kept
// pool, keptPoolFields of a frozen one with it.
var (
	heldCurrentFields = []string{CurrentPool, CurrentPlaces, CurrentOverlap, CurrentOutages}
	keptPoolFields    = []string{CurrentOutages}
)

// currentFields is the currentFields of a held window's standing s.
func currentFields(s *snap.WindowStanding) []string {
	if s.Status == snap.StandingFrozen && s.PoolFrom != nil {
		return keptPoolFields
	}
	return heldCurrentFields
}

func init() {
	RegisterCodeSet(CodeSet{Name: "current_fields", Source: CodesFromAPI, UsedIn: []string{"* **.measurementState.currentFields[]"},
		Values: codes(CurrentPool, "The IP pool: uniqueIps, churnRate, recurringShare, claimShare, the pool chart.",
			CurrentPlaces, "The place counts and lists: countries, regions, cities, asns, the datacenter share and IPs, the place rows.",
			CurrentOverlap, "The overlap: the exclusive and shared shares and IPs, the pool basis, label, upstream and peers.",
			CurrentOutages, "The outages: incidentCount, incidentsTruncated, incidentsTotal, incidents and the chart bands.")})
}

// held is whether m is a held range's (frozen or stopped).
func (m Measurement) held() bool {
	return model.SV(m.Status) != "" && model.SV(m.Status) != snap.StandingMeasured
}

// periodKey is a measured window's kind, cohort and range.
type periodKey struct{ kind, cohort, rangeID string }

// currentPeriods is the period of the measured windows of each kind, cohort
// and range (the build's: they share it).
func currentPeriods(entries []*entry) map[periodKey]snap.Period {
	out := map[periodKey]snap.Period{}
	for _, e := range entries {
		for kind, p := range e.Snap {
			for _, r := range Ranges {
				if w := p.Window(r.ID); !w.Held() {
					out[periodKey{kind, p.Cohort, r.ID}] = w.Period
				}
			}
		}
	}
	return out
}

// rankPeriod is the period window rangeID of p ranks in: its own, but a held
// window's (the period of its held build) the current windows' of its kind
// and cohort, whose pool, place counts and lists it serves (CURRENT); its
// own without one.
func rankPeriod(periods map[periodKey]snap.Period, kind string, p *snap.Product, rangeID string) snap.Period {
	w := p.Window(rangeID)
	if current, ok := periods[periodKey{kind, p.Cohort, rangeID}]; ok && w.Held() {
		return current
	}
	return w.Period
}

// placedRank is row's rank in its build (rows: that build's and the
// others') as the API ranks it: in a build with a held network or a last
// good one (store.RankRow.Expired) of its kind, that kind's ranks placed
// again by placeHeld from their scores, a held one at its stored rank, a
// last good one by its score (a frozen one too: its Rank is 0, so no floor;
// ties share the better rank); else its stored rank.
func placedRank(row store.RankRow, rows []store.RankRow) Num {
	r, mine := &heldRanking{}, Num(row.Rank)
	for _, o := range rows {
		if o.Kind != row.Kind || !o.AsOf.Equal(row.AsOf) || !(o.Held || Num(o.Score).OK()) {
			continue
		}
		floor, self := 0.0, o.Network == row.Network
		r.held = r.held || o.Expired
		if o.Held {
			r.held, floor = true, float64(o.Rank)
		}
		r.members = append(r.members, member{o.Score, floor, func(rank, _ Num) {
			if self {
				mine = rank
			}
		}})
	}
	if r.held {
		placeHeld(r.members, false, len(r.members))
	}
	return mine
}
