package build

import (
	"math"
	"sort"

	"github.com/shifter-io/atlas/api/internal/jsnum"
	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
)

// measuredView is the result of porting presentation.ts measuredProvider for
// one snapshot product: the measurement block and its score (no generated
// copy since API-PROSE-REMOVAL-1, #962).
type measuredView struct {
	Kind     string
	Product  string
	Measured model.Measured
	Score    model.ScoreView
	// NA paths the builder declares explicitly (empty-but-not-collected lists).
	Declared []string
}

func plural(n float64, one, many string) string {
	word := many
	if n == 1 {
		word = one
	}
	return jsnum.Locale(n) + " " + word
}

// proxyKind maps a snapshot product kind to the site's category.
func proxyKind(kind string) string { return snap.ProxyKind(kind) }

// minutesAgo is the age of a stamp in minutes before the reference time.
// presentation.ts divides milliseconds by 60 here, which is not minutes; the
// SeriesPoint contract says minutes, so the API publishes minutes
// (documented in FIELDS.md).
func minutesAgo(refMs float64, stamp string) Num {
	return Num((refMs - snap.Ms(stamp)) / 60000)
}

// measuredProvider ports presentation.ts measuredProvider for one product.
// overlapPeers supplies the 30d snapshot overlap rows for this product.
func measuredProvider(p *snap.Product, s *snap.Snapshot, targets []model.TargetMeta, peers []model.PoolOverlap) measuredView {
	kind := proxyKind(p.Kind)
	mv := measuredView{Kind: kind, Product: model.DefaultProduct[kind]}
	mv.Measured = measuredBlock(p, snap.Ms(s.AsOf), targets, peers)
	mv.Declared = declaredNA(p, peers)
	mv.Score = scoreView(balancedScore(p.Window("30d")))
	return mv
}

// measuredBlock is the measurement block of one product, aged against ref.
func measuredBlock(p *snap.Product, ref float64, targets []model.TargetMeta, peers []model.PoolOverlap) model.Measured {
	w := p.Window("30d")
	day := p.Window("24h")
	var meas model.Measured
	meas.Pool = poolStats(w, day)
	meas.Performance = performanceStats(w, day)
	meas.Pricing = measuredPricing(p, w.Metrics)
	meas.Trust = trustSignals(w)
	meas.Targets = targetBenchmarks(w, day, targets)
	meas.BrowserOverall = browserOverall(w)
	meas.SuccessScore = successScore(w)
	meas.Series = providerSeries(w, day, ref)
	meas.Geo = geoBuckets(w)
	meas.Asns = asnBuckets(w)
	meas.Overlap = overlapSummary(w, peers)
	meas.IPSamples = []model.IPSample{}
	countries := nan
	if w.Uptime != nil {
		countries = w.Uptime.Countries
	}
	meas.Incidents = outageIncidents(p, ref, countries)
	return meas
}

func balancedScore(w snap.Window) snap.Score {
	if score, ok := w.Scores["balanced"]; ok {
		return score
	}
	return snap.EmptyScore()
}

func scoreView(score snap.Score) model.ScoreView {
	v := model.ScoreView{Composite: score.Score, Rank: score.Rank, PreviousRank: score.PreviousRank, Breakdown: model.NewBreakdown(), Grade: score.Grade}
	v.ScoreState, v.ScoredAt = scoreMark(score)
	if peers := score.Peers(); peers.OK() {
		v.Peers = peers
	}
	v.RankedPeers = rankedPeers(score)
	for k, c := range score.Components {
		v.Breakdown.Set(k, c.Value)
	}
	return v
}

// outageIncidents ports presentation.ts outageIncidents: each outage the
// snapshot publishes (v2 `outages`) as an Incident, aged against as_of. An
// outage takes one of the `countries` the product was tested in over 30 days
// out, so its impact is 1/countries, the weight the framework's time-based
// uptime gives it.
func outageIncidents(p *snap.Product, refMs float64, countries Num) []model.Incident {
	out := []model.Incident{}
	impact := nan
	if countries.OK() && countries > 0 {
		impact = 1 / countries
	}
	for _, o := range p.Outages {
		out = append(out, model.Incident{ID: "outage:" + p.ID + ":" + o.Country + ":" + o.StartedAt,
			StartedAgoSeconds: Num((refMs - snap.Ms(o.StartedAt)) / 1000), DurationMinutes: o.DurationS / 60,
			Severity: model.S("major"), Scope: model.S(o.Country),
			Impact: impact, IncidentFacts: incidentFacts([]snap.Outage{o})})
	}
	return out
}

