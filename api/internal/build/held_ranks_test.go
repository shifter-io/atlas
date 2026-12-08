package build

import (
	"encoding/json"
	"fmt"
	"maps"
	"slices"
	"testing"
	"time"

	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
	"github.com/shifter-io/atlas/api/internal/store"
	"github.com/shifter-io/atlas/api/internal/testscale"
)

// HELD-RANK-1: a held window is ranked with the measured ones, at its last
// good rank, never shown without one.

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

// eighteen is a 7d group of 17 measured networks m00 to m16 with the Atlas
// Scores values (their overalls a tenth of them), ranked 1 to 15, 17 and 18
// as the calculation ranks them beside a frozen network "held" with kept
// score kept and stored rank 16, and every previous rank its rank: nothing
// moved since the build before.
func eighteen(values []Num, kept Num) *snap.Snapshot {
	windows := map[string]snap.Window{}
	for i, v := range values {
		rank := Num(i + 1)
		if i >= 15 {
			rank++
		}
		windows[fmt.Sprintf("m%02d", i)] = withPrevious(heldTestWindow(v, "ready", rank, v/10, rank, 18, snap.StandingMeasured), rank)
	}
	windows["held"] = withPrevious(heldTestWindow(kept, "ready", 16, kept/10, 16, 18, snap.StandingFrozen), 16)
	return heldTestSnapshot(windows)
}

// descending is n scores from 100 down in steps of 2.
func descending(n int) []Num {
	out := make([]Num, n)
	for i := range out {
		out[i] = Num(100 - 2*i)
	}
	return out
}

// servedRank is a 7d window's balanced rank and previous rank, and its
// success, challenge and browser overalls' rank, rankedOf and status.
type servedRank struct {
	rank, previous, success, of, challenge, browser Num
	status                                          string
}

func servedRanks(s *snap.Snapshot) map[string]servedRank {
	out := map[string]servedRank{}
	for _, p := range s.Products {
		w := p.Windows["7d"]
		b := w.Scores[RankingProfile]
		out[p.Provider] = servedRank{b.Rank, b.PreviousRank, w.SuccessOverall.Rank, w.SuccessOverall.RankedOf, w.ChallengeOverall.Rank,
			w.BrowserOverall["chrome"].Success.Rank, w.SuccessOverall.Status}
	}
	return out
}

// checkNumbered fails unless the balanced ranks and the success overall's
// ranks of got are each 1 to n, no number shared or skipped.
func checkNumbered(t *testing.T, got map[string]servedRank, n int) {
	t.Helper()
	var balanced, success []Num
	for _, r := range got {
		balanced, success = append(balanced, r.rank), append(success, r.success)
	}
	slices.Sort(balanced)
	slices.Sort(success)
	for i := range n {
		if balanced[i] != Num(i+1) || success[i] != Num(i+1) {
			t.Fatalf("ranks %v and %v, want 1 to %d", balanced, success, n)
		}
	}
}

// The card's case: 18 networks, one frozen at its last good rank 16 while
// its kept score is the 4th best, nothing else changed. It is served 16 of
// 18 on the Atlas Score and every overall, with its kept status; the 17
// measured networks take 1 to 15, 17 and 18 in their order; nobody shows a
// move; the ranked peers count it (18). The 24h range, with no held window,
// is left as published.
func TestAFrozenNetworkKeepsItsLastGoodRank(t *testing.T) {
	t.Parallel()
	s := eighteen(descending(17), 93)
	day, _ := json.Marshal(s.Products[0].Windows["24h"])
	rankHeld(s)
	setRankedPeers(s)
	got := servedRanks(s)
	if h := got["held"]; h.rank != 16 || h.previous != 16 || h.success != 16 || h.of != 18 || h.challenge != 16 || h.browser != 16 ||
		h.status != scoreRanked {
		t.Errorf("held %+v, want 16 of 18, ranked, no move", h)
	}
	for i := range 17 {
		want := Num(i + 1)
		if i >= 15 {
			want++
		}
		if m := got[fmt.Sprintf("m%02d", i)]; m.rank != want || m.success != want || m.of != 18 || m.previous != m.rank {
			t.Errorf("m%02d %+v, want %v of 18, no move", i, m, want)
		}
	}
	checkNumbered(t, got, 18)
	for _, p := range s.Products {
		if p.Provider == "held" && rankedPeers(p.Windows["7d"].Scores[RankingProfile]) != 18 {
			t.Errorf("held ranked peers %v, want 18", p.Windows["7d"].Scores[RankingProfile].RankedPeers)
		}
	}
	if after, _ := json.Marshal(s.Products[0].Windows["24h"]); string(after) != string(day) {
		t.Errorf("a range without a held window moved:\n%s\nwas\n%s", after, day)
	}
}

