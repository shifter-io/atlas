package build

import (
	"encoding/json"
	"maps"
	"slices"
	"testing"
	"time"

	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
	"github.com/shifter-io/atlas/api/internal/store"
	"github.com/shifter-io/atlas/api/internal/testscale"
)

// FREEZE-HELD-2: a held window's ranks are not mixed with the measured ones.

// heldTestWindow is a 7d window with a balanced score, its three overalls
// and one target score at the given values and ranks among ranked of them.
func heldTestWindow(score Num, state string, rank, overall, overallRank, ranked Num, status string) snap.Window {
	over := func() *snap.SuccessOverall {
		return &snap.SuccessOverall{Score: overall, Rank: overallRank, RankedOf: ranked, Status: scoreRanked}
	}
	return snap.Window{
		Scores:           map[string]snap.Score{RankingProfile: {Score: score, Rank: rank, PreviousRank: 7, State: state}},
		SuccessOverall:   over(),
		ChallengeOverall: over(),
		BrowserOverall: map[string]snap.BrowserOverall{"chrome": {Success: snap.OverallScore{Score: overall, Rank: overallRank, RankedOf: ranked,
			Status: scoreRanked}}},
		Targets: map[string]snap.TargetResult{"generic_http": {Scores: &snap.TargetScores{Success: snap.MetricScore{Score: 5, Rank: 2, RankedOf: 3,
			Status: scoreRanked}, Challenge: snap.MetricScore{Status: notEnoughData}},
			Browser: &snap.BrowserResult{Scores: &snap.TargetScores{}, Engines: map[string]snap.EngineResult{"chrome": {Scores: &snap.TargetScores{}}}}}},
		Standing: &snap.WindowStanding{Status: status},
	}
}

// withPrevious is w with its balanced previous rank set to previous.
func withPrevious(w snap.Window, previous Num) snap.Window {
	s := w.Scores[RankingProfile]
	s.PreviousRank = previous
	w.Scores[RankingProfile] = s
	return w
}

func heldTestSnapshot(windows map[string]snap.Window) *snap.Snapshot {
	s := &snap.Snapshot{}
	for _, id := range slices.Sorted(maps.Keys(windows)) {
		// A 24h window, measured everywhere, with ranks no rule would give:
		// a range without a held window is left as published.
		day := heldTestWindow(50, "ready", 9, 5, 9, 9, snap.StandingMeasured)
		s.Products = append(s.Products, snap.Product{Provider: id, Kind: "residential", Cohort: "c",
			Windows: map[string]snap.Window{"7d": windows[id], "24h": day}})
	}
	return s
}

