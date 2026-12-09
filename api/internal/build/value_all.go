package build

import (
	"sort"

	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
)

// insights.valueAll (api/answers/home.md, VALUE-ALL-1): each measured
// residential network's bill per 1,000 successful requests, the plain mean
// over the card targets of each target's cost: one standard page per
// finished try (failed ones too) at the cost rate (costRate), ÷ its
// successes (VALUE-FAIL-1: the page the value component publishes, the
// median wire bytes per try of the kind; a payload from before it prices
// the target's own wire bytes). Unrounded, at GB = 10^9 bytes, the GB
// networks sell (traffic.py).

const (
	gbBytes = 1e9
	// valueLowSuccesses: a counted target below this many successes is low-sample.
	valueLowSuccesses = 20
	valueAllKind      = "residential"
)

// TargetCost is one target's cost per 1,000 successes in a window, with the
// tries, successes and MB per try it comes from.
type TargetCost struct {
	CostPer1k Num `json:"costPer1k"`
	Tries     int `json:"tries"`
	Successes int `json:"successes"`
	MbPerTry  Num `json:"mbPerTry"`
}

// ValueAllPick is the network a valueAll summary names, with its bill.
type ValueAllPick struct {
	Slug      string `json:"slug"`
	Name      string `json:"name"`
	CostPer1k Num    `json:"costPer1k"`
}

// ValueAllRow is one network's 8-target bill and each target's cost: the
// bill, partial bill, counted and missing targets its range's value
// component publishes (VALUE-ALL-RANK-1; CostIsLowerBound when it is a lower
// bound), else billOver's. ByTarget and LowSampleTargets are billOver's.
// PriceBasis and BasisPlanGb are the plan the costs are priced at
// (COST-BASIS-200GB-1).
type ValueAllRow struct {
	Slug             string   `json:"slug"`
	Name             string   `json:"name"`
	PriceBasis       *string  `json:"priceBasis"`
	BasisPlanGb      Num      `json:"basisPlanGb"`
	CostPer1k        Num      `json:"costPer1k"`
	PartialCostPer1k Num      `json:"partialCostPer1k"`
	TargetsCounted   int      `json:"targetsCounted"`
	MissingTargets   []string `json:"missingTargets"`
	CostIsLowerBound bool     `json:"costIsLowerBound"`
	// SuccessRateAllTargets is the success rate behind the bill
	// (successRateOver over the same window).
	SuccessRateAllTargets Num                   `json:"successRateAllTargets"`
	LowSampleTargets      []string              `json:"lowSampleTargets"`
	ByTarget              map[string]TargetCost `json:"byTarget"`
	// CarriedOverTargets is each card target priced from the last 7 days
	// with no run in the range: the hours since its last run (pricedWindow).
	CarriedOverTargets map[string]Num `json:"carriedOverTargets"`
	// FilledTargets is each card target with no cost in the range that the
	// bill costs from the network's shortest longer range that has one
	// (VALUE-FILL-1); [] when none.
	FilledTargets []model.FilledTarget `json:"filledTargets"`
	NAList
	priced bool
}

// HomeValueAll is every row cheapest first: complete priced rows by bill (a
// lower bound counted as one), then incomplete priced rows (most targets
// counted first, then partial bill), then unpriced rows.
type HomeValueAll struct {
	Unit       string        `json:"unit"`
	GbBytes    int64         `json:"gbBytes"`
	Weighting  string        `json:"weighting"`
	Targets    []string      `json:"targets"`
	Best       *ValueAllPick `json:"best"`
	Worst      *ValueAllPick `json:"worst"`
	SpreadX    Num           `json:"spreadX"`
	Incomplete int           `json:"incomplete"`
	Unpriced   int           `json:"unpriced"`
	Rows       []ValueAllRow `json:"rows"`
}

// targetCost is one target's cost at price ($ per GB) from its window
// metrics m, and the reason when the cost is null: page bytes per try
// (its standard page) when pages has one, else its own wire bytes.
func targetCost(price Num, m snap.Metrics, page *float64) (TargetCost, string) {
	tc := TargetCost{CostPer1k: nan, MbPerTry: nan, Tries: countOf(m.Completed), Successes: countOf(m.Successes)}
	bytes := m.BytesUp + m.BytesDown
	measured := bytes.OK() && bytes > 0
	if tc.Tries > 0 && measured {
		tc.MbPerTry = bytes / Num(tc.Tries) / 1e6
	}
	switch {
	case tc.Tries == 0:
		return tc, NANoRun
	case tc.Successes == 0:
		return tc, NANoSuccesses
	case !measured:
		return tc, NANotMeasured
	case !price.OK():
		return tc, NACatalog
	}
	if page != nil {
		bytes = Num(*page) * Num(tc.Tries)
	}
	tc.CostPer1k = price * bytes / gbBytes / Num(tc.Successes) * 1000
	return tc, ""
}