// A measured network that now beats the kept score passes it: 16 networks
// score above 69, so the frozen one moves down to 17 and shows that move
// (its previous rank 16 stays), the last measured network to 18.
func TestAMeasuredNetworkThatBeatsTheKeptScorePassesIt(t *testing.T) {
	t.Parallel()
	s := eighteen(descending(17), 69)
	rankHeld(s)
	got := servedRanks(s)
	if h := got["held"]; h.rank != 17 || h.previous != 16 || h.success != 17 || h.of != 18 {
		t.Errorf("held %+v, want 17 of 18, previous 16", h)
	}
	if m := got["m16"]; m.rank != 18 || m.previous != 18 {
		t.Errorf("m16 %+v, want 18", m)
	}
	checkNumbered(t, got, 18)
}

// The floor binds: m02 falls from 96 to 95, below the kept 95.5, but the
// frozen network never ranks above its stored 16 and m02 stays 3rd: nobody
// shows a move.
func TestTheFloorHoldsWhenTheNetworksAboveFallBelowTheKeptScore(t *testing.T) {
	t.Parallel()
	values := descending(17)
	values[2] = 95
	s := eighteen(values, 95.5)
	rankHeld(s)
	for name, r := range servedRanks(s) {
		if r.previous != r.rank {
			t.Errorf("%s shows a move: %+v", name, r)
		}
	}
	if h := servedRanks(s)["held"]; h.rank != 16 {
		t.Errorf("held %+v, want 16", h)
	}
}

// Two frozen networks: a (kept 99, stored 5) never ranks above 5, b (kept
// 80.5, stored 10) after the 11 better scores, a's among them: 12th.
func TestTwoFrozenNetworks(t *testing.T) {
	t.Parallel()
	windows := map[string]snap.Window{}
	for i, v := range descending(16) {
		windows[fmt.Sprintf("m%02d", i)] = heldTestWindow(v, "ready", Num(i+1), v/10, Num(i+1), 16, snap.StandingMeasured)
	}
	windows["a"] = heldTestWindow(99, "ready", 5, 9.9, 5, 17, snap.StandingFrozen)
	windows["b"] = heldTestWindow(80.5, "ready", 10, 8.05, 10, 17, snap.StandingFrozen)
	s := heldTestSnapshot(windows)
	rankHeld(s)
	got := servedRanks(s)
	if got["a"].rank != 5 || got["a"].success != 5 || got["b"].rank != 12 || got["b"].success != 12 || got["b"].of != 18 {
		t.Errorf("a %+v, b %+v, want 5 and 12 of 18", got["a"], got["b"])
	}
	if got["m04"].rank != 6 || got["m10"].rank != 13 {
		t.Errorf("m04 %+v, m10 %+v, want 6 and 13", got["m04"], got["m10"])
	}
	checkNumbered(t, got, 18)
}

// A stopped window (no kept values) ranks last, every stopped one on the
// same place, counted in rankedOf; the frozen one ranks among the measured.
func TestAStoppedNetworkRanksLast(t *testing.T) {
	t.Parallel()
	stopped := func() snap.Window { return heldTestWindow(nan, "", nan, nan, nan, nan, snap.StandingStopped) }
	s := heldTestSnapshot(map[string]snap.Window{
		"a": heldTestWindow(90, "ready", 1, 9, 1, 4, snap.StandingMeasured),
		"b": heldTestWindow(80, "ready", 3, 8, 3, 4, snap.StandingMeasured),
		"c": heldTestWindow(70, "ready", 4, 7, 4, 4, snap.StandingMeasured),
		"f": heldTestWindow(85, "ready", 2, 8.5, 2, 4, snap.StandingFrozen),
		"x": stopped(), "y": stopped(),
	})
	rankHeld(s)
	got := servedRanks(s)
	for name, want := range map[string]Num{"a": 1, "f": 2, "b": 3, "c": 4, "x": 5, "y": 5} {
		if r := got[name]; r.rank != want || r.success != want || r.challenge != want || r.of != 6 {
			t.Errorf("%s %+v, want %v of 6", name, r, want)
		}
	}
	for _, p := range s.Products {
		if p.Provider == "x" && p.Windows["7d"].Targets["generic_http"].Scores.Success.Rank != 2 {
			t.Errorf("a stopped window's target score ranks last: %+v", p.Windows["7d"].Targets["generic_http"].Scores.Success)
		}
	}
}

