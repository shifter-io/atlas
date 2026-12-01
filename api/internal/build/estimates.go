package build

import (
	"sort"
	"time"

	"github.com/shifter-io/atlas/api/internal/jsnum"
	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
)

// A daily group's window whose tests have released hours carries the hour
// formula's figures beside its measured ones (snap.Estimated, atlas
// estimates/window.py). Every IP count the API derives from such a window
// comes from them, as a plain whole number with no extra flag, label or
// field (contract K8):
//
//   - the window's unique IPs (totals, tiles, ranks, provider pool 24h/30d)
//     are the formula's window figure;
//   - a place-list or breakdown row's IPs (country, region, city, ASN,
//     city x ASN, the pool's geo, country and ASN lists) are its measured IPs
//     times the window's breakdown scale, rounded half up;
//   - the 24h IP chart has one point per released hour, and a daily (7d, 30d)
//     chart point is the measured day's IPs times the breakdown scale,
//     rounded half up, like a place row (owner decision on review B1).
//
// Requests, success, latency, uptime, outages and overlap stay measured, and a
// window without the figures (census-pulse groups, no released hour) keeps
// its measured IPs. A window with no run of its group has no IP figure at all
// (NO-RUN-WINDOW-1): its unique IPs are null and it has no estimate, so the
// hour formula never fills a window without a test. This file is the only
// place the mapping lives.

// ranIn reports whether window w holds a run of its group: a completed
// request (the requests every answer shows for the window).
func ranIn(w snap.Window) bool { return w.Metrics.Completed.OK() && w.Metrics.Completed > 0 }

// estimateOf is window w's hour-formula figures, nil when it has none or no
// run.
func estimateOf(w snap.Window) *snap.Estimated {
	if !ranIn(w) {
		return nil
	}
	return w.Estimated
}

// ipsOf is a window's unique IPs (NaN with no run).
func ipsOf(w snap.Window) Num {
	if !ranIn(w) {
		return nan
	}
	if est := estimatedIps(w); est.OK() {
		return est
	}
	return w.Pool.UniqueIps
}

// estimatedIps is window w's unique IPs by the hour formula, NaN when it has
// no figure or no run.
func estimatedIps(w snap.Window) Num {
	if e := estimateOf(w); e != nil && e.UniqueIps.Value.OK() {
		return Num(jsnum.Round(e.UniqueIps.Value.F()))
	}
	return nan
}

// scaledIps is the IPs of a place-list or breakdown row of window w whose
// measured IPs are ips.
func scaledIps(w snap.Window, ips Num) Num { return scaleBy(breakdownScale(w), ips) }

// breakdownScale is window w's breakdown scale, NaN when it has none.
func breakdownScale(w snap.Window) Num {
	if e := estimateOf(w); e != nil {
		return e.BreakdownScale
	}
	return nan
}

// scaleBy is a row's IPs ips under a window's breakdown scale (NaN: none).
func scaleBy(scale, ips Num) Num {
	if scale.OK() && ips.OK() {
		return Num(jsnum.Round(ips.F() * scale.F()))
	}
	return ips
}

// scaledShare is a row's share of window w's unique IPs, both as served.
func scaledShare(w snap.Window, ips Num) Num { return scaledIps(w, ips) / ipsOf(w) }

// releasedHour is one released hour of a window's figures.
type releasedHour struct {
	stamp string
	at    time.Time
	ips   float64
}

// hoursOf is the window's released hours, oldest first (nil without figures
// or run; an hour whose start does not parse is left out).
func hoursOf(w snap.Window) []releasedHour {
	e := estimateOf(w)
	if e == nil {
		return nil
	}
	out := make([]releasedHour, 0, len(e.Series))
	for _, h := range e.Series {
		if at, ok := snap.ParseTime(h.Start); ok && h.UniqueIps.OK() {
			out = append(out, releasedHour{stamp: h.Start, at: at, ips: h.UniqueIps.F()})
		}
	}
	sort.SliceStable(out, func(i, j int) bool { return out[i].at.Before(out[j].at) })
	return out
}

// dayIps is the IPs of a daily series row: its measured IPs scaled like a
// place row's by the breakdown scale of window days. A UTC day's chart point
// takes the product's 30d window's scale in every range (CHART-DAYS-1, #1441):
// each window's scale is its own estimated ÷ measured unique IPs, so the 7d
// window's scaled the same measured day by a different factor (about 0.89 of
// the 30d chart's for one network).
func dayIps(days snap.Window, r snap.SeriesRow) Num { return scaledIps(days, r.UniqueIps) }

// dayWindow is the window whose breakdown scale window w's daily IP points
// take (dayIps): the product's 30d window, or w itself while w is held
// (frozen or stopped: its series are kept from before the stop, its
// estimate is the current build's; its chart's pool is currentPool's).
func dayWindow(sp *snap.Product, w snap.Window) snap.Window {
	if w.Held() {
		return w
	}
	return sp.Window("30d")
}

// poolPoints is window w's pool chart (ipPoints; age gives a point's T on
// w's time base). The pool is a current field of a held range
// (FREEZE-HELD-2), so a held 7d window's daily points are currentPool's
// (API-HELD-CHART-1, #1453).
func poolPoints(sp *snap.Product, w snap.Window, rangeID string, days int, age func(string) Num) []model.SeriesPoint {
	if cur := sp.Window("30d"); w.Held() && rangeID != "24h" && !cur.Held() && ranIn(cur) {
		return currentPool(cur, days, age)
	}
	return ipPoints(w, dayWindow(sp, w), rangeID, w.Series, age)
}

// currentPool is the pool points of the range's days (the rows from days
// days before the window's end, the 7d window's start, up to that end) from
// the product's current 30d window
// cur, so each UTC day's value is the 30d chart's and days[]'s: a day
// without data is null there too, not the held copy's 0. A held 30d window
// has no current series and keeps its own (days[] reads the same).
func currentPool(cur snap.Window, days int, age func(string) Num) []model.SeriesPoint {
	end := snap.Ms(cur.Period.End)
	from := end - float64(days)*dayMs
	rows := []snap.SeriesRow{}
	for _, r := range cur.Series {
		if at := snap.Ms(r.At); at >= from && at < end {
			rows = append(rows, r)
		}
	}
	return ipPoints(cur, cur, "30d", rows, age)
}

// ipPoints is window w's IP chart over its series rows (age gives a point's
// T from a stamp): in the 24h range one point per released hour when the
// window has them, else one point per row, a daily row's IPs by dayIps under
// window days (the product's 30d window). A window with no run has no point.
func ipPoints(w, days snap.Window, rangeID string, rows []snap.SeriesRow, age func(string) Num) []model.SeriesPoint {
	out := []model.SeriesPoint{}
	if !ranIn(w) {
		return out
	}
	if rangeID == "24h" {
		if hours := hoursOf(w); len(hours) > 0 {
			for _, h := range hours {
				out = append(out, model.SeriesPoint{T: age(h.stamp), V: Num(jsnum.Round(h.ips))})
			}
			return out
		}
		for _, r := range rows {
			out = append(out, model.SeriesPoint{T: age(r.At), V: r.UniqueIps})
		}
		return out
	}
	for _, r := range rows {
		out = append(out, model.SeriesPoint{T: age(r.At), V: dayIps(days, r)})
	}
	return out
}
