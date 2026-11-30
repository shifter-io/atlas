package build

import (
	"testing"
	"time"

	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
)

const capAsOf = "2026-11-30T18:00:00Z"

// cappedProduct is a product with 120 five-minute outages in its 7 days,
// one every 80 minutes (the newest starting 30 minutes before as-of, the
// oldest 6 days 15 hours back), of which its snapshot lists the newest 50,
// as the calculator caps them; each window's daily (hourly for 24h) series
// rows have downtime (uptime 0.99).
func cappedProduct(t *testing.T) (*model.Provider, *snap.Product) {
	t.Helper()
	end, ok := snap.ParseTime(capAsOf)
	if !ok {
		t.Fatal("as-of time")
	}
	all := make([]snap.Outage, 0, 120)
	for i := range 120 {
		start := end.Add(-time.Duration(i*80+30) * time.Minute)
		ended := start.Add(5 * time.Minute).Format(time.RFC3339)
		all = append(all, snap.Outage{Country: []string{"DE", "US", "FR", "PL"}[i%4], Source: "pulse",
			StartedAt: start.Format(time.RFC3339), EndedAt: &ended, DurationS: 300})
	}
	windows := map[string]snap.Window{}
	for _, r := range Ranges {
		w := snap.EmptyWindow()
		w.Period.End, w.Period.Hours = capAsOf, Num(r.Days*24)
		w.Uptime = &snap.Uptime{Countries: 4}
		step, count := 24*time.Hour, r.Days
		if r.Days == 1 {
			step, count = time.Hour, 24
		}
		newest := end.Add(-time.Nanosecond).Truncate(step)
		for k := count - 1; k >= 0; k-- {
			w.Series = append(w.Series, snap.SeriesRow{At: newest.Add(-time.Duration(k) * step).Format(time.RFC3339), Uptime: 0.99})
		}
		windows[r.ID] = w
	}
	sp := &snap.Product{ID: "net-res", Windows: windows, Outages: all[:outageListCap]}
	return &model.Provider{Incidents: outageIncidents(sp, snap.Ms(capAsOf), 4)}, sp
}

// A window whose 120 incidents the capped list holds 50 of counts the 50,
// says it is truncated without a total, and its bands reach back to the
// series' first point: the 50 outages', then one band of the downtime days
// older than the oldest listed outage, ending at its start (CAP-INCIDENTS-1).
func TestCappedOutagesBandTheWholeWindow(t *testing.T) {
	t.Parallel()
	p, sp := cappedProduct(t)
	if len(p.Incidents) != outageListCap {
		t.Fatalf("the list holds %d incidents, want the cap %d", len(p.Incidents), outageListCap)
	}
	oldestListed := float64(49*80+30) * 60
	for _, id := range []string{"7d", "30d"} {
		ws := windowStats(p, sp, id, nil)
		if ws.IncidentCount != outageListCap || !ws.IncidentsTruncated || ws.IncidentsTotal.OK() {
			t.Errorf("%s: incidentCount %v, truncated %v, total %v; want 50, true, null", id, ws.IncidentCount, ws.IncidentsTruncated, ws.IncidentsTotal)
		}
		windowSeconds := float64(ws.Range.Days) * daySeconds
		if len(ws.Bands) != outageListCap+1 {
			t.Fatalf("%s: %d bands, want the 50 outages' and one of the older downtime", id, len(ws.Bands))
		}
		older := ws.Bands[outageListCap]
		firstPoint := float64(ws.Range.Days-1)*daySeconds + 18*3600
		if !near(older.From, 1-firstPoint/windowSeconds) || !near(older.To, 1-oldestListed/windowSeconds) {
			t.Errorf("%s: older band %v..%v, want %v..%v", id, older.From, older.To, 1-firstPoint/windowSeconds, 1-oldestListed/windowSeconds)
		}
		if older.Country != nil || model.SV(older.Severity) != "major" {
			t.Errorf("%s: older band severity %v country %v, want major and none", id, model.SV(older.Severity), older.Country)
		}
	}
	// The 24h window lies inside what the list holds: whole, with its total.
	day := windowStats(p, sp, "24h", nil)
	if day.IncidentsTruncated || day.IncidentsTotal != day.IncidentCount || day.IncidentCount != 18 || len(day.Bands) != 18 {
		t.Errorf("24h: truncated %v, total %v, count %v, %d bands; want false, 18, 18, 18", day.IncidentsTruncated, day.IncidentsTotal, day.IncidentCount, len(day.Bands))
	}
}