// A frozen network shows no move where the calculation's numbering and this
// one differ: a tie run it joins below its floor (the calculation keeps it
// at 4 beside two measured 3rds; here the three share 3), and a floor past
// the last place (stored 5 among 4: here 4th).
func TestAFrozenNetworkShowsNoMoveFromTheNumbering(t *testing.T) {
	t.Parallel()
	for name, c := range map[string]struct {
		measured   []Num
		kept, want Num
	}{"tie run": {[]Num{100, 90, 80, 80}, 80, 3}, "floor past the last place": {[]Num{100, 90, 80}, 50, 4}} {
		windows := map[string]snap.Window{}
		for i, v := range c.measured {
			rank := Num(min(i+1, 3))
			windows[fmt.Sprintf("m%d", i)] = withPrevious(heldTestWindow(v, "ready", rank, v/10, rank, 5, snap.StandingMeasured), rank)
		}
		stored := Num(len(c.measured) + 2)
		if name == "tie run" {
			stored = 4
		}
		windows["held"] = withPrevious(heldTestWindow(c.kept, "ready", stored, c.kept/10, stored, 5, snap.StandingFrozen), stored)
		s := heldTestSnapshot(windows)
		rankHeld(s)
		for slug, r := range servedRanks(s) {
			if r.previous != r.rank || slug == "held" && r.rank != c.want {
				t.Errorf("%s: %s %+v, want no move (held at %v)", name, slug, r, c.want)
			}
		}
	}
}

// A frozen window's target scores rank among the measured ones by their
// kept score, never above their stored rank; a status that says why there
// is no rank (not_enough_data) is kept, unranked.
func TestAFrozenTargetScoreRanksAmongTheMeasuredOnes(t *testing.T) {
	t.Parallel()
	windows := map[string]snap.Window{}
	for i, v := range []Num{6, 5, 4} {
		w := heldTestWindow(90-Num(i), "ready", Num(i+1), 9, Num(i+1), 3, snap.StandingMeasured)
		w.Targets["generic_http"].Scores.Success = snap.MetricScore{Score: v, Rank: Num(i + 1), RankedOf: 3, Status: scoreRanked}
		w.Targets["generic_http"].Scores.Challenge = snap.MetricScore{Score: nan, Rank: nan, RankedOf: nan, Status: notEnoughData}
		windows[fmt.Sprintf("m%d", i)] = w
	}
	held := heldTestWindow(80, "ready", 4, 8, 4, 4, snap.StandingFrozen)
	held.Targets["generic_http"].Scores.Success = snap.MetricScore{Score: 5.5, Rank: 2, RankedOf: 4, Status: scoreRanked}
	held.Targets["generic_http"].Scores.Challenge = snap.MetricScore{Score: nan, Rank: nan, RankedOf: nan, Status: notEnoughData}
	windows["held"] = held
	s := heldTestSnapshot(windows)
	rankHeld(s)
	for _, p := range s.Products {
		scores := p.Windows["7d"].Targets["generic_http"].Scores
		want := map[string]Num{"m0": 1, "held": 2, "m1": 3, "m2": 4}[p.Provider]
		if scores.Success.Rank != want || scores.Success.RankedOf != 4 || scores.Success.Status != scoreRanked {
			t.Errorf("%s target success %+v, want %v of 4", p.Provider, scores.Success, want)
		}
		if scores.Challenge.Rank.OK() || scores.Challenge.Status != notEnoughData {
			t.Errorf("%s target challenge %+v", p.Provider, scores.Challenge)
		}
	}
}

