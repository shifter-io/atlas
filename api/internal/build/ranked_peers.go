package build

import (
	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
)

// Ranked peers (API-PEERS-1). The served `peers` of an Atlas Score rank (a
// ranking row's `peers` and `standing.peers`, a profile's `score.peers` and
// `score.standing.peers`) is the number the rank is out of: the networks of
// the kind, cohort and range with a standing rank (the balanced rank, or 1
// for a scored network alone in its kind, model.StandingRank). A held
// network beside measured ones has no rank (FREEZE-HELD-2) and is left out;
// one alone in its kind keeps its "#1 of 1". Every network of the group
// carries the same number, ranked or not, as `successScore.rankedOf` does.
// The framework's components' inputs.peers counts every network with a
// score, an unranked one too (a partial or held one), so "#17 of 18" could
// be the last ranked network; it still decides who is alone in its kind.

// setRankedPeers sets, in place, every balanced score's RankedPeers: NaN in
// a group where no network has a standing rank. It runs after the ranks are
// final (unmixHeldRanks).
func setRankedPeers(s *snap.Snapshot) {
	if s == nil {
		return
	}
	counts := map[heldGroup]int{}
	for _, p := range s.Products {
		for label, w := range p.Windows {
			if standingRanked(w) {
				counts[heldGroup{p.Kind, p.Cohort, label}]++
			}
		}
	}
	for _, p := range s.Products {
		for label, w := range p.Windows {
			score, ok := w.Scores[RankingProfile]
			if !ok {
				continue
			}
			score.RankedPeers = nan
			if n := counts[heldGroup{p.Kind, p.Cohort, label}]; n > 0 {
				score.RankedPeers = Num(n)
			}
			w.Scores[RankingProfile] = score
		}
	}
}

// standingRanked is whether window w's balanced score has a standing rank:
// its rank (a held window's is null, unmixHeldRanks), or 1 for a scored one
// alone in its kind, held or not.
func standingRanked(w snap.Window) bool {
	score, ok := w.Scores[RankingProfile]
	return ok && model.StandingRank(score.Rank, score.Score, score.Peers()).OK()
}

// rankedPeers is a score's RankedPeers as served: NaN unless positive.
func rankedPeers(score snap.Score) Num {
	if score.RankedPeers.OK() && score.RankedPeers > 0 {
		return score.RankedPeers
	}
	return nan
}
