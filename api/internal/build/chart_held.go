package build

import (
	"math"

	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
)

// A held window (STANDING-FREEZE-1) keeps the series and period of the build
// its values are from, so its points' t are minutes before that build's
// period end, while a chart answer's t are minutes before its generatedAt
// (CHART-HELD-1). Drawn as they are, a window held 4 days would show its days
// 4 days late. The chart answer moves them by the freeze age instead: each
// point lands on the time it covers, and the time since the held values has
// no point.

// networkChart is a network's chart answer for one kind and range from its
// window statistics ws, a held window's points on generatedAt's time base.
func networkChart(generatedAt, slug, kind, rangeID string, ws *WindowStats) *ChartAnswer {
	c := &ChartAnswer{GeneratedAt: generatedAt, Network: slug, Kind: kind, Range: rangeID,
		Success: chartPoints(ws.Success), Availability: ws.Availability, Latency: ws.Latency, Pool: ws.Pool, Bands: ws.Bands, LatencyUnderLoad: ws.UnderLoad,
		PartialFirst: ws.partial.first, PartialLast: ws.partial.last, PoolPartialFirst: ws.poolPartial.first, PoolPartialLast: ws.poolPartial.last}
	if by := chartShift(ws, generatedAt); by != 0 {
		c.rebase(by)
	}
	return c
}

// chartShift is the minutes to add to every t of ws's chart answer:
// generatedAt − the held window's period end; 0 for a measured window, or
// when either time is unknown.
func chartShift(ws *WindowStats, generatedAt string) float64 {
	if !ws.held {
		return 0
	}
	by := (snap.Ms(generatedAt) - ws.heldEnd) / 60000
	if math.IsNaN(by) || math.IsInf(by, 0) {
		return 0
	}
	return by
}

// rebase moves every point of c by minutes and reads partialLast and
// poolPartialLast again on the moved times (partialFirst does not depend on
// them).
func (c *ChartAnswer) rebase(minutes float64) {
	series := func(p *model.SeriesPoint) *Num { return &p.T }
	latency := func(p *model.LatencyPoint) *Num { return &p.T }
	c.Success = shifted(c.Success, minutes, func(p *ChartPoint) *Num { return &p.T })
	c.Availability = shifted(c.Availability, minutes, series)
	c.Latency = shifted(c.Latency, minutes, latency)
	c.Pool = shifted(c.Pool, minutes, series)
	c.LatencyUnderLoad = shifted(c.LatencyUnderLoad, minutes, latency)
	step := pointMinutes(c.Range)
	c.PartialLast = newestUnfinished(len(c.Success), func(i int) Num { return c.Success[i].T }, step)
	c.PoolPartialLast = pointsPartial(c.Pool, c.Range).last
}

// shifted is a copy of points with each one's time (t) moved by minutes; the
// window's own series stay as they are for the answers that read them.
func shifted[P any](points []P, minutes float64, t func(*P) *Num) []P {
	out := make([]P, len(points))
	for i := range points {
		out[i] = points[i]
		at := t(&out[i])
		*at = Num(at.F() + minutes)
	}
	return out
}

// newestUnfinished is partialEnds' last: the newest of n points (time t)
// lies in the hour or day (step minutes) that holds the as-of time.
func newestUnfinished(n int, t func(int) Num, step float64) bool {
	return n > 0 && t(n-1).OK() && t(n-1).F() < step
}