// A snapshot without a held window is left exactly as published.
func TestRanksWithoutAHeldWindowAreLeftAsPublished(t *testing.T) {
	t.Parallel()
	s := heldTestSnapshot(map[string]snap.Window{
		"a": heldTestWindow(90, "ready", 2, 9, 3, 7, snap.StandingMeasured),
		"b": heldTestWindow(80, "ready", 1, 8, 1, 7, snap.StandingMeasured),
	})
	before, _ := json.Marshal(s)
	rankHeld(s)
	rankHeld(nil)
	if after, _ := json.Marshal(s); string(after) != string(before) {
		t.Errorf("moved:\n%s\nwas\n%s", after, before)
	}
}

// The published value rank: the measured networks ranked among themselves,
// the frozen one at its stored 3rd; placed again, the frozen one (cost 1.5)
// is 3rd of 4 and the most expensive measured network 4th. A kind without a
// held network keeps its published ranks.
func TestTheValueRankPlacesAFrozenNetwork(t *testing.T) {
	t.Parallel()
	rank := func(n int) *int { return &n }
	frozen := Measurement{Status: model.S(snap.StandingFrozen)}
	rows := []RankingRow{
		{Slug: "a", Kind: "residential", CostPer1kAllTargets: 1, ValueRankAllTargets: rank(1), valueRanked: 3},
		{Slug: "b", Kind: "residential", CostPer1kAllTargets: 2, ValueRankAllTargets: rank(2), valueRanked: 3},
		{Slug: "c", Kind: "residential", CostPer1kAllTargets: 3, ValueRankAllTargets: rank(3), valueRanked: 3},
		{Slug: "held", Kind: "residential", CostPer1kAllTargets: 1.5, ValueRankAllTargets: rank(3), valueRanked: 4, MeasurementState: frozen},
		{Slug: "m", Kind: "mobile", CostPer1kAllTargets: 9, ValueRankAllTargets: rank(2), valueRanked: 5},
	}
	placeHeldValueRanks(rows)
	for i, want := range []int{1, 2, 4, 3, 2} {
		if r := rows[i]; *r.ValueRankAllTargets != want || r.Kind == "residential" && r.valueRanked != 4 {
			t.Errorf("%s: %d of %d, want %d", r.Slug, *r.ValueRankAllTargets, r.valueRanked, want)
		}
	}
	if rows[4].valueRanked != 5 {
		t.Errorf("mobile ranked of %d, want 5 (as published)", rows[4].valueRanked)
	}
}

// The movers' earlier rank is placed again by the held rule: in a build
// where a network of its kind was frozen at a stored 1st above a better
// measured score, that one was 1st, as it is now (no move); the frozen one
// 2nd. A held network of another kind or build does not count, and a build
// without one keeps its stored ranks.
func TestTheMoversEarlierRankIsPlacedByTheHeldRule(t *testing.T) {
	t.Parallel()
	then := time.Date(2026, 11, 28, 12, 0, 0, 0, time.UTC)
	rows := []store.RankRow{
		{AsOf: then, Network: "held", Kind: "residential", Rank: 1, Score: 80, Held: true},
		{AsOf: then, Network: "other-kind", Kind: "mobile", Rank: 1, Score: 99, Held: true},
		{AsOf: then, Network: "a", Kind: "residential", Rank: 2, Score: 90},
		{AsOf: then.Add(time.Hour), Network: "later", Kind: "residential", Rank: 1, Score: 99, Held: true},
		{AsOf: then.Add(-time.Hour), Network: "a", Kind: "residential", Rank: 3, Score: 90},
	}
	for i, want := range map[int]Num{0: 2, 2: 1, 4: 3} {
		if got := placedRank(rows[i], rows); got != want {
			t.Errorf("%s at %s: %v, want %v", rows[i].Network, rows[i].AsOf, got, want)
		}
	}
	c := &Context{GeneratedAt: snap.JSISO(then.Add(24 * time.Hour)), Inputs: &store.Inputs{Ranks: rows[:4]},
		Entries: []*entry{{P: &model.Provider{Slug: "a", PrimaryKind: "residential", Score: model.ScoreView{Rank: 1}},
			Snap: map[string]*snap.Product{"residential": {ID: "a"}}}}}
	if m := movers(c, rangeMeta("7d"), nil); len(m) != 0 {
		t.Errorf("movers %+v", m)
	}
}

