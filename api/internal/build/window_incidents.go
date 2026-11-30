package build

import (
	"math"

	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
)

// outageListCap is the length of a snapshot's capped outages list: the
// newest 50 overlapping the 30d window (the calculator's outage_list). A list
// that long may leave older outages out (CAP-INCIDENTS-1).
const outageListCap = 50

// listedSince is how far back, in seconds before the as-of time, a product's
// outages list holds every outage: the oldest listed start when the list is
// at its cap, else forever (+Inf).
func listedSince(incidents []model.Incident) float64 {
	if len(incidents) < outageListCap {
		return math.Inf(1)
	}
	oldest := 0.0
	for _, inc := range incidents {
		oldest = math.Max(oldest, inc.StartedAgoSeconds.F())
	}
	return oldest
}

// setIncidentCoverage sets ws's incidentsTruncated and incidentsTotal from
// the window's outage list, and, where that list stops before the window's
// start, adds bands from the series to cover the rest (seriesBands). The
// exact total of a truncated window is not in the snapshot (it needs a
// calculator change), so incidentsTotal is null there.
func (ws *WindowStats) setIncidentCoverage(incidents []model.Incident, series []snap.SeriesRow, ageMinutes func(string) Num, rangeID string) {
	windowSeconds := float64(ws.Range.Days) * daySeconds
	since := listedSince(incidents)
	ws.IncidentsTruncated = since < windowSeconds
	if !ws.IncidentsTruncated {
		ws.IncidentsTotal = ws.IncidentCount
		return
	}
	ws.IncidentsTotal = nan
	ws.Bands = append(ws.Bands, seriesBands(series, ageMinutes, pointMinutes(rangeID)*60, windowSeconds, since)...)
}

// seriesBands is a band per run of adjacent series buckets with downtime
// (uptime under 1) in the part of the window older than listed seconds:
// the time the capped outages list leaves out. A bucket covers its own hour
// or day (stepSeconds) up to the next bucket; its band has severity major
// and no country, as the bucket holds every country's outage time.
func seriesBands(series []snap.SeriesRow, ageMinutes func(string) Num, stepSeconds, windowSeconds, listed float64) []IncidentBand {
	bands := []IncidentBand{}
	for i, row := range series {
		if !row.Uptime.OK() || !(row.Uptime < 1) {
			continue
		}
		start := ageMinutes(row.At).F() * 60
		end := math.Max(0, start-stepSeconds)
		if i+1 < len(series) {
			end = math.Max(end, ageMinutes(series[i+1].At).F()*60)
		}
		older, younger := math.Min(start, windowSeconds), math.Max(end, listed)
		if !(older > younger) {
			continue
		}
		from, to := 1-older/windowSeconds, 1-younger/windowSeconds
		if n := len(bands); n > 0 && math.Abs(bands[n-1].To.F()-from) < 1e-9 {
			bands[n-1].To = Num(to)
			continue
		}
		bands = append(bands, IncidentBand{From: Num(from), To: Num(to), Severity: model.S("major")})
	}
	return bands
}
