package build

import (
	"testing"
	"time"

	"github.com/shifter-io/atlas/api/internal/jsnum"
	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
)

// API-HELD-CHART-1 (#1453): the pool is a current field of a held range
// (FREEZE-HELD-2), so a held 7d window's chart serves the current window's
// pool: one value per UTC day, the 30d chart's and days[]'s, null for a day
// without data.

// heldWeekProduct is sevenDayProduct's held 7d window (values from heldEnd,
// 20 to 26 Nov, the last two days 0) beside a current 30d window ending at
// chartAsOf: one row per UTC day from 1 to 30 Nov, 25 and 26 Nov without
// requests or IPs (null), every other day 1000 + its day of the month
// measured IPs, on a breakdown scale of 1.5.
func heldWeekProduct() *snap.Product {
	sp := sevenDayProduct(heldEnd, snap.StandingFrozen)
	month := snap.EmptyWindow()
	month.Period = snap.Period{Start: chartAsOf.AddDate(0, 0, -30).Format(time.RFC3339), End: chartAsOf.Format(time.RFC3339), Hours: 720}
	month.Metrics.Completed = 2800
	month.Estimated = &snap.Estimated{BreakdownScale: 1.5}
	month.Estimated.UniqueIps.Value = jsnum.NaN
	for d := 1; d <= 30; d++ {
		completed, ips := Num(100), Num(1000+d)
		if d == 25 || d == 26 {
			completed, ips = 0, nan
		}
		month.Series = append(month.Series, snap.SeriesRow{At: time.Date(2026, 11, d, 0, 0, 0, 0, time.UTC).Format(time.RFC3339),
			Completed: completed, Successes: completed, SuccessRate: 1, UniqueIps: ips, Uptime: 1})
	}
	sp.Windows["30d"] = month
	return sp
}

// poolByDay is a chart's pool points keyed by their UTC day.
func poolByDay(c *ChartAnswer) map[string]Num {
	out := map[string]Num{}
	for _, p := range c.Pool {
		at := chartAsOf.Add(-time.Duration(p.T.F()) * time.Minute)
		out[at.Format(time.DateOnly)] = p.V
	}
	return out
}

func TestAHeldRangesPoolChartIsTheCurrentWindows(t *testing.T) {
	t.Parallel()
	sp := heldWeekProduct()
	week := chartOf(sp)
	ws := windowStats(&model.Provider{}, sp, "30d", nil)
	month := poolByDay(networkChart(snap.JSISO(chartAsOf), "net", "residential", "30d", ws))
	byDay := map[string]Num{}
	for _, d := range days([]*snap.Product{sp}) {
		byDay[d.Day] = d.UniqueIps
	}
	got := poolByDay(week)
	if len(week.Pool) != 7 || len(got) != 7 {
		t.Fatalf("7d pool %+v, want 7 days", week.Pool)
	}
	for d := 24; d <= 30; d++ {
		day := time.Date(2026, 11, d, 0, 0, 0, 0, time.UTC).Format(time.DateOnly)
		v, ok := got[day]
		if !ok {
			t.Errorf("%s: no point", day)
			continue
		}
		if d == 25 || d == 26 {
			if v.OK() {
				t.Errorf("%s: %v, want null for a day without data", day, v)
			}
			continue
		}
		want := Num(jsnum.Round(float64(1000+d) * 1.5))
		if v != want || month[day] != want || byDay[day] != want {
			t.Errorf("%s: 7d %v, 30d %v, days[] %v, want %v", day, v, month[day], byDay[day], want)
		}
	}
	// Today's point is unfinished; the other series stay the held copy's.
	if !week.PoolPartialLast || week.PartialLast {
		t.Errorf("poolPartialLast %v, partialLast %v", week.PoolPartialLast, week.PartialLast)
	}
	newest := chartAsOf.Add(-time.Duration(week.Success[len(week.Success)-1].T.F()) * time.Minute)
	if len(week.Success) != 7 || newest.Format(time.DateOnly) != "2026-11-26" {
		t.Errorf("success points off the held copy's days: newest %s", newest)
	}
}

// A held 30d window has no current series to take: its pool stays its own,
// as days[] (both read the same rows).
func TestAHeld30dWindowKeepsItsOwnPool(t *testing.T) {
	t.Parallel()
	sp := heldWeekProduct()
	month := sp.Windows["30d"]
	month.Standing = &snap.WindowStanding{Status: snap.StandingFrozen}
	sp.Windows["30d"] = month
	ws := windowStats(&model.Provider{}, sp, "7d", nil)
	if len(ws.Pool) != 7 || ws.Pool[6].V != 0 {
		t.Errorf("7d pool %+v, want the held copy's", ws.Pool)
	}
}

// A held 24h window keeps its own hourly pool: the current 30d window has
// no hours.
func TestAHeld24hWindowKeepsItsOwnPool(t *testing.T) {
	t.Parallel()
	sp := heldWeekProduct()
	sp.Windows["24h"] = sp.Windows["7d"]
	ws := windowStats(&model.Provider{}, sp, "24h", nil)
	if len(ws.Pool) != 7 || ws.Pool[6].V != 0 || ws.Pool[4].V != 3000 {
		t.Errorf("24h pool %+v, want the held window's own rows", ws.Pool)
	}
}

// A current 30d window ending at UTC midnight gives the 7 days before it:
// a row starting at the end itself is not in the range.
func TestCurrentPoolEndsBeforeTheWindowsEnd(t *testing.T) {
	t.Parallel()
	cur := heldWeekProduct().Windows["30d"]
	cur.Period.End = time.Date(2026, 11, 30, 0, 0, 0, 0, time.UTC).Format(time.RFC3339)
	pts := currentPool(cur, 7, func(string) Num { return 0 })
	if len(pts) != 7 || pts[0].V != Num(jsnum.Round(1023*1.5)) {
		t.Errorf("points %+v, want 23 to 29 Nov", pts)
	}
}