// The measured windows are ranked as if the held one were absent, and the
// held one has no rank: the calculation's ranks (b frozen at 2, c pushed to
// 3 and d sharing it) give way to the measured networks' own 1, 2, 3.
func TestHeldRanksAreTheMeasuredNetworksOwn(t *testing.T) {
	t.Parallel()
	// The previous build was mixed the same way: b 2nd, c and d pushed down
	// to 3rd and 4th. Among the measured ones c and d kept their places (2nd
	// and 3rd): no move is shown.
	held := heldTestSnapshot(map[string]snap.Window{
		"a": withPrevious(heldTestWindow(90, "ready", 1, 10, 1, 4, snap.StandingMeasured), 1),
		"b": withPrevious(heldTestWindow(80, "ready", 2, 9.5, 2, 4, snap.StandingFrozen), 2),
		"c": withPrevious(heldTestWindow(70, "retained", 3, 9, 3, 4, snap.StandingMeasured), 3),
		"d": withPrevious(heldTestWindow(60, "ready", 3, 9, 3.5, 4, snap.StandingMeasured), 4),
		"e": withPrevious(heldTestWindow(50, "expired", nan, nan, nan, nan, snap.StandingMeasured), nan),
	})
	absent := heldTestSnapshot(map[string]snap.Window{
		"a": withPrevious(heldTestWindow(90, "ready", 1, 10, 1, 3, snap.StandingMeasured), 1),
		"c": withPrevious(heldTestWindow(70, "retained", 2, 9, 2.5, 3, snap.StandingMeasured), 2),
		"d": withPrevious(heldTestWindow(60, "ready", 3, 9, 2.5, 3, snap.StandingMeasured), 3),
		"e": withPrevious(heldTestWindow(50, "expired", nan, nan, nan, nan, snap.StandingMeasured), nan),
	})
	before, _ := json.Marshal(held.Products[0].Windows["24h"])
	unmixHeldRanks(held)
	unmixHeldRanks(absent) // no held window: as published
	unmixHeldRanks(nil)
	got := map[string]snap.Product{}
	for _, p := range held.Products {
		got[p.Provider] = p
	}
	for _, p := range absent.Products {
		x, _ := json.Marshal(got[p.Provider].Windows)
		y, _ := json.Marshal(p.Windows)
		if string(x) != string(y) {
			t.Errorf("%s:\n%s\nwant (the held network absent)\n%s", p.Provider, x, y)
		}
	}
	if after, _ := json.Marshal(held.Products[0].Windows["24h"]); string(after) != string(before) {
		t.Errorf("a range without a held window moved:\n%s\nwas\n%s", after, before)
	}
	b := got["b"].Windows["7d"]
	balanced, target := b.Scores[RankingProfile], b.Targets["generic_http"].Scores.Success
	if balanced.Score != 80 || balanced.Rank.OK() || balanced.PreviousRank.OK() || b.SuccessOverall.Score != 9.5 ||
		b.SuccessOverall.Rank.OK() || b.SuccessOverall.RankedOf.OK() || b.ChallengeOverall.Rank.OK() ||
		b.BrowserOverall["chrome"].Success.Rank.OK() || target.Rank.OK() || target.RankedOf.OK() || target.Score != 5 {
		t.Errorf("held window keeps its scores without a rank: %+v %+v %+v %+v", balanced, *b.SuccessOverall, b.BrowserOverall, target)
	}
	// API-HELD-STATUS-1: a held score that was ranked says held; a status
	// that already says why there is no rank is kept.
	challenge := b.Targets["generic_http"].Scores.Challenge
	if b.SuccessOverall.Status != scoreHeld || b.ChallengeOverall.Status != scoreHeld ||
		b.BrowserOverall["chrome"].Success.Status != scoreHeld || target.Status != scoreHeld || challenge.Status != notEnoughData {
		t.Errorf("held statuses: success %q, challenge %q, browser %q, target %q/%q", b.SuccessOverall.Status,
			b.ChallengeOverall.Status, b.BrowserOverall["chrome"].Success.Status, target.Status, challenge.Status)
	}
	if c := got["c"].Windows["7d"]; c.SuccessOverall.Status != scoreRanked || c.Targets["generic_http"].Scores.Success.Status != scoreRanked {
		t.Errorf("measured statuses: %q %q", c.SuccessOverall.Status, c.Targets["generic_http"].Scores.Success.Status)
	}
}

// heldStatus marks held only a status that claims a rank.
func TestAHeldScoreIsNotRanked(t *testing.T) {
	t.Parallel()
	for in, want := range map[string]string{scoreRanked: scoreHeld, scorePartialTargets: scoreHeld, notEnoughData: notEnoughData,
		scoreTooFewNetworks: scoreTooFewNetworks, scoreNoRankedTargets: scoreNoRankedTargets, "": ""} {
		if got := heldStatus(in); got != want {
			t.Errorf("heldStatus(%q) = %q, want %q", in, got, want)
		}
	}
}

