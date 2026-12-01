package build

import (
	"slices"
	"strings"

	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
	"github.com/shifter-io/atlas/api/internal/store"
)

// Held ranks (FREEZE-HELD-2). A held window (snap.Window.Held: a network not
// measured, STANDING-FREEZE-1) keeps the ranks of the build its values are
// from, and the calculation ranks each frozen score among the measured ones
// (calculated/standing.py rerank()): a measured network below it moves one
// place down, and a frozen one kept at its rank at the stop can share a
// number with a measured one. The API never ranks a held value among current
// ones: it ranks the measured networks among themselves, as if no network
// were held, and serves a held window's ranks of held values as null (na
// reason held), the network listed after the ranked ones (rankingLess,
// rankLess). Re-ranked here, in the snapshot, before any answer reads it:
// the balanced Atlas Score by its rule (calculated/window_scoring.py rank():
// ready or retained scores, ties share the better rank, none with fewer than
// two) and the Success x/10, challenge and browser overalls by theirs
// (target_scores.py _rank(): every score, ties share the average place,
// rankedOf how many); a held window's target scores lose their ranks too.
// The answers' own ranks of held values (uptime, value, the targets' cells,
// latency) leave it out where they rank. Its current values (currentFields)
// rank with the current windows like any other network's (rankPeriod). A
// kind and range with no held window is left as published.

// NAHeld is the reason of a held network's null rank (answer_na.go).
const NAHeld = "held"

// heldGroup is the windows ranked together: one kind, cohort and range.
type heldGroup struct{ kind, cohort, label string }

// unmixHeldRanks re-ranks, in place, every kind, cohort and range of s that
// holds a held window.
func unmixHeldRanks(s *snap.Snapshot) {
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
	for _, ws := range groups {
		if !slices.ContainsFunc(ws, snap.Window.Held) {
			continue
		}
		measured, before := []snap.Window{}, []Num{}
		for _, w := range ws {
			if w.Held() {
				before = append(before, w.Scores[RankingProfile].PreviousRank)
				unrankHeld(w)
			} else {
				measured = append(measured, w)
			}
		}
		rankBalanced(measured, before)
		for _, found := range overallsByKey(measured) {
			rankOveralls(found)
		}
	}
}

// rankBalanced ranks the measured windows' balanced scores, and gives each
// its previous rank as if no network had been held in the previous build
// either: minus the held windows' previous ranks above it (heldBefore), so a
// network that kept its place is not shown moving.
func rankBalanced(measured []snap.Window, heldBefore []Num) {
	eligible := []snap.Window{}
	for _, w := range measured {
		if s, ok := w.Scores[RankingProfile]; ok {
			s.Rank, s.PreviousRank = nan, unmixedPrevious(s.PreviousRank, heldBefore)
			w.Scores[RankingProfile] = s
			if s.Score.OK() && (s.State == "ready" || s.State == "retained") {
				eligible = append(eligible, w)
			}
		}
	}
	if len(eligible) < 2 {
		return
	}
	for _, w := range eligible {
		s := w.Scores[RankingProfile]
		rank := 1
		for _, o := range eligible {
			if o.Scores[RankingProfile].Score > s.Score {
				rank++
			}
		}
		s.Rank = Num(rank)
		w.Scores[RankingProfile] = s
	}
}

// unmixedPrevious is previous minus the held previous ranks better than it;
// NaN stays NaN.
func unmixedPrevious(previous Num, heldBefore []Num) Num {
	if !previous.OK() {
		return previous
	}
	out := previous
	for _, h := range heldBefore {
		if h.OK() && h < previous {
			out--
		}
	}
	return out
}

// overallRef is one ranked overall score of a window and how to set its rank
// and rankedOf.
type overallRef struct {
	score Num
	set   func(rank, of Num)
}

// overallsByKey is the measured windows' overall scores with a score, by
// overall (success, challenge, each browser engine's).
func overallsByKey(measured []snap.Window) map[string][]overallRef {
	out := map[string][]overallRef{}
	for _, w := range measured {
		for key, ref := range overallRefs(w) {
			if ref.score.OK() {
				out[key] = append(out[key], ref)
			}
		}
	}
	return out
}

// overallRefs is window w's overall scores by key.
func overallRefs(w snap.Window) map[string]overallRef {
	out := map[string]overallRef{}
	for key, o := range map[string]*snap.SuccessOverall{"success": w.SuccessOverall, "challenge": w.ChallengeOverall} {
		if o != nil {
			out[key] = overallRef{o.Score, func(rank, of Num) { o.Rank, o.RankedOf = rank, of }}
		}
	}
	for engine, b := range w.BrowserOverall {
		out["browser|"+engine] = overallRef{b.Success.Score, func(rank, of Num) {
			b.Success.Rank, b.Success.RankedOf = rank, of
			w.BrowserOverall[engine] = b
		}}
	}
	return out
}

