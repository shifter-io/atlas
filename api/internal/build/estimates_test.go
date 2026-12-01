package build

import (
	"encoding/json"
	"testing"

	"github.com/shifter-io/atlas/api/internal/jsnum"
	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
)

// estimateProduct is a product group whose 24h and 30d windows have the hour
// formula's figures (window 250.5; scale 2.5 in 24h, null in 30d; two
// released hours on the last day), whose "14d" window has them with scale 2
// and whose 7d window has none.
const estimateProduct = `{"id":"1:x","provider":"x","kind":"residential","windows":{
"24h":{"metrics":{"completed":10},"period":{"start":"2026-09-25T14:25:00+00:00","end":"2026-09-26T14:25:00+00:00","hours":24},
 "pool":{"unique_ips":100,"countries_breakdown":[{"country_code":"US","ips":61}],"geo":[{"ips":3}],"asns_breakdown":[{"asn":1,"ips":null}],"daily":{"unique_ips":10,"days":1}},
 "breakdowns":{"country":[{"country_code":"US","ips":61}],"city":[{"city":"A","ips":1}]},
 "series":[{"at":"2026-09-25T14:25:00+00:00","completed":5,"unique_ips":7},{"at":"2026-09-25T14:30:00+00:00","completed":5}],
 "estimated":{"estimated":true,"unique_ips":{"value":250.5,"estimated":true},"breakdown_scale":2.5,
  "series":[{"start":"2026-09-26 13:00:00+00:00","unique_ips":20.5},{"start":"2026-09-26T12:00:00+00:00","unique_ips":10.2},{"start":"bad","unique_ips":1}]}},
"30d":{"metrics":{"completed":10},"period":{"start":"2026-08-27T14:25:00+00:00","end":"2026-09-26T14:25:00+00:00","hours":720},
 "pool":{"unique_ips":100},
 "series":[{"at":"2026-09-24T14:25:00+00:00","unique_ips":40},{"at":"2026-09-25T14:25:00+00:00","unique_ips":50},{"at":"bad","unique_ips":9}],
 "estimated":{"unique_ips":{"value":250.5},"breakdown_scale":null,
  "series":[{"start":"2026-09-26T12:00:00+00:00","unique_ips":10.2},{"start":"2026-09-26T13:00:00+00:00","unique_ips":20.5}]}},
"14d":{"metrics":{"completed":10},"pool":{"unique_ips":100,"daily":null},"series":[{"at":"2026-09-25T14:25:00+00:00","unique_ips":7.25},{"at":"2026-09-26T14:25:00+00:00"}],
 "estimated":{"unique_ips":{"value":200},"breakdown_scale":2,"series":[]}},
"7d":{"metrics":{"completed":10},"pool":{"unique_ips":100},"series":[{"at":"2026-09-25T14:25:00+00:00","unique_ips":50}]}}}`

func decodeProduct(t *testing.T, body string) *snap.Product {
	t.Helper()
	var p snap.Product
	if err := json.Unmarshal([]byte(body), &p); err != nil {
		t.Fatal(err)
	}
	return &p
}

func TestTheMappingTakesTheFormulasFigures(t *testing.T) {
	t.Parallel()
	p := decodeProduct(t, estimateProduct)
	day, month, week := p.Window("24h"), p.Window("30d"), p.Window("7d")
	if ipsOf(day) != 251 || ipsOf(week) != 100 {
		t.Errorf("ipsOf: %v with figures, %v without", ipsOf(day), ipsOf(week))
	}
	// Half up, a null row and a window without a scale stay measured.
	if scaledIps(day, 61) != 153 || scaledIps(day, 3) != 8 || scaledIps(day, jsnum.NaN).OK() || scaledIps(month, 61) != 61 || scaledIps(week, 61) != 61 {
		t.Error("scaledIps")
	}
	month.Estimated.UniqueIps.Value = jsnum.NaN
	if ipsOf(month) != 100 {
		t.Error("a window figure of null keeps the measured IPs")
	}
	age := func(at string) Num { return Num(len(at)) }
	// 24h: one point per released hour, oldest first; the unparseable one is dropped.
	pts := ipPoints(day, day, "24h", day.Series, age)
	if len(pts) != 2 || pts[0].V != 10 || pts[1].V != 21 || pts[0].T != Num(len("2026-09-26T12:00:00+00:00")) {
		t.Errorf("24h points %+v", pts)
	}
	// A daily row is its measured IPs scaled half up like a place row, never
	// the released hours of its day added up (review B1: those would give 31
	// on the second day); a window without a scale stays measured.
	fortnight := p.Window("14d")
	pts = ipPoints(fortnight, fortnight, "14d", fortnight.Series, age)
	if len(pts) != 2 || pts[0].V != 15 || pts[1].V.OK() {
		t.Errorf("14d points %+v", pts)
	}
	pts = ipPoints(day, day, "7d", day.Series, age)
	if len(pts) != 2 || pts[0].V != 18 || pts[1].V.OK() {
		t.Errorf("daily points of a scaled window %+v", pts)
	}
	pts = ipPoints(month, month, "30d", month.Series, age)
	if len(pts) != 3 || pts[0].V != 40 || pts[1].V != 50 || pts[2].V != 9 {
		t.Errorf("30d points %+v", pts)
	}
	if pts := ipPoints(week, week, "24h", week.Series, age); len(pts) != 1 || pts[0].V != 50 {
		t.Errorf("24h without figures %+v", pts)
	}
	if pts := ipPoints(week, week, "7d", week.Series, age); len(pts) != 1 || pts[0].V != 50 {
		t.Errorf("7d without figures %+v", pts)
	}
}