// One measured network beside a held one is alone: no Atlas Score rank, as
// the calculation gives a network alone in its kind.
func TestAMeasuredNetworkAloneBesideAHeldOneHasNoAtlasRank(t *testing.T) {
	t.Parallel()
	s := heldTestSnapshot(map[string]snap.Window{
		"a": heldTestWindow(90, "ready", 1, 10, 1, 2, snap.StandingMeasured),
		"b": heldTestWindow(95, "ready", 1, 9.5, 2, 2, snap.StandingStopped),
	})
	unmixHeldRanks(s)
	a := s.Products[0].Windows["7d"]
	if a.Scores[RankingProfile].Rank.OK() || a.SuccessOverall.Rank != 1 || a.SuccessOverall.RankedOf != 1 {
		t.Errorf("alone: %+v %+v", a.Scores[RankingProfile], *a.SuccessOverall)
	}
}

// heldShape is four networks with success scores (net00 to net03 ranked
// 1 to 4 on every overall); heldEdit sets their 7d Atlas Scores and holds
// net01's 7d window, frozen at its values of 4 days before, the calculation
// ranking it 2nd and pushing net02 and net03 down (both 3rd).
var heldShape = testscale.Shape{Networks: 4, Countries: 1, Exits: 3, Tail: 5, SuccessScores: true}

func heldEdit(doc map[string]any) {
	for slug, score := range map[string]float64{"net00": 90, "net01": 80, "net02": 70, "net03": 60} {
		setScore(doc, slug, "7d", score)
	}
	editWindow(doc, "net01", "7d", func(w map[string]any) {
		w["scores"].(map[string]any)["balanced"].(map[string]any)["rank"] = 2
		w["period"] = map[string]any{"start": "2026-09-15T14:25:00+00:00", "end": "2026-09-22T14:25:00+00:00", "hours": 168}
		w["standing"] = map[string]any{"status": "frozen", "last_measured": "2026-09-22T14:20:00+00:00",
			"frozen_since": "2026-09-22T17:25:00+00:00", "values_from": "2026-09-22T14:25:00+00:00", "bests": map[string]any{}}
	})
}

// editWindow edits a network's window label in every group.
func editWindow(doc map[string]any, provider, label string, edit func(w map[string]any)) {
	for _, p := range doc["products"].([]any) {
		if p := p.(map[string]any); p["provider"] == provider {
			edit(p["windows"].(map[string]any)[label].(map[string]any))
		}
	}
}

func heldPages(t *testing.T, edits ...func(map[string]any)) *Pages {
	t.Helper()
	return shapePages(t, heldShape, func(doc map[string]any) {
		for _, edit := range edits {
			edit(doc)
		}
	})
}

