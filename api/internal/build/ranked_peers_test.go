package build

import (
	"testing"

	"github.com/shifter-io/atlas/api/internal/snap"
)

// API-PEERS-1: peers is the number a rank is out of, the same on every row.

// setBalancedRank sets a network's balanced rank (nil: unranked, its score
// kept) in every window, every component counting peers networks with a
// score, as the framework's inputs.peers does.
func setBalancedRank(doc map[string]any, provider string, rank any, peers int) {
	for _, p := range doc["products"].([]any) {
		if p := p.(map[string]any); p["provider"] == provider {
			for _, w := range p["windows"].(map[string]any) {
				s := w.(map[string]any)["scores"].(map[string]any)["balanced"].(map[string]any)
				s["score"], s["rank"] = 70.0, rank
				for _, c := range s["components"].(map[string]any) {
					c.(map[string]any)["inputs"] = map[string]any{"peers": peers}
				}
			}
		}
	}
}

// Three networks with a score, one of them unranked (a partial score): the
// framework's peers is 3, but each rank is out of 2, on every row, the
// unranked one's too, in the rankings, the home list and the profile.
func TestPeersCountsTheRankedNetworksOnEveryRow(t *testing.T) {
	t.Parallel()
	pg := rowsPages(t, "residential", func(doc map[string]any) {
		setBalancedRank(doc, "net00", 1, 3)
		setBalancedRank(doc, "net01", 2, 3)
		setBalancedRank(doc, "net02", nil, 3)
	})
	for _, r := range Ranges {
		for _, ans := range []*RankingsAnswer{pg.Rankings[r.ID], pg.RankingsByKind[r.ID+"/residential"]} {
			for _, slug := range []string{"net00", "net01", "net02"} {
				if row := rowOf(t, ans, slug); row.Peers != 2 || row.Standing.Peers != 2 {
					t.Errorf("%s %s peers %v standing %+v", r.ID, slug, row.Peers, row.Standing)
				}
			}
			if row := rowOf(t, ans, "net02"); row.Rank.OK() || row.Standing.Rank.OK() {
				t.Errorf("%s unranked %+v", r.ID, row.Standing)
			}
			if row := rowOf(t, ans, "net03"); row.Peers.OK() || row.Standing.Peers.OK() {
				t.Errorf("%s unmeasured peers %v", r.ID, row.Peers)
			}
		}
		home, _ := pg.Registered["/v1/home/"+r.ID].(*HomeAnswer)
		if home == nil {
			t.Fatalf("no /v1/home/%s", r.ID)
		}
		for _, n := range home.Networks {
			if n.Slug != "net03" && n.Standing.Peers != 2 {
				t.Errorf("%s home %s standing %+v", r.ID, n.Slug, n.Standing)
			}
		}
	}
	for _, slug := range []string{"net00", "net02"} {
		if sc := pg.Network[slug+"/residential"].Profile.Score; sc.Peers != 2 || sc.Standing.Peers != 2 {
			t.Errorf("%s profile score %+v", slug, sc)
		}
	}
}

// A held window has no rank and is not counted, but carries its measured
// peers' count; a network alone in its kind is #1 of 1, held or not; a kind
// and range where no network has a rank has no count.
func TestRankedPeersLeaveOutHeldNetworks(t *testing.T) {
	t.Parallel()
	s := heldTestSnapshot(map[string]snap.Window{
		"a": heldTestWindow(90, "ready", 1, 10, 1, 4, snap.StandingMeasured),
		"b": heldTestWindow(80, "ready", 2, 9.5, 2, 4, snap.StandingFrozen),
		"c": heldTestWindow(70, "ready", 3, 9, 3, 4, snap.StandingMeasured),
		"d": heldTestWindow(60, "partial", nan, 9, 4, 4, snap.StandingMeasured),
	})
	lone := heldTestWindow(50, "ready", nan, 5, 1, 1, snap.StandingMeasured)
	lone.Scores[RankingProfile] = snap.Score{Score: 50, Rank: nan, State: "ready",
		Components: map[string]snap.Component{"speed": {Value: 50, Inputs: []byte(`{"peers":1}`)}}}
	none := heldTestWindow(40, "partial", nan, 4, 1, 1, snap.StandingMeasured)
	loneHeld := heldTestWindow(50, "ready", nan, 5, 1, 1, snap.StandingFrozen)
	loneHeld.Scores[RankingProfile] = lone.Scores[RankingProfile]
	s.Products = append(s.Products,
		snap.Product{Provider: "e", Kind: "datacenter", Cohort: "c", Windows: map[string]snap.Window{"7d": lone}},
		snap.Product{Provider: "f", Kind: "mobile", Cohort: "c", Windows: map[string]snap.Window{"7d": none}},
		snap.Product{Provider: "g", Kind: "isp", Cohort: "c", Windows: map[string]snap.Window{"7d": loneHeld}})
	unmixHeldRanks(s)
	setRankedPeers(s)
	setRankedPeers(nil)
	want := map[string]Num{"a": 2, "b": 2, "c": 2, "d": 2, "e": 1, "g": 1}
	for _, p := range s.Products {
		got := rankedPeers(p.Windows["7d"].Scores[RankingProfile])
		if w, ok := want[p.Provider]; ok && got != w || !ok && got.OK() {
			t.Errorf("%s 7d ranked peers %v, want %v", p.Provider, got, want[p.Provider])
		}
		if day, ok := p.Windows["24h"]; ok && rankedPeers(day.Scores[RankingProfile]) != 4 {
			t.Errorf("%s 24h (every one ranked) %v", p.Provider, day.Scores[RankingProfile].RankedPeers)
		}
	}
	if rankedPeers(snap.Score{}).OK() {
		t.Error("an unset count is served as a number")
	}
}