// A window with no run has no IP figure, measured or estimated: the formula's
// figures never fill it (NO-RUN-WINDOW-1).
func TestAWindowWithoutARunHasNoIPFigure(t *testing.T) {
	t.Parallel()
	p := decodeProduct(t, estimateProduct)
	age := func(at string) Num { return Num(len(at)) }
	for _, completed := range []Num{0, jsnum.NaN} {
		day, week := p.Window("24h"), p.Window("7d")
		day.Metrics.Completed, week.Metrics.Completed = completed, completed
		if ipsOf(day).OK() || ipsOf(week).OK() || breakdownScale(day).OK() || hoursOf(day) != nil {
			t.Errorf("%v: ips %v %v, scale %v, hours %v", completed, ipsOf(day), ipsOf(week), breakdownScale(day), hoursOf(day))
		}
		if scaledIps(day, 61) != 61 {
			t.Errorf("%v: row %v", completed, scaledIps(day, 61))
		}
		if pts := ipPoints(day, day, "24h", day.Series, age); len(pts) != 0 {
			t.Errorf("%v: 24h points %+v", completed, pts)
		}
		if pts := ipPoints(week, week, "7d", week.Series, age); len(pts) != 0 {
			t.Errorf("%v: 7d points %+v", completed, pts)
		}
	}
}

// dayScaleProduct has a 7d and a 30d window over the same two measured UTC
// days (40 and 50 IPs) and different breakdown scales: 30d 300 ÷ 100 = 3,
// 7d 200 ÷ 80 = 2.5 (each window's estimated over its measured unique IPs).
// The 7d window's buckets are UTC days too; the window itself ends at the
// as-of, mid-day.
const dayScaleProduct = `{"id":"1:x","provider":"x","kind":"residential","windows":{
"30d":{"metrics":{"completed":10},"period":{"start":"2026-10-31T18:10:00+00:00","end":"2026-11-30T18:10:00+00:00","hours":720},
 "pool":{"unique_ips":100},
 "series":[{"at":"2026-11-23T00:00:00+00:00","completed":5,"unique_ips":30},{"at":"2026-11-24T00:00:00+00:00","completed":5,"unique_ips":40},{"at":"2026-11-25T00:00:00+00:00","completed":5,"unique_ips":50}],
 "estimated":{"unique_ips":{"value":300},"breakdown_scale":3,"series":[]}},
"7d":{"metrics":{"completed":10},"period":{"start":"2026-11-23T18:10:00+00:00","end":"2026-11-30T18:10:00+00:00","hours":168},
 "pool":{"unique_ips":80},
 "series":[{"at":"2026-11-24T00:00:00+00:00","completed":5,"unique_ips":40},{"at":"2026-11-25T00:00:00+00:00","completed":5,"unique_ips":50}],
 "estimated":{"unique_ips":{"value":200},"breakdown_scale":2.5,"series":[]}}}}`

// A UTC day has one IP count in every range's chart: its measured IPs times
// the 30d window's scale, not the 7d window's own (CHART-DAYS-1, #1441: the
// 7d chart was 2.5 ÷ 3 of the 30d one for the same days). The 7d window's
// headline stays its own figure.
func TestADayHasOneIPCountInEveryRange(t *testing.T) {
	t.Parallel()
	p := decodeProduct(t, dayScaleProduct)
	week := windowStats(&model.Provider{}, p, "7d", nil)
	month := windowStats(&model.Provider{}, p, "30d", nil)
	want := []Num{120, 150}
	if len(week.Pool) != 2 || week.Pool[0].V != want[0] || week.Pool[1].V != want[1] {
		t.Errorf("7d pool %+v, want %v", week.Pool, want)
	}
	if len(month.Pool) != 3 || month.Pool[1].V != want[0] || month.Pool[2].V != want[1] || month.Pool[0].V != 90 {
		t.Errorf("30d pool %+v", month.Pool)
	}
	// The same day is the same minute before the as-of in both charts.
	if week.Pool[0].T != month.Pool[1].T {
		t.Errorf("7d day at %v, 30d at %v", week.Pool[0].T, month.Pool[1].T)
	}
	if week.UniqueIps != 200 || month.UniqueIps != 300 {
		t.Errorf("window figures %v %v", week.UniqueIps, month.UniqueIps)
	}
}

// The 7d changelog pool entry counts its days on the chart's scale, the 30d
// window's (review of #1458): day 25 Nov is 50 × 3, not 50 × 2.5.
func TestThe7dPoolEntryCountsDaysLikeItsChart(t *testing.T) {
	t.Parallel()
	p := decodeProduct(t, dayScaleProduct)
	week := p.Window("7d")
	slots := countedDays(week, dayWindow(p, week))
	if len(slots) != 1 || slots[0].ips != 150 {
		t.Errorf("7d counted days %+v, want one of 150 IPs", slots)
	}
}

// A held (frozen) window's changelog days keep its own window's scale, as
// before CHART-DAYS-1: its series are kept from before the stop. Its chart's
// pool is the current 30d window's days (API-HELD-CHART-1, #1453).
func TestAHeldWindowsDaysKeepItsOwnScale(t *testing.T) {
	t.Parallel()
	p := decodeProduct(t, dayScaleProduct)
	week := p.Windows["7d"]
	week.Standing = &snap.WindowStanding{Status: snap.StandingFrozen}
	p.Windows["7d"] = week
	ws := windowStats(&model.Provider{}, p, "7d", nil)
	if len(ws.Pool) != 2 || ws.Pool[0].V != 120 || ws.Pool[1].V != 150 {
		t.Errorf("held 7d pool %+v, want the 30d chart's [120 150]", ws.Pool)
	}
	if slots := countedDays(week, dayWindow(p, week)); len(slots) != 1 || slots[0].ips != 125 {
		t.Errorf("held 7d counted days %+v", slots)
	}
}
