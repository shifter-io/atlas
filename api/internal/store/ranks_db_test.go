package store_test

import (
	"encoding/json"
	"slices"
	"strconv"
	"testing"
	"time"

	"github.com/shifter-io/atlas/api/internal/build"
)

// rankedHead is v4Head as of asOf with shifter's and acme's 30d balanced
// ranks.
func rankedHead(t *testing.T, asOf time.Time, shifter, acme int) []byte {
	t.Helper()
	var doc map[string]any
	if err := json.Unmarshal(v4Head(t, 0), &doc); err != nil {
		t.Fatal(err)
	}
	doc["as_of"] = asOf.Format(time.RFC3339)
	for _, raw := range doc["networks"].([]any) {
		n := raw.(map[string]any)
		rank := shifter
		if n["provider"] == "acme" {
			rank = acme
		}
		w := n["windows"].(map[string]any)["30d"].(map[string]any)
		scores, _ := w["scores"].(map[string]any)
		if scores == nil {
			scores = map[string]any{}
			w["scores"] = scores
		}
		balanced, _ := scores["balanced"].(map[string]any)
		if balanced == nil {
			balanced = map[string]any{}
			scores["balanced"] = balanced
		}
		balanced["rank"], balanced["previous_rank"] = rank, rank
	}
	out, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	return out
}

// CHANGELOG-REAL-1 (#1314): the load reads each network's rank in the kept
// published builds of the 30 days before the current one, oldest first
// (not one 40 days old, not an unpublished one), and the changelog's movers
// compare the current rank with each range's oldest: shifter rose from 2nd
// to 1st over 7 and 30 days. The snapshot's previous_rank, the build just
// before, shows no move.
func TestMoversCompareTheRankOfTheRangesOldestKeptBuild(t *testing.T) {
	t.Parallel()
	db, _ := networkLists(t)
	now := time.Date(2026, 11, 17, 3, 5, 0, 0, time.UTC)
	db.Publish(t, rankedHead(t, now.Add(-40*24*time.Hour), 9, 9))
	db.Publish(t, rankedHead(t, now.Add(-3*24*time.Hour), 2, 1))
	unpublished := db.Publish(t, rankedHead(t, now.Add(-2*24*time.Hour), 5, 5))
	db.Exec(t, "UPDATE calculation_builds SET published = false WHERE build_id = "+strconv.FormatInt(unpublished, 10))
	db.Publish(t, rankedHead(t, now.Add(-4*time.Hour), 1, 2))
	db.Publish(t, rankedHead(t, now, 1, 2))
	in := load(t, db)
	var got []string
	for _, r := range in.Ranks {
		got = append(got, r.AsOf.UTC().Format("01-02T15")+" "+r.Network+" "+strconv.Itoa(int(r.Rank)))
	}
	want := []string{"11-14T03 acme:residential:network 1", "11-14T03 shifter:residential:network 2",
		"11-16T23 acme:residential:network 2", "11-16T23 shifter:residential:network 1"}
	if len(got) != len(want) {
		t.Fatalf("ranks %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Errorf("rank %d is %q, want %q", i, got[i], want[i])
		}
	}
	res, err := build.Build(in)
	if err != nil {
		t.Fatal(err)
	}
	for rangeID, moves := range map[string]int{"24h": 0, "7d": 2, "30d": 2} {
		m := res.Pages.Changelog[rangeID].Movers
		if len(m) != moves {
			t.Errorf("%s movers %+v, want %d", rangeID, m, moves)
			continue
		}
		if moves > 0 && (m[0].Slug != "acme" || m[0].Delta != -1 || m[1].Slug != "shifter" || m[1].PreviousRank != 2 || m[1].Delta != 1) {
			t.Errorf("%s movers %+v: want acme down one, shifter up one from 2nd", rangeID, m)
		}
	}
}

// HELD-RANK-1: the rank history reads each network's score, kind and
// whether it was held, and the movers place a build's ranks again by the
// held rule. Three days ago acme was frozen at a stored rank of 3, one past
// the last place (the calculation keeps a frozen rank at its floor); placed
// again it was 2nd, as it is now: no move, and shifter none either.
func TestTheRankHistoryMarksAHeldNetwork(t *testing.T) {
	t.Parallel()
	db, _ := networkLists(t)
	now := time.Date(2026, 11, 17, 3, 5, 0, 0, time.UTC)
	var doc map[string]any
	if err := json.Unmarshal(rankedHead(t, now.Add(-3*24*time.Hour), 1, 3), &doc); err != nil {
		t.Fatal(err)
	}
	for _, raw := range doc["networks"].([]any) {
		n := raw.(map[string]any)
		w := n["windows"].(map[string]any)["30d"].(map[string]any)
		w["scores"].(map[string]any)["balanced"].(map[string]any)["score"] = 90.0
		if n["provider"] == "acme" {
			w["standing"] = map[string]any{"status": "frozen"}
			w["scores"].(map[string]any)["balanced"].(map[string]any)["score"] = 80.0
		}
	}
	held, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	db.Publish(t, held)
	db.Publish(t, rankedHead(t, now, 1, 2))
	in := load(t, db)
	var got []string
	for _, r := range in.Ranks {
		got = append(got, r.Network+" "+r.Kind+" "+strconv.FormatBool(r.Held)+" "+strconv.FormatFloat(r.Score, 'f', -1, 64))
	}
	if want := []string{"acme:residential:network residential true 80", "shifter:residential:network residential false 90"}; !slices.Equal(got, want) {
		t.Fatalf("ranks %v, want %v", got, want)
	}
	res, err := build.Build(in)
	if err != nil {
		t.Fatal(err)
	}
	if m := res.Pages.Changelog["7d"].Movers; len(m) != 0 {
		t.Errorf("acme and shifter kept their places: movers %+v", m)
	}
}