// weightedDowntimeMinutes ports window.ts weightedDowntimeMinutes: the
// window's whole outage time (downtime_s) averaged over the countries tested
// in it, in minutes (1 dp). It does not reconcile with the uptime
// (UPTIME-RECON-1): metrics.uptime counts only each country's downtime inside
// its measured span and divides by the sum of those spans, so uptime is not
// 1 - minutes / window minutes ("uptimePct and downtimeMinutes" in FIELDS.md).
// NaN without time-based uptime.
func weightedDowntimeMinutes(up *snap.Uptime) Num {
	if up == nil || up.Basis == nil || *up.Basis != "outage time" || !up.DowntimeS.OK() || !up.Countries.OK() || up.Countries <= 0 {
		return nan
	}
	return Num(jsnum.FixedNum(up.DowntimeS.F()/up.Countries.F()/60, 1))
}

var naLatency = snap.Latency{Mean: nan, P50: nan, P90: nan, P95: nan, P99: nan}

// latencyTarget is the only target whose latency the site shows (product
// rule): plain HTTP. HTTPS adds CONNECT + TLS round trips, about twice as
// slow, so mixing them would make "latency" depend on the target mix.
const latencyTarget = "generic_http"

// latencyMetrics ports every-request.ts latencyMetrics: the latency target's
// metrics and its id, or N/A latency and "" when the window has no such target
// (the window's own latency mixes targets and is never used instead).
func latencyMetrics(w snap.Window) (snap.Metrics, string) {
	if t, ok := w.Targets[latencyTarget]; ok {
		return t.Metrics, latencyTarget
	}
	return snap.Metrics{LatencyMs: naLatency}, ""
}

// windowLatencyIsHTTP ports every-request.ts windowLatencyIsHttp: whether a
// window's own latency (its series and breakdowns) is the latency target's
// alone, so charts may show it. Every-request snapshots say which targets
// voted (time_slots.latency_targets); otherwise no other target may have
// requests in the window.
func windowLatencyIsHTTP(w snap.Window) bool {
	if ts := w.Metrics.TimeSlots; ts != nil && ts.LatencyTargets != nil {
		for _, t := range ts.LatencyTargets {
			if t != latencyTarget {
				return false
			}
		}
		return true
	}
	for id, t := range w.Targets {
		// Browser targets have no latency: they never vote (page loads instead).
		if id != latencyTarget && t.Browser == nil && t.Metrics.Completed > 0 {
			return false
		}
	}
	return true
}

// seriesLatency is a series row's latency where the window's latency is the
// latency target's, else N/A.
func seriesLatency(w snap.Window, r snap.SeriesRow) snap.Latency {
	if windowLatencyIsHTTP(w) {
		return r.LatencyMs
	}
	return naLatency
}

// underLoad reports whether m has a latency under load: an every-request
// snapshot's window with a load test (the daily tests at load concurrency).
// Display only (underLoadLatency): the headline is the pulses' latency.
func underLoad(m snap.Metrics) bool {
	return m.EveryRequest() && m.LatencyUnderLoadMs != nil && m.LatencyUnderLoadMs.P50.OK()
}

// notLatencyTarget is the calculator's latency_reason of a target whose
// latency it does not measure (calculated/scores.py NOT_LATENCY_TARGET).
const notLatencyTarget = "Latency is measured on the latency target only"

// targetLatency is the latency a target's entry shows, and whether it has
// one: the latency target's headline latency; another HTTP target's
// display-only light-load latency of its own successes (HTTPS-LATENCY-1),
// in every-request snapshots only. Browser targets show page loads instead.
func targetLatency(t model.TargetMeta, tr snap.TargetResult, m snap.Metrics) (snap.Latency, bool) {
	if t.ID == latencyTarget {
		return headlineLatency(m), true
	}
	return m.LatencyMs, m.EveryRequest() && !isBrowser(t, tr, true)
}

// fewSuccesses reports whether a target's latency is null because no time
// slot had min_latency_successes light-load successes: the calculator
// measures it (it gave a reason other than notLatencyTarget) but found too
// few.
func fewSuccesses(m snap.Metrics, p50 Num) bool {
	return m.EveryRequest() && !p50.OK() && m.LatencyReason != nil && *m.LatencyReason != notLatencyTarget
}

// headlineLatency is the latency the site leads with (HEADLINE-PULSE-1):
// latency_ms, normal requests (the hourly pulses, concurrency 25) in
// every-request snapshots, an older snapshot's only latency otherwise. The
// light-load fields equal it; the latency under load is display only
// (underLoadLatency).
func headlineLatency(m snap.Metrics) snap.Latency {
	return m.LatencyMs
}

