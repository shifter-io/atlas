package build

import (
	"encoding/json"
	"testing"
	"time"

	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
)

// CHART-HELD-1: a held window's chart points are drawn on the days they
// were measured, not moved forward by the freeze age.

// chartAsOf is the build's as-of time (the chart answer's generatedAt);
// heldEnd the cutoff of the build a held window's values are from, 4 days and
// 2 hours before.
var (
	chartAsOf = time.Date(2026, 11, 30, 18, 10, 0, 0, time.UTC)
	heldEnd   = time.Date(2026, 11, 26, 16, 10, 0, 0, time.UTC)
)

// sevenDayProduct is a product whose 7d window ends at end, with one daily
// series row on each of the 7 UTC days ending on end's day (the last two
// without requests, as a network that stopped), its standing status.
func sevenDayProduct(end time.Time, status string) *snap.Product {
	w := snap.EmptyWindow()
	w.Period = snap.Period{Start: end.Add(-7 * 24 * time.Hour).Format(time.RFC3339), End: end.Format(time.RFC3339), Hours: 168}
	w.Metrics.Completed = 500
	from := end.Format(time.RFC3339)
	w.Standing = &snap.WindowStanding{Status: status, ValuesFrom: &from}
	day := time.Date(end.Year(), end.Month(), end.Day(), 0, 0, 0, 0, time.UTC)
	for d := 6; d >= 0; d-- {
		completed, ips := Num(100), Num(3000)
		if d < 2 {
			completed, ips = 0, 0
		}
		load := snap.Latency{P50: 900, P90: 1700, P99: 5000}
		w.Series = append(w.Series, snap.SeriesRow{At: day.AddDate(0, 0, -d).Format(time.RFC3339), Completed: completed,
			Successes: completed, SuccessRate: 1, UniqueIps: ips, Uptime: 1, LatencyMs: snap.Latency{P50: 800, P90: 1600, P99: 4000},
			LatencyUnderLoadMs: &load})
	}
	return &snap.Product{Windows: map[string]snap.Window{"7d": w}}
}

// chartOf is the chart answer of sp's 7d window.
func chartOf(sp *snap.Product) *ChartAnswer {
	ws := windowStats(&model.Provider{}, sp, "7d", nil)
	return networkChart(snap.JSISO(chartAsOf), "net", "residential", "7d", ws)
}

// chartTimes is each series' points as times (t minutes before chartAsOf).
func chartTimes(c *ChartAnswer) map[string][]time.Time {
	at := func(t Num) time.Time { return chartAsOf.Add(-time.Duration(t.F()) * time.Minute) }
	out := map[string][]time.Time{}
	for _, p := range c.Success {
		out["success"] = append(out["success"], at(p.T))
	}
	for _, p := range c.Availability {
		out["availability"] = append(out["availability"], at(p.T))
	}
	for _, p := range c.Pool {
		out["pool"] = append(out["pool"], at(p.T))
	}
	for _, p := range c.Latency {
		out["latency"] = append(out["latency"], at(p.T))
	}
	for _, p := range c.LatencyUnderLoad {
		out["latencyUnderLoad"] = append(out["latencyUnderLoad"], at(p.T))
	}
	return out
}

func TestAHeldWindowsChartIsDrawnOnTheDaysItCovers(t *testing.T) {
	t.Parallel()
	c := chartOf(sevenDayProduct(heldEnd, snap.StandingFrozen))
	series := chartTimes(c)
	if len(series) != 5 {
		t.Fatalf("series %v", series)
	}
	for name, times := range series {
		if len(times) != 7 {
			t.Fatalf("%s: %d points", name, len(times))
		}
		for i, got := range times {
			if want := time.Date(2026, 11, 20+i, 0, 0, 0, 0, time.UTC); !got.Equal(want) {
				t.Errorf("%s[%d] at %s, want %s", name, i, got, want)
			}
		}
		if last := times[len(times)-1]; last.After(heldEnd) {
			t.Errorf("%s: a point at %s, after the held values (%s)", name, last, heldEnd)
		}
	}
	// Without a current 30d window the pool keeps its held values
	// (chart_held_pool_test.go has one).
	if c.Pool[6].V != 0 || c.Pool[4].V != 3000 {
		t.Errorf("the pool keeps its held values: %+v", c.Pool)
	}
	// 26 Nov was the as-of day of the held build, not of this one.
	if c.PartialLast || c.PoolPartialLast {
		t.Errorf("partialLast %v, poolPartialLast %v on a day long over", c.PartialLast, c.PoolPartialLast)
	}
}

func TestAMeasuredWindowsChartIsUnchanged(t *testing.T) {
	t.Parallel()
	sp := sevenDayProduct(chartAsOf, snap.StandingMeasured)
	ws := windowStats(&model.Provider{}, sp, "7d", nil)
	got, err := json.Marshal(chartOf(sp))
	if err != nil {
		t.Fatal(err)
	}
	// The chart answer as built before CHART-HELD-1: the window's own series.
	want, err := json.Marshal(&ChartAnswer{GeneratedAt: snap.JSISO(chartAsOf), Network: "net", Kind: "residential", Range: "7d",
		Success: chartPoints(ws.Success), Availability: ws.Availability, Latency: ws.Latency, Pool: ws.Pool, Bands: ws.Bands,
		LatencyUnderLoad: ws.UnderLoad, PartialFirst: ws.partial.first, PartialLast: ws.partial.last,
		PoolPartialFirst: ws.poolPartial.first, PoolPartialLast: ws.poolPartial.last})
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != string(want) {
		t.Errorf("measured chart changed:\n%s\nwant\n%s", got, want)
	}
	if !ws.partial.last {
		t.Error("today's point of a measured window is partial")
	}
}

func TestAHeldWindowKeepsItsOwnSeries(t *testing.T) {
	t.Parallel()
	ws := windowStats(&model.Provider{}, sevenDayProduct(heldEnd, snap.StandingFrozen), "7d", nil)
	before := ws.Pool[0].T
	networkChart(snap.JSISO(chartAsOf), "net", "residential", "7d", ws)
	if ws.Pool[0].T != before || ws.Success[0].T != before {
		t.Errorf("the window's series moved: %v, want %v", ws.Pool[0].T, before)
	}
}

func TestChartShiftNeedsBothTimes(t *testing.T) {
	t.Parallel()
	held := &WindowStats{held: true, heldEnd: float64(heldEnd.UnixMilli())}
	if got := chartShift(held, snap.JSISO(chartAsOf)); got != 5880 {
		t.Errorf("4 days 2 hours: %v minutes", got)
	}
	for name, c := range map[string]struct {
		ws    *WindowStats
		asOf  string
		shift float64
	}{
		"measured":         {&WindowStats{heldEnd: float64(heldEnd.UnixMilli())}, snap.JSISO(chartAsOf), 0},
		"no as-of":         {held, "", 0},
		"no held end":      {&WindowStats{held: true, heldEnd: nan.F()}, snap.JSISO(chartAsOf), 0},
		"held at the time": {&WindowStats{held: true, heldEnd: float64(chartAsOf.UnixMilli())}, snap.JSISO(chartAsOf), 0},
	} {
		if got := chartShift(c.ws, c.asOf); got != c.shift {
			t.Errorf("%s: %v", name, got)
		}
	}
}
