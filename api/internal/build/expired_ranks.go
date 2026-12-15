package build

import (
	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
)

// Expired last good scores (EXPIRED-LASTGOOD-1). The calculation keeps a
// score that is not ready as its last good value (calculated/window_scoring.py
// retain(): state retained) until its valid_until, then marks it expired: the
// value stays in the snapshot, but its rank() ranks only ready and retained
// scores, so the Atlas Score rank would read N/A. For a measured network an
// unready window is a gap on our side, so the API ranks a measured window's
// expired balanced score that has a value with the ready and retained ones,
// by its value (no floor), in rankHeld's balanced ranking; the overalls and
// the target scores keep HELD-RANK-1's "held only" rule. A frozen window
// whose held score was already expired when it froze has no stored rank for
// HELD-RANK-1's floor, and an unmeasured network is a gap on our side too,
// so it is ranked the same way, by its value with no floor
// (HELD-EXPIRED-RANK-1); one with a stored rank keeps HELD-RANK-1's floor,
// a stopped one ranks last. An expired score without a value (never ready)
// stays unranked. Every Atlas Score served carries its stored state
// (scoreState: ready, retained, expired, historical, ...) and scoredAt, so a
// client sees an old value. Serving level only: no calculator file, ids
// unchanged.

// scoreExpired is the state of a score past its valid_until.
const scoreExpired = "expired"

// lastGoodRule is, for the snapshot's methodology id, whether window w's
// balanced score is expired with a value by that methodology, and w is
// measured or frozen without a stored rank: ranked by that value. An expired
// value of an earlier methodology is not (retain() keeps a retained one of
// an earlier methodology as historical, unranked, but an expired one stays
// expired).
func lastGoodRule(methodology string) func(w snap.Window) bool {
	return func(w snap.Window) bool {
		s, ok := w.Scores[RankingProfile]
		if !ok || s.State != scoreExpired || !s.Score.OK() || s.MethodologyID != methodology {
			return false
		}
		return !w.Held() || w.Standing.Status == snap.StandingFrozen && !storedRank(s.Rank)
	}
}

// storedRank is whether rank is a stored rank, a frozen score's floor
// (HELD-RANK-1).
func storedRank(rank Num) bool { return rank.OK() && rank >= 1 }

// balancedRanked is whether window w's balanced score s is ranked by its
// value: ready or retained (window_scoring.py rank()), or a last good one.
func balancedRanked(w snap.Window, s snap.Score, lastGood func(snap.Window) bool) bool {
	return s.State == "ready" || s.State == "retained" || lastGood(w)
}

// expiredAbove is, for a score value, how many windows of ws the API ranked
// in the build before while the calculation did not, above it now: the last
// good ones already expired then (no stored previous rank; one that expired
// in this build was retained, and so ranked, before). The calculation's
// previous rank of a window below one lacks it, so that rank moves by this
// count and a network that kept its place is not shown moving. When such a
// network turns ready again, the stored previous ranks of the build before
// lack it the same way for that one build: the snapshot cannot tell a
// returning network from a new one.
func expiredAbove(ws []snap.Window, lastGood func(snap.Window) bool) func(Num) Num {
	var values []Num
	for _, w := range ws {
		if s := w.Scores[RankingProfile]; lastGood(w) && !s.PreviousRank.OK() {
			values = append(values, s.Score)
		}
	}
	return func(v Num) Num {
		n := 0
		for _, e := range values {
			if v.OK() && e > v {
				n++
			}
		}
		return Num(n)
	}
}

func init() {
	RegisterCodeSet(CodeSet{Name: "score_state", Source: CodesFromAPI, UsedIn: []string{"* **.scoreState"},
		Values: codes("ready", "Calculated from this range's measurements.",
			"retained", "This range is not ready: the last good value, as of scoredAt, until it expires.",
			scoreExpired, "The last good value, as of scoredAt, past its validity; still served and ranked for a measured or frozen network.",
			"historical", "The last good value, as of scoredAt, by an earlier methodology.",
			"incomplete", "No value: a required part is missing.")})
}

// scoreMark is a served Atlas Score's stored state and the ISO time of its
// value (null without one).
func scoreMark(s snap.Score) (state, scoredAt model.Str) {
	if s.State != "" {
		state = model.S(s.State)
	}
	if s.Score.OK() {
		scoredAt = isoTime(s.ScoredAt)
	}
	return state, scoredAt
}
