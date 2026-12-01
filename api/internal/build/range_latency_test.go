package build

import (
	"testing"

	"github.com/shifter-io/atlas/api/internal/testscale"
)

// A network answer serves one latencyP50 per range (API-LATENCY-NAME-1):
// ranges.<r> carries the network's headline latency, its stats.<r> one (the
// latency target's), never its product group's own window latency.
func TestARangeServesTheNetworksHeadlineLatency(t *testing.T) {
	t.Parallel()
	lat := func(p50, p90, p99 float64) map[string]any {
		return map[string]any{"p50": p50, "p90": p90, "p95": p90, "p99": p99}
	}
	pg := shapePages(t, testscale.Shape{Networks: 2, Countries: 1, Exits: 3, Tail: 5}, func(doc map[string]any) {
		for _, r := range Ranges {
			editWindow(doc, "net00", r.ID, func(w map[string]any) {
				w["metrics"].(map[string]any)["latency_ms"] = lat(355, 900, 2000)
				http := w["targets"].(map[string]any)["generic_http"].(map[string]any)
				http["metrics"].(map[string]any)["latency_ms"] = lat(337, 800, 1900)
			})
		}
	})
	ans := pg.Network["net00/residential"]
	if ans == nil {
		t.Fatal("no net00 answer")
	}
	for _, r := range Ranges {
		got, s := ans.Ranges[r.ID], ans.Stats[r.ID]
		if s == nil || s.LatencyP50 != 337 || s.LatencyP90 != 800 || s.LatencyP99 != 1900 {
			t.Fatalf("%s: stats %+v", r.ID, s)
		}
		if got.LatencyP50 != s.LatencyP50 || got.LatencyP90 != s.LatencyP90 || got.LatencyP99 != s.LatencyP99 {
			t.Errorf("%s: ranges latency %v/%v/%v, stats %v/%v/%v", r.ID, got.LatencyP50, got.LatencyP90, got.LatencyP99,
				s.LatencyP50, s.LatencyP90, s.LatencyP99)
		}
	}
	// The all-networks answer keeps the every-group fleet latency.
	all := pg.Network[AllNetworks+"/"+AllNetworks]
	if all == nil || !all.Ranges["30d"].LatencyP50.OK() || all.Ranges["30d"].LatencyP50 == 337 {
		t.Fatalf("all networks %+v", all)
	}
}