// A held network is listed after the ranked ones, without a rank (reason
// held), and the measured networks rank 1, 2, 3 among themselves: no two
// share a rank the calculation gave them around the held one.
func TestAHeldNetworkIsListedAfterTheRankedOnesWithoutARank(t *testing.T) {
	t.Parallel()
	pg := heldPages(t, heldEdit)
	r7 := pg.Rankings["7d"]
	var order []string
	for _, r := range r7.Networks {
		order = append(order, r.Slug)
	}
	if !slices.Equal(order, []string{"net00", "net02", "net03", "net01"}) {
		t.Fatalf("7d order %v", order)
	}
	for i, slug := range []string{"net00", "net02", "net03"} {
		r := rowOf(t, r7, slug)
		if r.Rank != Num(i+1) || r.SuccessScore.Rank != Num(i+1) || r.SuccessScore.RankedOf != 3 || r.MeasurementState.CurrentFields != nil {
			t.Errorf("%s: rank %v, success %+v, state %+v", slug, r.Rank, r.SuccessScore.MetricScore, r.MeasurementState)
		}
	}
	h := rowOf(t, r7, "net01")
	if h.Rank.OK() || h.Standing.Rank.OK() || h.PreviousRank.OK() || h.SuccessScore.Rank.OK() || h.ValueRankAllTargets != nil ||
		!slices.Equal(h.MeasurementState.CurrentFields, heldCurrentFields) || h.Score != 80 {
		t.Errorf("held row %+v", h)
	}
	for _, p := range []string{"rank", "successScore.rank", "successScore.rankedOf", "previousRank"} {
		if !slices.Contains(h.NA, p) || h.ReasonOf(p) != NAHeld {
			t.Errorf("%s: na %v, reason %q", p, h.NA, h.ReasonOf(p))
		}
	}
	if h.SuccessScore.Status != scoreHeld || rowOf(t, r7, "net00").SuccessScore.Status != scoreRanked {
		t.Errorf("success status: held %q, measured %q", h.SuccessScore.Status, rowOf(t, r7, "net00").SuccessScore.Status)
	}
	heldTargetCells(t, pg)
	// The network answer: no uptime rank, its tiles ranked with the
	// current windows (its pool is theirs), not "1 of 1"; its latency, the
	// held copy's, not ranked.
	ans := pg.Network["net01/residential"]
	st, tiles := ans.Stats["7d"], ans.Profile.TileRanks["7d"]
	if st.Ranks.UptimePct.Rank.OK() || st.SuccessScore.Rank.OK() || tiles.UniqueIps.Peers != 4 || !tiles.UniqueIps.Rank.OK() ||
		tiles.Latency.Rank.OK() || tiles.Latency.Peers != 3 {
		t.Errorf("held stats ranks %+v, success %+v, tiles %+v", st.Ranks, st.SuccessScore.MetricScore, tiles)
	}
	if st.NAList.ReasonOf("ranks.uptimePct.rank") != NAHeld || ans.Profile.ReasonOf("tileRanks.7d.latency.rank") != NAHeld {
		t.Errorf("held reasons: stats %v %v, profile %v %v", st.NA, st.Reasons, ans.Profile.NA, ans.Profile.Reasons)
	}
	if up := pg.Network["net00/residential"].Stats["7d"].Ranks.UptimePct; up.Peers != 3 {
		t.Errorf("measured uptime rank %+v: the held network is no peer", up)
	}
	if st.SuccessScore.Status != scoreHeld || st.ChallengeScore == nil || st.ChallengeScore.Status != scoreHeld {
		t.Errorf("held stats statuses: success %+v, challenge %+v", st.SuccessScore.MetricScore, st.ChallengeScore)
	}
}

// heldTargetCells checks the 7d /v1/targets body: the held network's cells
// say held, the measured ones' ranked, and every target's shared status is
// the measured networks' (API-HELD-STATUS-1).
func heldTargetCells(t *testing.T, pg *Pages) {
	t.Helper()
	ans, ok := pg.Registered[targetsPath("residential", "7d", "")].(*TargetsAnswer)
	if !ok {
		t.Fatalf("no 7d targets body (unbuilt: %v)", pg.Unbuilt)
	}
	cells := 0
	for _, n := range ans.Networks {
		want := scoreRanked
		if n.Slug == "net01" {
			want = scoreHeld
		}
		for id, c := range n.Cells {
			if c.Scores != nil && c.Scores.Success.Status != "" {
				cells++
				if c.Scores.Success.Status != want {
					t.Errorf("%s %s: status %q, want %q", n.Slug, id, c.Scores.Success.Status, want)
				}
			}
		}
	}
	for _, te := range ans.Targets {
		for engine, st := range te.ScoreStatus {
			if st.Status == scoreHeld {
				t.Errorf("target %s %s: shared status %+v", te.ID, engine, st)
			}
		}
	}
	if cells == 0 {
		t.Error("no scored cell: the test proves nothing")
	}
}

