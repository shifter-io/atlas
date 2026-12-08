package build

import (
	"encoding/json"
	"fmt"
	"maps"
	"math"
	"slices"
	"testing"

	"github.com/shifter-io/atlas/api/internal/snap"
)

// sidesWindow is a 30d window of a v4 network with the hour formula's
// unique IPs at twice its observed pool and its own peer rows.
func sidesWindow(pool float64, peers ...snap.OverlapPeer) map[string]snap.Window {
	w := estWindow(0.5, 0.5, pool, 2*pool)
	w.Overlap.Peers = peers
	return map[string]snap.Window{"30d": w}
}

func sidesPeer(id int, shared, ours, theirs float64) snap.OverlapPeer {
	return snap.OverlapPeer{Provider: "p", ProductID: Num(id), SharedIps: Num(shared), IpsOurs: Num(ours), IpsTheirs: Num(theirs)}
}

// sidesContext: "wide" (product 1) and "narrow" (product 2) whose rows
// differ: wide's row counts 640 shared of its 1000 against 1608 of
// narrow's; narrow's counts 160 of its 402 against 250 of wide's. The
// snapshot's one row for the pair is the side named by first (store/network.go
// keeps the first network's). withPeers false: the windows carry no peers.
// The entries are wide then narrow, narrow first when first is 2.
func sidesContext(first int, withPeers bool) *Context {
	wide, narrow := sidesPeer(2, 640, 1000, 1608), sidesPeer(1, 160, 402, 250)
	row := ovRow("30d", 1, 2, 640, 1000, 1608)
	if first == 2 {
		row = ovRow("30d", 2, 1, 160, 402, 250)
	}
	ww, nw := sidesWindow(1000, wide), sidesWindow(402, narrow)
	if !withPeers {
		ww, nw = sidesWindow(1000), sidesWindow(402)
	}
	entries := []*entry{ovEntry("wide", 1, ww), ovEntry("narrow", 2, nw)}
	if first == 2 {
		entries[0], entries[1] = entries[1], entries[0]
	}
	return &Context{GeneratedAt: "now", Entries: entries, Snapshot: &snap.Snapshot{Overlap: []snap.OverlapRow{row}}}
}

// Each side of a pair reads its own row: its pool, its shares the right way
// round, none above 1, whichever side's row the snapshot kept.
func TestEachSideOfAPairReadsItsOwnRow(t *testing.T) {
	t.Parallel()
	for _, first := range []int{1, 2} {
		n := byNetwork(OverlapFor(sidesContext(first, true), "residential", "30d"))
		wide, narrow := n["wide"], n["narrow"]
		if wide.ObservedPoolIps != 1000 || narrow.ObservedPoolIps != 402 {
			t.Errorf("first %d: observed pools %v and %v", first, wide.ObservedPoolIps, narrow.ObservedPoolIps)
		}
		if len(wide.Peers) != 1 || len(narrow.Peers) != 1 {
			t.Fatalf("first %d: peers %+v and %+v", first, wide.Peers, narrow.Peers)
		}
		wp, np := wide.Peers[0], narrow.Peers[0]
		if wp.Slug != "narrow" || !near(wp.ShareOfOurs, 0.64) || !near(wp.ShareOfTheirs, 640.0/1608) || wp.SharedIps != 1280 {
			t.Errorf("first %d: wide's peer %+v", first, wp)
		}
		if np.Slug != "wide" || !near(np.ShareOfOurs, 160.0/402) || !near(np.ShareOfTheirs, 0.64) || np.SharedIps != 320 {
			t.Errorf("first %d: narrow's peer %+v", first, np)
		}
		if math.Round(wp.ShareOfTheirs.F()*1000) != 398 || math.Round(np.ShareOfOurs.F()*1000) != 398 {
			t.Errorf("first %d: shares %v and %v, want 0.398", first, wp.ShareOfTheirs, np.ShareOfOurs)
		}
		for _, p := range []OverlapPeer{wp, np} {
			if p.ShareOfOurs > 1 || p.ShareOfTheirs > 1 {
				t.Errorf("first %d: a share above 1 in %+v", first, p)
			}
		}
	}
}

// The market counts the pair once, at the larger side's 640, scaled by
// sumOfPools ÷ observedSumOfPools (2) as before, whichever side it reads
// first (first 2: narrow's 160 first).
func TestTheMarketCountsAnAsymmetricPairOnce(t *testing.T) {
	t.Parallel()
	for _, first := range []int{1, 2} {
		m := OverlapFor(sidesContext(first, true), "residential", "30d").Market
		if m.ObservedSumOfPools != 1402 || m.SumOfPools != 2804 || m.SharedIps != 1280 {
			t.Errorf("first %d: market %+v", first, m)
		}
	}
}