// A list under its cap holds every outage: never truncated, the total is
// the count, and no series band is added.
func TestUncappedOutagesKeepTheirTotal(t *testing.T) {
	t.Parallel()
	p, sp := cappedProduct(t)
	sp.Outages = sp.Outages[:outageListCap-1]
	p.Incidents = outageIncidents(sp, snap.Ms(capAsOf), 4)
	ws := windowStats(p, sp, "7d", nil)
	if ws.IncidentsTruncated || ws.IncidentsTotal != 49 || ws.IncidentCount != 49 || len(ws.Bands) != 49 {
		t.Errorf("truncated %v, total %v, count %v, %d bands; want false, 49, 49, 49", ws.IncidentsTruncated, ws.IncidentsTotal, ws.IncidentCount, len(ws.Bands))
	}
	published := windowStats(&model.Provider{}, nil, "7d", nil)
	if published.IncidentsTruncated || published.IncidentsTotal != published.IncidentCount {
		t.Errorf("a published network's total %v, count %v", published.IncidentsTotal, published.IncidentCount)
	}
}

// seriesBands merges adjacent downtime buckets, skips buckets without
// downtime or without a value, and clips to the window and to the listed
// part.
func TestSeriesBandsMergeAndClip(t *testing.T) {
	t.Parallel()
	age := func(at string) Num { return Num((snap.Ms(capAsOf) - snap.Ms(at)) / 60000) }
	rows := []snap.SeriesRow{{At: "2026-11-24T00:00:00Z", Uptime: 0.9}, {At: "2026-11-25T00:00:00Z", Uptime: 0.5},
		{At: "2026-11-26T00:00:00Z", Uptime: 1}, {At: "2026-11-27T00:00:00Z", Uptime: nan},
		{At: "2026-11-28T00:00:00Z", Uptime: 0.9}, {At: "2026-11-29T00:00:00Z", Uptime: 0.9}, {At: "2026-11-30T00:00:00Z", Uptime: 0.9}}
	week := 7 * daySeconds
	// The list holds the last 36 hours (from 29 Nov 06:00).
	bands := seriesBands(rows, age, daySeconds, week, 36*3600)
	day := func(at string) float64 { return 1 - age(at).F()*60/week }
	want := [][2]float64{{day("2026-11-24T00:00:00Z"), day("2026-11-26T00:00:00Z")}, {day("2026-11-28T00:00:00Z"), 1 - 36*3600/week}}
	if len(bands) != len(want) {
		t.Fatalf("bands %+v, want %v", bands, want)
	}
	for i, w := range want {
		if !near(bands[i].From, w[0]) || !near(bands[i].To, w[1]) {
			t.Errorf("band %d %v..%v, want %v..%v", i, bands[i].From, bands[i].To, w[0], w[1])
		}
	}
}

// A truncated window's null incidentsTotal reads not_published; the window
// of an older snapshot without outages keeps the availability reason.
func TestTruncatedTotalReason(t *testing.T) {
	t.Parallel()
	evidence := func(string) string { return NANoEvidence }
	truncated := &RangeStats{WindowStats: &WindowStats{IncidentsTruncated: true, IncidentsTotal: nan}}
	if got := truncated.altCode(evidence)("incidentsTotal"); got != NANotPublished {
		t.Errorf("truncated total reason %q, want %q", got, NANotPublished)
	}
	if got := (&RangeStats{WindowStats: &WindowStats{IncidentsTotal: nan}}).altCode(evidence)("incidentsTotal"); got != NANoEvidence {
		t.Errorf("v1 total reason %q, want %q", got, NANoEvidence)
	}
	if !evidenceFigures["incidentsTotal"] {
		t.Error("incidentsTotal should read no_evidence without outages")
	}
}