// EXPIRED-LASTGOOD-1: the rank history also reads a measured network whose
// expired score the calculation left unranked (rank 0, Expired), and the
// movers place that build by score as the API ranked it. Three days ago
// acme's 95 had expired: the API ranked it 1st and shifter 2nd, as now, so
// neither moved (shifter's stored 1st was from a ranking without acme). Ten
// days ago acme's expired value was by an earlier methodology: not read.
func TestTheRankHistoryReadsAnExpiredScore(t *testing.T) {
	t.Parallel()
	db, _ := networkLists(t)
	now := time.Date(2026, 11, 17, 3, 5, 0, 0, time.UTC)
	db.Publish(t, expiredHead(t, now.Add(-10*24*time.Hour), "method-before"))
	db.Publish(t, expiredHead(t, now.Add(-3*24*time.Hour), ""))
	db.Publish(t, rankedHead(t, now, 2, 1))
	in := load(t, db)
	var got []string
	for _, r := range in.Ranks {
		got = append(got, r.Network+" "+strconv.Itoa(int(r.Rank))+" "+strconv.FormatBool(r.Expired)+" "+strconv.FormatFloat(r.Score, 'f', -1, 64))
	}
	if want := []string{"shifter:residential:network 1 false 90",
		"acme:residential:network 0 true 95", "shifter:residential:network 1 false 90"}; !slices.Equal(got, want) {
		t.Fatalf("ranks %v, want %v", got, want)
	}
	res, err := build.Build(in)
	if err != nil {
		t.Fatal(err)
	}
	if m := res.Pages.Changelog["7d"].Movers; len(m) != 0 {
		t.Errorf("acme and shifter kept their places: movers %+v", m)
	}
}

// expiredHead is rankedHead as of asOf with shifter ready at 90, ranked 1st,
// and acme's 95 expired, unranked, its value by methodology (the build's
// when "").
func expiredHead(t *testing.T, asOf time.Time, methodology string) []byte {
	t.Helper()
	var doc map[string]any
	if err := json.Unmarshal(rankedHead(t, asOf, 1, 0), &doc); err != nil {
		t.Fatal(err)
	}
	if methodology == "" {
		methodology = doc["methodology"].(map[string]any)["id"].(string)
	}
	for _, raw := range doc["networks"].([]any) {
		n := raw.(map[string]any)
		b := n["windows"].(map[string]any)["30d"].(map[string]any)["scores"].(map[string]any)["balanced"].(map[string]any)
		b["score"], b["state"] = 90.0, "ready"
		if n["provider"] == "acme" {
			b["score"], b["state"], b["rank"], b["previous_rank"], b["methodology_id"] = 95.0, "expired", nil, nil, methodology
		}
	}
	out, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	return out
}

// HELD-EXPIRED-RANK-1: the rank history also reads a frozen network whose
// expired score the calculation left unranked (Held, Expired, rank 0), and
// the movers place that build by score, as the API ranks it now. acme, frozen
// with an expired 95 three days ago and now, is 1st in both, shifter 2nd
// (its stored 1st was from a ranking without acme): neither moved.
func TestTheRankHistoryReadsAFrozenExpiredScore(t *testing.T) {
	t.Parallel()
	db, _ := networkLists(t)
	now := time.Date(2026, 11, 17, 3, 5, 0, 0, time.UTC)
	db.Publish(t, frozenExpiredHead(t, now.Add(-3*24*time.Hour)))
	db.Publish(t, frozenExpiredHead(t, now))
	in := load(t, db)
	var got []string
	for _, r := range in.Ranks {
		got = append(got, r.Network+" "+strconv.Itoa(int(r.Rank))+" "+strconv.FormatBool(r.Held)+" "+strconv.FormatBool(r.Expired))
	}
	if want := []string{"acme:residential:network 0 true true", "shifter:residential:network 1 false false"}; !slices.Equal(got, want) {
		t.Fatalf("ranks %v, want %v", got, want)
	}
	res, err := build.Build(in)
	if err != nil {
		t.Fatal(err)
	}
	ranked := map[string]build.Num{}
	for _, n := range res.Pages.Rankings["30d"].Networks {
		ranked[n.Slug] = n.Rank
	}
	if ranked["acme"] != 1 || ranked["shifter"] != 2 {
		t.Errorf("30d ranks %v: want acme 1st, shifter 2nd", ranked)
	}
	if m := res.Pages.Changelog["7d"].Movers; len(m) != 0 {
		t.Errorf("acme and shifter kept their places: movers %+v", m)
	}
}

// frozenExpiredHead is expiredHead (by the build's methodology) with acme's
// 30d window frozen.
func frozenExpiredHead(t *testing.T, asOf time.Time) []byte {
	t.Helper()
	var doc map[string]any
	if err := json.Unmarshal(expiredHead(t, asOf, ""), &doc); err != nil {
		t.Fatal(err)
	}
	for _, raw := range doc["networks"].([]any) {
		if n := raw.(map[string]any); n["provider"] == "acme" {
			at := asOf.Add(-26 * time.Hour).Format(time.RFC3339)
			n["windows"].(map[string]any)["30d"].(map[string]any)["standing"] = map[string]any{"status": "frozen",
				"last_measured": at, "frozen_since": at, "values_from": at, "bests": map[string]any{}}
		}
	}
	out, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	return out
}