// latencyBasket is the headline latency's basket coverage (LATENCY-BASKET-1):
// the countries with a latency of the network's own and the basket's size,
// NaN without a basket (a snapshot calculated before it).
func latencyBasket(m snap.Metrics) (Num, Num) {
	if m.LatencyBasket == nil {
		return nan, nan
	}
	return m.LatencyBasket.Covered, m.LatencyBasket.Size
}

// underLoadLatency is the latency under load (the daily tests, census and
// load runs at load concurrency), served next to the headline for display
// only; N/A without one.
func underLoadLatency(m snap.Metrics) snap.Latency {
	if !underLoad(m) {
		return naLatency
	}
	return *m.LatencyUnderLoadMs
}

// displayRate is the `$ / GB` the site shows (format.ts listRate before
// COST-BASIS-200GB-1): the lowest list rate of the tested pool
// (pricePerGbAtScale), else the entry rate. Display only: the headline price
// rank, the market's cheapest and dearest and the pricing history.
func displayRate(p model.Pricing) Num {
	if p.PricePerGbAtScale.OK() {
		return p.PricePerGbAtScale
	}
	return p.PricePerGb
}

// costRate is the rate every cost uses, served as listRate
// (COST-BASIS-200GB-1): the price of the network's first plan of 200 GB or
// more, else of its largest plan (pricing.priceBasis). NaN without one: no
// fallback to the display rate.
func costRate(p model.Pricing) Num {
	return p.BasisPerGb
}

// wireCostPer1k ports window.ts wireCostPer1k: dollars per 1,000 successful
// requests at `price` per GB from a window's wire bytes (up + down) per request
// and its request success rate (successes ÷ requests; success_rate in older
// snapshots), unrounded, at GB = 10^9 bytes (VALUE-ALL-2). NaN without a
// price, wire bytes or successes.
func wireCostPer1k(price Num, m snap.Metrics) Num {
	rate := requestRate(m)
	gb := wireGbPer1k(m)
	if !price.OK() || !gb.OK() || !rate.OK() || rate <= 0 {
		return nan
	}
	return Num(gb.F() * price.F() / rate.F())
}

// requestRate is a window's request success rate, successes ÷ requests
// (success_rate in older snapshots, which have no request_success_rate);
// NaN without a completed request, as a window with no run has no rate.
func requestRate(m snap.Metrics) Num {
	switch {
	case !m.Completed.OK() || m.Completed <= 0:
		return nan
	case m.RequestSuccessRate.OK():
		return m.RequestSuccessRate
	}
	return m.SuccessRate
}

// overlapPeers maps the snapshot's 30d pair rows for one product into
// PoolOverlap entries. A pair the product's own 30d window has a peer row for
// reads that row (ownPeers), as /v1/overlap does; otherwise the pair's one row.
func overlapPeers(s *snap.Snapshot, p *snap.Product, slugOf map[int]string, nameOf map[string]string) []model.PoolOverlap {
	out := []model.PoolOverlap{}
	id := int(p.ProductID.F())
	own := ownPeers(p, "30d")
	for _, r := range s.Overlap {
		if r.Window != "30d" || r.Cohort != p.Cohort {
			continue
		}
		a, b := int(r.ProductA.F()), int(r.ProductB.F())
		var other int
		var ours, theirs Num
		switch id {
		case a:
			other, ours, theirs = b, r.IpsA, r.IpsB
		case b:
			other, ours, theirs = a, r.IpsB, r.IpsA
		default:
			continue
		}
		slug, ok := slugOf[other]
		if !ok {
			continue
		}
		shared := r.SharedIps
		if row, ok := own[other]; ok {
			shared, ours, theirs = row.SharedIps, row.IpsOurs, row.IpsTheirs
		}
		name := nameOf[slug]
		out = append(out, model.PoolOverlap{Slug: slug, Name: model.S(name), SharedIps: shared,
			ShareOfOurs: shared / ours, ShareOfTheirs: shared / theirs, RequestsBothSides: nan})
	}
	sort.SliceStable(out, func(i, j int) bool { return out[i].SharedIps > out[j].SharedIps })
	return out
}

// costPer1k derives cost per 1,000 successful requests from catalog pricing
// (avgPayloadKb GB per 1,000 requests at pricePerGb) and the measured success
// rate.
func costPer1k(pricePerGb, avgPayloadKb, successRate Num) Num {
	if !pricePerGb.OK() || !avgPayloadKb.OK() || !successRate.OK() || successRate <= 0 {
		return nan
	}
	gb := avgPayloadKb.F() * 1000 / 1048576
	cost := gb * pricePerGb.F() / successRate.F()
	return Num(math.Round(cost*10000) / 10000)
}