// The success chart of a held 30d window: its days run from valuesAsOf to
// valuesAsOf (11:05), so none is filed under the stop date; that date shows
// the held copy's last day, its window, score and rank. A measured window,
// and a held one whose last day is filed under its end date, are unchanged.
func TestAHeldWindowsStopDateShowsItsLastDay(t *testing.T) {
	t.Parallel()
	day := func(start string, score, rank Num) snap.Day {
		return snap.Day{Start: start, SuccessOverall: &snap.SuccessOverall{Score: score, Rank: rank, RankedOf: 18, Status: scoreRanked}}
	}
	days := []snap.Day{day("2026-12-05T11:05:00+00:00", 7.27, 17), day("2026-12-06T11:05:00+00:00", 7.26, 16)}
	answer := func(days []snap.Day, end string, held bool) *NetworkAnswer {
		a := &NetworkAnswer{Days: []DayRow{{Day: "2026-12-05"}, {Day: "2026-12-06"}, {Day: "2026-12-07"}}}
		a.setDayScores(days, end, held)
		return a
	}
	a := answer(days, "2026-12-07T11:05:00+00:00", true)
	last, stop := a.Days[1].SuccessScore, a.Days[2].SuccessScore
	if last == nil || stop == nil || stop.Score != 7.26 || stop.Rank != 16 || stop.ScoreWindow != last.ScoreWindow ||
		stop.ScoreWindow.End != "2026-12-07T11:05:00.000Z" {
		t.Fatalf("stop date %+v, last day %+v", stop, last)
	}
	if a := answer(days, "2026-12-07T11:05:00+00:00", false); a.Days[2].SuccessScore != nil {
		t.Errorf("a measured window's stop date %+v", a.Days[2].SuccessScore)
	}
	late := []snap.Day{day("2026-12-05T12:15:00+00:00", 7.27, 17), day("2026-12-06T12:15:00+00:00", 7.26, 16)}
	a = answer(late, "2026-12-07T12:15:00+00:00", true)
	if a.Days[0].SuccessScore != nil || a.Days[1].SuccessScore.Score != 7.27 || a.Days[2].SuccessScore.Score != 7.26 {
		t.Errorf("filed under its own dates: %+v %+v %+v", a.Days[0].SuccessScore, a.Days[1].SuccessScore, a.Days[2].SuccessScore)
	}
}

// heldShape is four networks with success scores (net00 to net03 ranked
// 1 to 4 on every overall); heldEdit sets their 7d Atlas Scores and holds
// net01's 7d window, frozen at its values of 4 days before at a stored rank
// of 2.
var heldShape = testscale.Shape{Networks: 4, Countries: 1, Exits: 3, Tail: 5, SuccessScores: true}

func heldEdit(doc map[string]any) {
	heldScores(doc)
	editWindow(doc, "net01", "7d", func(w map[string]any) {
		w["scores"].(map[string]any)["balanced"].(map[string]any)["rank"] = 2
		w["period"] = map[string]any{"start": "2026-09-15T14:25:00+00:00", "end": "2026-09-22T14:25:00+00:00", "hours": 168}
		w["standing"] = map[string]any{"status": "frozen", "last_measured": "2026-09-22T14:20:00+00:00",
			"frozen_since": "2026-09-22T17:25:00+00:00", "values_from": "2026-09-22T14:25:00+00:00", "bests": map[string]any{}}
	})
}