// standardPage is target id's standard page in pages, nil without pages; with
// pages but none for id (no network measured it), its own bytes.
func standardPage(pages map[string]float64, id string) *float64 {
	if p, ok := pages[id]; ok {
		return &p
	}
	return nil
}

// countOf is a metric's count, 0 when missing.
func countOf(n Num) int {
	if !n.OK() || n < 0 {
		return 0
	}
	return int(n)
}

// homeValueAll is valueAll over the measured residential rows (in order).
func homeValueAll(c *Context, rows []RankingRow, rangeID string) HomeValueAll {
	v := HomeValueAll{Unit: "usd_per_1k_successes", GbBytes: gbBytes, Weighting: "equal", Targets: []string{},
		SpreadX: nan, Rows: []ValueAllRow{}}
	for _, t := range c.Dataset.Targets {
		if isCard(t) {
			v.Targets = append(v.Targets, t.ID)
		}
	}
	byslug := entriesBySlug(c.Entries)
	for _, r := range rows {
		if r.Kind == valueAllKind {
			v.Rows = append(v.Rows, valueAllRow(r, byslug[r.Slug], v.Targets, rangeID))
		}
	}
	sort.SliceStable(v.Rows, func(i, j int) bool { return valueAllLess(&v.Rows[i], &v.Rows[j]) })
	for i := range v.Rows {
		r := &v.Rows[i]
		switch r.tier() {
		case 0:
			pick := &ValueAllPick{Slug: r.Slug, Name: r.Name, CostPer1k: r.CostPer1k}
			if v.Best == nil {
				v.Best = pick
			}
			v.Worst = pick
		case 1:
			v.Incomplete++
		default:
			v.Unpriced++
		}
	}
	if v.Best != nil {
		v.SpreadX = ratio(v.Worst.CostPer1k, v.Best.CostPer1k)
	}
	return v
}

// valueAllRow is r's bill over targets from e's residential window.
func valueAllRow(r RankingRow, e *entry, targets []string, rangeID string) ValueAllRow {
	price, w, value := nan, snap.EmptyWindow(), snap.Component{}
	row := ValueAllRow{Slug: r.Slug, Name: r.Name, BasisPlanGb: nan, CarriedOverTargets: map[string]Num{}, FilledTargets: []model.FilledTarget{}}
	if e != nil {
		if pm := e.P.ProductMeasurements.Get(valueAllKind); pm != nil {
			price, row.PriceBasis, row.BasisPlanGb = costRate(pm.Pricing), pm.Pricing.PriceBasis, pm.Pricing.BasisPlanGb
		}
		if sp := e.Snap[valueAllKind]; sp != nil {
			value = rangeValue(sp, rangeID)
			w = pricedWindow(sp, rangeID, value)
		}
	}
	a, published := value.AllTargets()
	b := billOver(price, w, targets, a.Pages)
	row.CostPer1k, row.PartialCostPer1k, row.TargetsCounted, row.priced = b.bill, b.partial, b.counted, price.OK()
	row.SuccessRateAllTargets = successRateOver(w, targets)
	row.MissingTargets, row.LowSampleTargets, row.ByTarget = b.missing, b.low, b.byTarget
	if published {
		row.CostPer1k, row.PartialCostPer1k, row.TargetsCounted = a.Cost, a.Partial, a.Counted
		row.MissingTargets, row.CostIsLowerBound = a.Missing, a.LowerBound
		row.CarriedOverTargets, row.FilledTargets = carriedOver(a), a.Filled
	}
	row.listNA(targets, b.reasons)
	return row
}

// pricedWindow is the window sp's range is billed over: the range's own,
// with each browser target taken from the window its value component names
// ([value] browser_window, COVERAGE-ALERT-1: the 24h bill costs its browser
// targets over the last 7 days, its HTTP targets over its own 24 hours), so
// byTarget and its reasons agree with the published bill.
func pricedWindow(sp *snap.Product, rangeID string, value snap.Component) snap.Window {
	w := sp.Window(rangeID)
	a, ok := value.AllTargets()
	if !ok || a.BrowserWindow == "" {
		return w
	}
	targets := make(map[string]snap.TargetResult, len(w.Targets))
	for id, t := range w.Targets {
		if t.Browser == nil {
			targets[id] = t
		}
	}
	for id, t := range sp.Window(a.BrowserWindow).Targets {
		if t.Browser != nil {
			targets[id] = t
		}
	}
	w.Targets = targets
	return w
}