// The held copy is served unchanged from build to build: the held network's
// figures, ranks and row are the same when its current pool and overlap
// change and a measured network passes its score. Only the current fields
// (measurementState.currentFields) move.
func TestAHeldWindowIsServedTheSameInTwoBuilds(t *testing.T) {
	t.Parallel()
	first := heldPages(t, heldEdit)
	second := heldPages(t, heldEdit, func(doc map[string]any) {
		setScore(doc, "net02", "7d", 95)
		editWindow(doc, "net01", "7d", func(w map[string]any) {
			pool := w["pool"].(map[string]any)
			pool["unique_ips"] = pool["unique_ips"].(float64) - 1
			w["overlap"].(map[string]any)["exclusive_share"], w["overlap"].(map[string]any)["shared_share"] = 0.5, 0.5
		})
	})
	if r := rowOf(t, second.Rankings["7d"], "net02"); r.Rank != 1 {
		t.Fatalf("net02 passes net00 in the second build: rank %v", r.Rank)
	}
	for name, pair := range map[string][2]any{
		"stats":       {first.Network["net01/residential"].Stats["7d"], second.Network["net01/residential"].Stats["7d"]},
		"ranking row": {rowOf(t, first.Rankings["7d"], "net01"), rowOf(t, second.Rankings["7d"], "net01")},
	} {
		a, b := heldCopy(t, pair[0]), heldCopy(t, pair[1])
		if a != b {
			t.Errorf("%s moved:\n%s\nthen\n%s", name, a, b)
		}
	}
	if a, b := first.Network["net01/residential"].Stats["7d"].ExclusiveShare, second.Network["net01/residential"].Stats["7d"].ExclusiveShare; a == b {
		t.Errorf("the current overlap did not move (%v): the test proves nothing", a)
	}
}

// heldCopy is v's JSON without the current fields (heldCurrentFields' groups
// and the current ranks: the datacenter share's and the list price's).
func heldCopy(t *testing.T, v any) string {
	t.Helper()
	raw, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	var m map[string]any
	if err := json.Unmarshal(raw, &m); err != nil {
		t.Fatal(err)
	}
	for _, k := range []string{"uniqueIps", "churnRate", "recurringShare", "claimShare", "countries", "regions", "cities", "asns",
		"datacenterAsnShare", "datacenterIps", "exclusiveShare", "sharedShare", "exclusiveIps", "exclusiveScore", "incidentCount",
		"incidentsTruncated", "incidentsTotal",
		"bands", "pool", "na", "naReason", "naReasons"} {
		delete(m, k)
	}
	if ranks, ok := m["ranks"].(map[string]any); ok {
		delete(ranks, "datacenterAsnShare")
		delete(ranks, "listRate")
	}
	out, err := json.Marshal(m)
	if err != nil {
		t.Fatal(err)
	}
	return string(out)
}

// The movers' earlier ranks are unmixed too: a network ranked below a held
// one of its kind in an earlier build counts one place better, a held one
// has none, and a held network of another kind or build does not count.
func TestTheMoversEarlierRankLeavesTheHeldNetworksOut(t *testing.T) {
	t.Parallel()
	then := time.Date(2026, 11, 28, 12, 0, 0, 0, time.UTC)
	rows := []store.RankRow{
		{AsOf: then, Network: "held", Kind: "residential", Rank: 1, Held: true},
		{AsOf: then, Network: "other-kind", Kind: "mobile", Rank: 1, Held: true},
		{AsOf: then, Network: "a", Kind: "residential", Rank: 2},
		{AsOf: then.Add(time.Hour), Network: "later", Kind: "residential", Rank: 1, Held: true},
	}
	if got := unmixedRank(rows[2], rows); got != 1 {
		t.Errorf("a: %v, want 1", got)
	}
	if got := unmixedRank(rows[0], rows); got.OK() {
		t.Errorf("held: %v, want none", got)
	}
	// a was 2nd behind a held network then and is 1st now: no move.
	c := &Context{GeneratedAt: snap.JSISO(then.Add(24 * time.Hour)), Inputs: &store.Inputs{Ranks: rows},
		Entries: []*entry{{P: &model.Provider{Slug: "a", PrimaryKind: "residential", Score: model.ScoreView{Rank: 1}},
			Snap: map[string]*snap.Product{"residential": {ID: "a"}}}}}
	if m := movers(c, rangeMeta("7d"), nil); len(m) != 0 {
		t.Errorf("movers %+v", m)
	}
}