// rankOveralls ranks found by score, ties sharing the average place.
func rankOveralls(found []overallRef) {
	values := make([]float64, len(found))
	for i, ref := range found {
		values[i] = ref.score.F()
	}
	for i, rank := range averageRanks(values) {
		found[i].set(Num(rank), Num(len(found)))
	}
}

// scoreHeld is the status of a held window's score that was ranked
// (API-HELD-STATUS-1): shown, the held copy's, and not ranked among the
// measured networks, so its status no longer says ranked.
const scoreHeld = "held"

// heldStatus is a held window's score status: held for one that claims a
// rank (ranked, partial_targets), any other kept (it says why no rank).
func heldStatus(status string) string {
	if status == scoreRanked || status == scorePartialTargets {
		return scoreHeld
	}
	return status
}

// unrankHeld nulls a held window's ranks: its balanced rank and previous
// rank, its overalls' and its target scores', and marks their statuses held.
func unrankHeld(w snap.Window) {
	if s, ok := w.Scores[RankingProfile]; ok {
		s.Rank, s.PreviousRank = nan, nan
		w.Scores[RankingProfile] = s
	}
	for _, ref := range overallRefs(w) {
		ref.set(nan, nan)
	}
	for _, o := range []*snap.SuccessOverall{w.SuccessOverall, w.ChallengeOverall} {
		if o != nil {
			o.Status = heldStatus(o.Status)
		}
	}
	for engine, b := range w.BrowserOverall {
		b.Success.Status = heldStatus(b.Success.Status)
		w.BrowserOverall[engine] = b
	}
	for _, t := range w.Targets { // the scores are pointers: set in place
		unrankScores(t.Scores)
		if br := t.Browser; br != nil {
			unrankScores(br.Scores)
			for _, e := range br.Engines {
				unrankScores(e.Scores)
			}
		}
	}
}

func unrankScores(s *snap.TargetScores) {
	if s == nil {
		return
	}
	for _, m := range []*snap.MetricScore{&s.Success, &s.Challenge, &s.Block} {
		m.Rank, m.RankedOf, m.Status = nan, nan, heldStatus(m.Status)
	}
}

// heldCode is the reason of an N/A path under f: NAHeld for a held range's
// null rank of a held value, "" for any other path (a current value's rank
// keeps its own reason).
func (f naFacts) heldCode(p string) string {
	if !f.held || currentRank(p) {
		return ""
	}
	switch p[strings.LastIndexByte(p, '.')+1:] {
	case "rank", "rankedOf", "previousRank", "valueRankAllTargets":
		return NAHeld
	}
	return ""
}

// currentRank is whether path p is a rank of a current value, which a held
// range ranks with the current windows: a coverage tile's, the datacenter
// share's, the price's, the exclusive score's.
func currentRank(p string) bool {
	for _, part := range []string{".uniqueIps.", ".countries.", ".regions.", ".cities.", ".asns.", "datacenterAsnShare.",
		"listRate.", "exclusiveScore."} {
		if strings.Contains("."+p, part) {
			return true
		}
	}
	return false
}

// The groups of fields a held range serves from the current window, not
// from its held copy (measurementState.currentFields; api/FIELDS.md lists
// each group's fields): the IP pool with its hourly estimates, the place
// counts and lists, the overlap (calculated/standing.py CURRENT), and the
// outages (the current incidents). Everything else is the held copy's.
const (
	CurrentPool    = "pool"
	CurrentPlaces  = "places"
	CurrentOverlap = "overlap"
	CurrentOutages = "outages"
)

// heldCurrentFields is a held range's currentFields.
var heldCurrentFields = []string{CurrentPool, CurrentPlaces, CurrentOverlap, CurrentOutages}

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

// unmixedRank is row's rank as if no network had been held in its build:
// minus the held networks of its kind ranked above it there (rows: that
// build's and the others'); NaN when it was held itself (FREEZE-HELD-2).
func unmixedRank(row store.RankRow, rows []store.RankRow) Num {
	if row.Held {
		return nan
	}
	rank := row.Rank
	for _, o := range rows {
		if o.Held && o.Kind == row.Kind && o.AsOf.Equal(row.AsOf) && o.Rank < row.Rank {
			rank--
		}
	}
	return Num(rank)
}