// carriedOver is a's carried-over targets with their age in hours.
func carriedOver(a snap.AllTargets) map[string]Num {
	out := make(map[string]Num, len(a.Carried))
	for id, hours := range a.Carried {
		out[id] = Num(hours)
	}
	return out
}

// cardsBill is a window's bill per 1,000 successes over the card targets at
// a price: each target's cost and the reason it is null, the bill (every
// target counted), the partial bill (some, not all), and the targets missing
// a cost for a measured reason (a catalog reason is the price's, not theirs).
type cardsBill struct {
	bill, partial Num
	counted       int
	missing, low  []string
	byTarget      map[string]TargetCost
	reasons       map[string]string
}

// billOver is window w's bill over targets at price, the plain mean of
// their costs: insights.valueAll's and the rankings' (setAllTargets) both.
// pages are the standard pages the value component published (nil: each
// target's own wire bytes, a payload from before VALUE-FAIL-1).
func billOver(price Num, w snap.Window, targets []string, pages map[string]float64) cardsBill {
	b := cardsBill{bill: nan, partial: nan, missing: []string{}, low: []string{},
		byTarget: make(map[string]TargetCost, len(targets)), reasons: map[string]string{}}
	sum := 0.0
	for _, id := range targets {
		tc, why := targetCost(price, w.Targets[id].Metrics, standardPage(pages, id))
		b.byTarget[id], b.reasons[id] = tc, why
		switch {
		case why == "":
			b.counted++
			sum += tc.CostPer1k.F()
			if tc.Successes < valueLowSuccesses {
				b.low = append(b.low, id)
			}
		case why != NACatalog:
			b.missing = append(b.missing, id)
		}
	}
	switch n := b.counted; {
	case n > 0 && n == len(targets):
		b.bill = Num(sum / float64(n))
	case n > 0:
		b.partial = Num(sum / float64(n))
	}
	return b
}

// listNA lists the row's nulls: its cost basis (catalog), its bill (catalog
// without a price, else incomplete_targets) and each target's cost and MB
// per try with their own reason. partialCostPer1k is null by contract (a
// complete bill, or no target counted).
func (r *ValueAllRow) listNA(targets []string, reasons map[string]string) {
	codes := map[string]string{}
	if r.PriceBasis == nil {
		codes["priceBasis"] = NACatalog
	}
	if !r.BasisPlanGb.OK() {
		codes["basisPlanGb"] = NACatalog
	}
	if !r.CostPer1k.OK() {
		codes["costPer1k"] = NAIncompleteTargets
		if !r.priced {
			codes["costPer1k"] = NACatalog
		}
	}
	if !r.SuccessRateAllTargets.OK() {
		codes["successRateAllTargets"] = NAIncompleteTargets
	}
	for _, id := range targets {
		tc, at := r.ByTarget[id], "byTarget."+id+"."
		if why := reasons[id]; why != "" {
			codes[at+"costPer1k"] = why
		}
		if !tc.MbPerTry.OK() {
			codes[at+"mbPerTry"] = NANotMeasured
			if tc.Tries == 0 {
				codes[at+"mbPerTry"] = NANoRun
			}
		}
	}
	paths := make([]string, 0, len(codes))
	for p := range codes {
		paths = append(paths, p)
	}
	sort.Strings(paths)
	list := make([]string, len(paths))
	for i, p := range paths {
		list[i] = codes[p]
	}
	r.NAList.set(paths, list)
}

// tier is the row's sort group: 0 complete and priced, 1 priced but
// missing a target, 2 unpriced.
func (r *ValueAllRow) tier() int {
	switch {
	case !r.priced:
		return 2
	case !r.CostPer1k.OK():
		return 1
	}
	return 0
}

func valueAllLess(a, b *ValueAllRow) bool {
	if ta, tb := a.tier(), b.tier(); ta != tb {
		return ta < tb
	}
	switch {
	case a.tier() == 0:
		return a.CostPer1k < b.CostPer1k
	case a.tier() == 1 && a.TargetsCounted != b.TargetsCounted:
		return a.TargetsCounted > b.TargetsCounted
	case a.tier() == 1:
		return missingLast(a.PartialCostPer1k, b.PartialCostPer1k) < 0
	}
	return false
}

// naCode is the reason of a null valueAll summary field (best, worst,
// spreadX): no row, every row unpriced, no complete priced row, or a best
// bill of 0.
func (v *HomeValueAll) naCode() string {
	switch {
	case len(v.Rows) == 0:
		return NANoRun
	case v.Unpriced == len(v.Rows):
		return NACatalog
	case v.Best == nil:
		return NAIncompleteTargets
	}
	return NAInsufficient
}