// heldScores sets heldEdit's 7d Atlas Scores, holding no window.
func heldScores(doc map[string]any) {
	for slug, score := range map[string]float64{"net00": 90, "net01": 80, "net02": 70, "net03": 60} {
		setScore(doc, slug, "7d", score)
	}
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

// A held network is ranked and listed at its rank, not where its kept score
// would put it (HELD-RANK-1): net01, frozen at a stored 3rd with the best
// kept score (95), is served 3rd of 4 with its kept status, no rank is null
// for being held, and its uptime, latency and target cell ranks count it.
func TestAHeldNetworkIsListedAtItsRank(t *testing.T) {
	t.Parallel()
	pg := heldPages(t, heldEdit, func(doc map[string]any) {
		editWindow(doc, "net01", "7d", func(w map[string]any) {
			balanced := w["scores"].(map[string]any)["balanced"].(map[string]any)
			balanced["score"], balanced["rank"] = 95.0, 3
		})
	})
	r7 := pg.Rankings["7d"]
	var order []string
	for _, r := range r7.Networks {
		order = append(order, r.Slug)
	}
	if !slices.Equal(order, []string{"net00", "net02", "net01", "net03"}) {
		t.Fatalf("7d order %v", order)
	}
	for i, slug := range order {
		r := rowOf(t, r7, slug)
		if r.Rank != Num(i+1) || r.Position != i+1 || r.Standing.Rank != Num(i+1) || r.Standing.Peers != 4 || r.SuccessScore.RankedOf != 4 {
			t.Errorf("%s: rank %v, position %d, standing %+v, success %+v", slug, r.Rank, r.Position, r.Standing, r.SuccessScore.MetricScore)
		}
	}
	h := rowOf(t, r7, "net01")
	if h.Score != 95 || !h.SuccessScore.Rank.OK() || h.SuccessScore.Status != scoreRanked ||
		!slices.Equal(h.MeasurementState.CurrentFields, heldCurrentFields) || h.CostPer1kAllTargets.OK() && h.ValueRankAllTargets == nil {
		t.Errorf("held row %+v", h)
	}
	for _, p := range []string{"rank", "standing.rank", "successScore.rank", "successScore.rankedOf"} {
		if slices.Contains(h.NA, p) {
			t.Errorf("%s is null (%q)", p, h.ReasonOf(p))
		}
	}
	heldTargetCells(t, pg)
	ans := pg.Network["net01/residential"]
	st, tiles := ans.Stats["7d"], ans.Profile.TileRanks["7d"]
	if !st.Ranks.UptimePct.Rank.OK() || st.Ranks.UptimePct.Peers != 4 || !tiles.Latency.Rank.OK() || tiles.Latency.Peers != 4 ||
		st.SuccessScore.Status != scoreRanked || st.ChallengeScore == nil || st.ChallengeScore.Status == scoreHeld {
		t.Errorf("held stats ranks %+v, success %+v, challenge %+v, tiles %+v", st.Ranks, st.SuccessScore.MetricScore, st.ChallengeScore, tiles)
	}
	if up := pg.Network["net00/residential"].Stats["7d"].Ranks.UptimePct; up.Peers != 4 {
		t.Errorf("measured uptime rank %+v: the held network is a peer", up)
	}
}

// heldTargetCells checks the 7d /v1/targets body: the held network is listed
// 3rd, its cells keep their own statuses and rank with the measured ones.
func heldTargetCells(t *testing.T, pg *Pages) {
	t.Helper()
	ans, ok := pg.Registered[targetsPath("residential", "7d", "")].(*TargetsAnswer)
	if !ok {
		t.Fatalf("no 7d targets body (unbuilt: %v)", pg.Unbuilt)
	}
	cells := 0
	for _, n := range ans.Networks {
		if n.Slug == "net01" && n.Position != 3 {
			t.Errorf("held network at position %d, want 3", n.Position)
		}
		for id, c := range n.Cells {
			if c.Scores != nil && c.Scores.Success.Status == scoreHeld || c.SuccessRate.OK() && !c.SuccessRank.Rank.OK() {
				t.Errorf("%s %s: status %+v, success rank %+v", n.Slug, id, c.Scores, c.SuccessRank)
			}
			if n.Slug == "net01" && c.SuccessRate.OK() {
				cells++
			}
		}
	}
	if cells == 0 {
		t.Error("no held cell with a success rate: the test proves nothing")
	}
}

// The held copy is served unchanged from build to build: the held network's
// figures, ranks and row are the same when its current pool and overlap
// change and a measured network below it passes another one. Only the
// current fields (measurementState.currentFields) move.
func TestAHeldWindowIsServedTheSameInTwoBuilds(t *testing.T) {
	t.Parallel()
	first := heldPages(t, heldEdit)
	second := heldPages(t, heldEdit, func(doc map[string]any) {
		setScore(doc, "net03", "7d", 75)
		editWindow(doc, "net01", "7d", func(w map[string]any) {
			pool := w["pool"].(map[string]any)
			pool["unique_ips"] = pool["unique_ips"].(float64) - 1
			w["overlap"].(map[string]any)["exclusive_share"], w["overlap"].(map[string]any)["shared_share"] = 0.5, 0.5
		})
	})
	if r := rowOf(t, second.Rankings["7d"], "net03"); r.Rank != 3 {
		t.Fatalf("net03 passes net02 in the second build: rank %v", r.Rank)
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
	if r := rowOf(t, first.Rankings["7d"], "net01"); r.Rank != 2 {
		t.Errorf("held rank %v, want its stored 2", r.Rank)
	}
	if a, b := first.Network["net01/residential"].Stats["7d"].ExclusiveShare, second.Network["net01/residential"].Stats["7d"].ExclusiveShare; a == b {
		t.Errorf("the current overlap did not move (%v): the test proves nothing", a)
	}
}

// keyPaths adds v's object key paths under prefix to out (array items as
// []), leaving out the subtrees of the keys in skip.
func keyPaths(v any, prefix string, out map[string]bool, skip map[string]bool) {
	switch x := v.(type) {
	case map[string]any:
		for k, c := range x {
			if !skip[k] {
				out[prefix+"."+k] = true
				keyPaths(c, prefix+"."+k, out, skip)
			}
		}
	case []any:
		for _, c := range x {
			keyPaths(c, prefix+"[]", out, skip)
		}
	}
}

// answerKeys is the key paths of every registered answer of pg, by path.
func answerKeys(t *testing.T, pg *Pages, skip map[string]bool) map[string]map[string]bool {
	t.Helper()
	out := map[string]map[string]bool{}
	for path, body := range pg.Registered {
		raw, err := json.Marshal(body)
		if err != nil {
			t.Fatal(err)
		}
		var v any
		if err := json.Unmarshal(raw, &v); err != nil {
			t.Fatal(err)
		}
		out[path] = map[string]bool{}
		keyPaths(v, "", out[path], skip)
	}
	return out
}

// Ranking a held network changes values only: every answer has the key
// paths it has when no network is held, besides FREEZE-HELD-2's
// currentFields (null-reason maps are keyed by the null paths, so left out).
func TestHeldRanksKeepEveryAnswersKeys(t *testing.T) {
	t.Parallel()
	skip := map[string]bool{"naReasons": true, "currentFields": true}
	held, measured := answerKeys(t, heldPages(t, heldEdit), skip), answerKeys(t, heldPages(t, heldScores), skip)
	if len(held) != len(measured) {
		t.Errorf("%d answers, %d without a held network", len(held), len(measured))
	}
	for path, keys := range held {
		for k := range keys {
			if !measured[path][k] {
				t.Errorf("%s: %s is new", path, k)
			}
		}
		for k := range measured[path] {
			if !keys[k] {
				t.Errorf("%s: %s is gone", path, k)
			}
		}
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

// A frozen range with a kept pool (standing pool_from, HELD-POOL-1) serves
// only its outages from the current window; a stopped range, and a frozen one
// without a kept pool (absent or null), the four groups; a measured range
// none.
func TestAKeptPoolLeavesOnlyTheOutagesCurrent(t *testing.T) {
	t.Parallel()
	for body, want := range map[string][]string{
		`{"status":"frozen","pool_from":"2026-12-06T23:00:00+00:00"}`:  keptPoolFields,
		`{"status":"frozen","pool_from":null}`:                         heldCurrentFields,
		`{"status":"frozen"}`:                                          heldCurrentFields,
		`{"status":"stopped","pool_from":"2026-12-06T23:00:00+00:00"}`: heldCurrentFields,
		`{"status":"measured"}`:                                        nil,
	} {
		var s snap.WindowStanding
		if err := json.Unmarshal([]byte(body), &s); err != nil {
			t.Fatal(err)
		}
		sp := &snap.Product{Windows: map[string]snap.Window{"7d": {Standing: &s}}}
		if got := measurement(sp, "7d").CurrentFields; !slices.Equal(got, want) {
			t.Errorf("%s: currentFields %v, want %v", body, got, want)
		}
	}
}