// Windows without peers (older payloads, group windows) keep the mirrored
// pair: both sides read the snapshot's one row.
func TestWindowsWithoutPeersMirrorTheOneRow(t *testing.T) {
	t.Parallel()
	n := byNetwork(OverlapFor(sidesContext(1, false), "residential", "30d"))
	wide, narrow := n["wide"], n["narrow"]
	if wide.ObservedPoolIps != 1000 || narrow.ObservedPoolIps != 1608 || len(narrow.Peers) != 1 ||
		!near(narrow.Peers[0].ShareOfOurs, 640.0/1608) || !near(narrow.Peers[0].ShareOfTheirs, 0.64) {
		t.Errorf("wide %+v, narrow %+v", wide, narrow)
	}
}

// The asymmetric rows change values only: the answer's key set is the
// mirrored one's.
func TestAsymmetricRowsKeepTheKeySet(t *testing.T) {
	t.Parallel()
	keysOf := func(c *Context) []string {
		ans := OverlapFor(c, "residential", "30d")
		if err := ans.listNA(); err != nil {
			t.Fatal(err)
		}
		body, err := json.Marshal(ans)
		if err != nil {
			t.Fatal(err)
		}
		var doc any
		if err := json.Unmarshal(body, &doc); err != nil {
			t.Fatal(err)
		}
		keys := map[string]bool{}
		collectKeys("", doc, keys)
		return slices.Sorted(maps.Keys(keys))
	}
	own, mirrored := keysOf(sidesContext(1, true)), keysOf(sidesContext(1, false))
	if fmt.Sprint(own) != fmt.Sprint(mirrored) {
		t.Errorf("keys %v, mirrored %v", own, mirrored)
	}
}

// collectKeys adds every object key path under v to keys (arrays as []).
func collectKeys(path string, v any, keys map[string]bool) {
	switch x := v.(type) {
	case map[string]any:
		for k, e := range x {
			keys[path+"."+k] = true
			collectKeys(path+"."+k, e, keys)
		}
	case []any:
		for _, e := range x {
			collectKeys(path+"[]", e, keys)
		}
	}
}

// The provider answer's overlap.overlaps (overlapPeers) reads each side's
// own 30d row too: its own sharedIps and the shares /v1/overlap serves.
// Without peers it keeps the pair's one row.
func TestTheProviderOverlapsReadEachSidesOwnRow(t *testing.T) {
	t.Parallel()
	slugOf, nameOf := map[int]string{1: "wide", 2: "narrow"}, map[string]string{"wide": "Net wide", "narrow": "Net narrow"}
	for _, first := range []int{1, 2} {
		c := sidesContext(first, true)
		served := byNetwork(OverlapFor(c, "residential", "30d"))
		for _, e := range c.Entries {
			got := overlapPeers(c.Snapshot, e.Snap["residential"], slugOf, nameOf)
			want := served[e.P.Slug].Peers[0]
			own := e.Snap["residential"].Window("30d").Overlap.Peers[0]
			if len(got) != 1 || got[0].Slug != want.Slug || got[0].SharedIps != own.SharedIps ||
				!near(got[0].ShareOfOurs, want.ShareOfOurs.F()) || !near(got[0].ShareOfTheirs, want.ShareOfTheirs.F()) {
				t.Errorf("first %d %s: overlaps %+v, /v1/overlap %+v", first, e.P.Slug, got, want)
			}
		}
	}
	c := sidesContext(1, false)
	got := overlapPeers(c.Snapshot, c.Entries[1].Snap["residential"], slugOf, nameOf)
	if len(got) != 1 || got[0].SharedIps != 640 || !near(got[0].ShareOfOurs, 640.0/1608) || !near(got[0].ShareOfTheirs, 0.64) {
		t.Errorf("mirrored narrow %+v", got)
	}
}

// A held network adds no pool and no pair to the market (HELD-POOL-1): beside
// a frozen "held" with a kept pool of 5000 that shares 300 IPs with wide,
// the market is the two measured networks' one, and market.networks counts
// them; the held row still serves its kept pool, with only its outages
// current.
func TestTheMarketCountsOnlyTheMeasuredNetworks(t *testing.T) {
	t.Parallel()
	c := sidesContext(1, true)
	from := "2026-12-07T11:05:00+00:00"
	hw := sidesWindow(5000, sidesPeer(1, 300, 5000, 1000))
	w := hw["30d"]
	w.Standing = &snap.WindowStanding{Status: snap.StandingFrozen, ValuesFrom: &from, PoolFrom: &from}
	hw["30d"] = w
	c.Entries = append(c.Entries, ovEntry("held", 3, hw))
	c.Snapshot.Overlap = append(c.Snapshot.Overlap, ovRow("30d", 3, 1, 300, 5000, 1000))
	ans := OverlapFor(c, "residential", "30d")
	if m := ans.Market; m.Networks != 2 || m.ObservedSumOfPools != 1402 || m.SumOfPools != 2804 || m.SharedIps != 1280 {
		t.Errorf("market %+v", m)
	}
	n := byNetwork(ans)
	if h := n["held"]; h.ObservedPoolIps != 5000 || len(h.Peers) != 1 || !slices.Equal(h.MeasurementState.CurrentFields, keptPoolFields) {
		t.Errorf("held row %+v", h)
	}
	if len(n["wide"].Peers) != 2 {
		t.Errorf("wide's peers %+v: its pair with the held network is served", n["wide"].Peers)
	}
}
