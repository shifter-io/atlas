package build

import (
	"errors"
	"net/http"
	"slices"
	"sort"

	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
)

// TargetsAnswer is /v1/targets?kind=&range=&engine= (api/answers/targets.md):
// every target's meta and, for each network of one kind, every measured
// target's figures in one range, so a page draws the network x target matrix
// from one request. A browser cell is one engine's: each network's main
// engine's, or with engine= the named one's. Rates, means and ranks are per
// engine: Chrome and Camoufox tries are never added together.
type TargetsAnswer struct {
	GeneratedAt string `json:"generatedAt"`
	Range       string `json:"range"`
	Kind        string `json:"kind"`
	// Engine is the request's engine; null in the default body.
	Engine model.Str `json:"engine"`
	// CardCount is how many targets are cards (TargetEntry.Card).
	CardCount int             `json:"cardCount"`
	Targets   []TargetEntry   `json:"targets"`
	Networks  []TargetNetwork `json:"networks"`
	// NAList lists every target's, network's and cell's nulls once for all
	// of them (targets[].difficulty, networks[].cells.<target>.<field>; see
	// listNA).
	NAList
}

// TargetEntry is one target's meta (dataset order) with its fleet means and
// shared score status over the networks of the answer's kind.
type TargetEntry struct {
	ID string `json:"id"`
	// Category is a target category code (/v1/codes target_category).
	Category model.Str `json:"category"`
	// Difficulty is the catalog's display difficulty, else ScoreWeight.
	Difficulty Num `json:"difficulty"`
	// ScoreWeight is the methodology's [browser_difficulty]: the target's
	// weight in the overall browser score (a group without one: its hardest source's).
	ScoreWeight Num       `json:"scoreWeight"`
	Engine      model.Str `json:"engine"`
	Group       model.Str `json:"group"`
	Sources     []string  `json:"sources"`
	// Card is a measured target that is no group's source.
	Card bool `json:"card"`
	// Fleet is, per engine, the mean success over the networks with tries.
	Fleet map[string]FleetMean `json:"fleet"`
	// ScoreStatus is, per engine, the success score status the networks
	// share: every engine's on a browser target, http's on a measured network
	// target.
	ScoreStatus map[string]ScoreStatus `json:"scoreStatus"`
	// measured is a target the framework measures (not catalog-only).
	measured bool
}

// FleetMean is the unweighted mean success of Networks networks, with its
// absolute 1-10 score (SUCCESS-SCORE-ALL-1).
type FleetMean struct {
	MeanSuccess  Num         `json:"-"` // internal (SUCCESS-RATE-REMOVE-1, #900): its score is served
	SuccessScore MarketScore `json:"successScore"`
	Networks     int         `json:"networks"`
}

// ScoreStatus is a target's success score status in one engine: "ranked",
// "all_similar" or "too_few_networks" (every network with enough tries
// shares it), else "not_enough_data"; RankedOf is null unless ranked.
type ScoreStatus struct {
	Status   string `json:"status"`
	RankedOf Num    `json:"rankedOf"`
}

// TargetNetwork is one network of the kind, in the rankings' order.
type TargetNetwork struct {
	Slug     string `json:"slug"`
	Name     string `json:"name"`
	Position int    `json:"position"`
	// Rank is the published rank among the ready networks of the kind.
	Rank           Num                             `json:"rank"`
	BrowserOverall map[string]model.BrowserOverall `json:"browserOverall"`
	// SuccessScore is the range's overall success score without its targets
	// and weights, which are the cells' scores and the targets' scoreWeight
	// (1 on a network target): the body has no room to repeat them. Null
	// when the snapshot has none.
	SuccessScore *model.MetricScore `json:"successScore"`
	// Cells is every measured target's figures, by target id.
	Cells map[string]*TargetCell `json:"cells"`
	// MeasurementState is the network's measurement in the range
	// (STANDING-FREEZE-1): a held network's scores are marked held
	// (CHART-HELD-1).
	MeasurementState Measurement `json:"measurementState"`
	// tried is triedTargets of the network's group; price its list rate.
	tried map[string]bool
	price Num
}

// TargetCell is one network's figures on one target in the range, in one
// engine: a network page's targets[] entry (FIELDS.md "Browser targets")
// without the other engines' figures, which are its engines, and without a
// group's breakdown, which is its sources' own cells; with its cost and ranks.
type TargetCell struct {
	SuccessRate Num `json:"-"` // internal (SUCCESS-RATE-REMOVE-1, #900): Scores is served
	CaptchaRate Num `json:"-"` // internal (#900)
	BlockRate   Num `json:"-"` // internal (#900)
	Requests    Num `json:"requests"`
	// Scores is the cell's rank-based scores in its engine: a browser
	// target's, or a network target's success score; null when none.
	Scores *model.TargetScores `json:"scores"`
	// NetworkBlocked is the network-blocked flag of the target in the range
	// (model.TargetBenchmark.NetworkBlocked); null in another engine than the
	// main one, whose tries alone it counts.
	NetworkBlocked model.Bool `json:"networkBlocked"`
	// *NetworkCell is set exactly on network targets, *BrowserCell exactly
	// on browser targets.
	*NetworkCell
	*BrowserCell
	// CostPer1kSuccess is the window cost rule on the target's own wire bytes;
	// null when the target has none.
	CostPer1kSuccess Num `json:"costPer1kSuccess"`
	// SuccessRank and CostRank rank the networks of the kind whose cell has
	// the same engine (higher success, lower cost first).
	SuccessRank model.Rank `json:"successRank"`
	CostRank    model.Rank `json:"costRank"`
}

// NetworkCell is a network target's latency: the latency target's headline
// latency, another HTTP target's display-only light-load latency.
type NetworkCell struct {
	LatencyP50 Num `json:"latencyP50"`
	LatencyP90 Num `json:"latencyP90"`
	// fewSuccesses: the latency is measured but null (fewSuccesses()).
	fewSuccesses bool
}

// BrowserCell is a browser target's figures in Engine (null when none):
// OtherEngines names the engines with tries besides it.
type BrowserCell struct {
	Engine       model.Str      `json:"engine"`
	OtherEngines []string       `json:"otherEngines"`
	Outcomes     model.Outcomes `json:"outcomes"`
	PageLoadP50  Num            `json:"pageLoadP50"`
	PageLoadP90  Num            `json:"pageLoadP90"`
	// engines is each engine's own figures, by name: the views' source.
	engines map[string]model.EngineBenchmark
}

const notEnoughData = "not_enough_data"

func init() {
	RegisterAnswer(PageAnswer{Name: "targets", Route: "GET /v1/targets", Key: targetsKey, Build: buildTargets, InDataset: true,
		Request: func(p string) string { return queryRequest(p, "/v1/targets", "kind", "range", "engine") },
		Samples: []string{"/v1/targets", "/v1/targets?range=24h", "/v1/targets?kind=residential&range=7d", "/v1/targets?kind=datacenter",
			"/v1/targets?engine=camoufox&kind=residential&range=30d", "/v1/targets?engine=chrome&kind=residential&range=30d"}})
}

// targetsPath is a body's stored path; engine "" is the default body.
func targetsPath(kind, rangeID, engine string) string {
	p := "/v1/targets/" + kind + "/" + rangeID
	if engine != "" {
		p += "/" + engine
	}
	return p
}

func targetsKey(r *http.Request) (string, error) {
	q, err := Query(r, "kind", "range", "engine")
	if err != nil {
		return "", err
	}
	kind, err := QueryKind(q, "residential")
	if err != nil {
		return "", err
	}
	if !model.IsProxyKind(kind) {
		return "", InvalidValue("kind", kind, model.ProxyKinds...)
	}
	engine := q.Get("engine")
	if engine != "" && !slices.Contains(TargetEngines, engine) {
		return "", InvalidValue("engine", engine, TargetEngines...)
	}
	rangeID, err := QueryRange(q)
	return targetsPath(kind, rangeID, engine), err
}

// buildTargets is one body per proxy kind, range and engine view.
func buildTargets(c *Context) (map[string]any, error) {
	if c.Dataset == nil {
		return nil, errors.New("no dataset")
	}
	weights := scoreWeights(c.Snapshot)
	measured := []model.TargetMeta{}
	for _, t := range c.Dataset.Targets {
		if t.Source == model.SourceMeasured {
			measured = append(measured, t)
		}
	}
	out := map[string]any{}
	for _, kind := range model.ProxyKinds {
		for _, r := range Ranges {
			nets := targetNetworks(c.Entries, measured, kind, r.ID)
			targets, cards := targetEntries(c.Dataset.Targets, weights, nets)
			for _, engine := range append([]string{""}, TargetEngines...) {
				ans := &TargetsAnswer{GeneratedAt: c.GeneratedAt, Range: r.ID, Kind: kind, CardCount: cards, Targets: targets,
					Networks: engineView(nets, measured, engine)}
				if err := ans.listNA(engine); err != nil {
					return nil, err
				}
				if engine != "" {
					ans.Engine = model.S(engine)
				}
				out[targetsPath(kind, r.ID, engine)] = ans
			}
		}
	}
	return out, nil
}

// targetEntries is every dataset target's entry over nets and how many are cards.
func targetEntries(targets []model.TargetMeta, weights map[string]Num, nets []TargetNetwork) ([]TargetEntry, int) {
	out, cards := []TargetEntry{}, 0
	for _, t := range targets {
		te := targetEntry(t, weights, nets)
		if te.Card {
			cards++
		}
		out = append(out, te)
	}
	return out, cards
}

// scoreWeights is each target's [browser_difficulty] in the snapshot's
// methodology, and each group without one its hardest source's
// (policy.browser_difficulty).
func scoreWeights(s *snap.Snapshot) map[string]Num {
	out := map[string]Num{}
	if s == nil {
		return out
	}
	for id, d := range s.Methodology.Settings.BrowserDifficulty {
		out[id] = Num(d)
	}
	for group, sources := range s.Methodology.Settings.TargetGroups {
		if _, ok := out[group]; ok {
			continue
		}
		for _, id := range sources {
			cur, has := out[group]
			if d, ok := s.Methodology.Settings.BrowserDifficulty[id]; ok && (!has || Num(d) > cur) {
				out[group] = Num(d)
			}
		}
	}
	return out
}

// targetNetworks is every network measured in kind, in the rankings' order
// (range score, highest first, then name), with its cells unranked.
func targetNetworks(entries []*entry, targets []model.TargetMeta, kind, rangeID string) []TargetNetwork {
	type ranked struct {
		row RankingRow
		net TargetNetwork
	}
	list := []ranked{}
	for _, e := range entries {
		sp := e.Snap[kind]
		if sp == nil {
			continue
		}
		w := sp.Window(rangeID)
		score := balancedScore(w)
		price := nan
		if pm := e.P.ProductMeasurements.Get(kind); pm != nil {
			price = costRate(pm.Pricing)
		}
		net := TargetNetwork{Slug: e.P.Slug, Name: e.P.Name, Rank: score.Rank, BrowserOverall: browserOverall(w), SuccessScore: rowSuccessScore(w),
			Cells: targetCells(w, sp.Window("24h"), targets, price), MeasurementState: measurement(sp, rangeID), tried: triedTargets(sp), price: price}
		list = append(list, ranked{RankingRow{Name: e.P.Name, Score: score.Score, MeasurementState: net.MeasurementState}, net})
	}
	sort.SliceStable(list, func(i, j int) bool { return rankingLess(list[i].row, list[j].row) })
	out := make([]TargetNetwork, len(list))
	for i := range list {
		out[i] = list[i].net
		out[i].Position = i + 1
	}
	return out
}

// targetCells is a network's cell of every measured target in window w (day:
// its 24h window), its cost at price ($ per GB).
func targetCells(w, day snap.Window, targets []model.TargetMeta, price Num) map[string]*TargetCell {
	cells := make(map[string]*TargetCell, len(targets))
	for _, b := range targetBenchmarks(w, day, targets) {
		cell := &TargetCell{SuccessRate: b.SuccessRate, CaptchaRate: b.CaptchaRate, BlockRate: b.BlockRate, Requests: b.Requests,
			Scores: b.Scores, NetworkBlocked: b.NetworkBlocked, CostPer1kSuccess: nan}
		if bb := b.BrowserBenchmark; bb != nil {
			cell.BrowserCell = &BrowserCell{Engine: bb.Engine, Outcomes: bb.Outcomes, PageLoadP50: bb.PageLoadP50,
				PageLoadP90: bb.PageLoadP90, engines: bb.Engines}
		} else {
			m := w.Targets[b.Target].Metrics
			cell.NetworkCell = &NetworkCell{LatencyP50: b.LatencyP50, LatencyP90: b.LatencyP90,
				fewSuccesses: fewSuccesses(m, b.LatencyP50)}
		}
		if m := w.Targets[b.Target].Metrics; (m.BytesUp + m.BytesDown) > 0 {
			cell.CostPer1kSuccess = wireCostPer1k(price, m)
		}
		cells[b.Target] = cell
	}
	return cells
}

// cellEngine is the engine a cell's rates are of: http on a network target.
func cellEngine(c *TargetCell) string {
	if c.BrowserCell == nil {
		return model.EngineHTTP
	}
	return model.SV(c.Engine)
}

// rankCells ranks one target's cells by success and cost among the cells of
// the same engine.
func rankCells(nets []TargetNetwork, id string) {
	success, cost := map[string][]Num{}, map[string][]Num{}
	for _, n := range nets {
		c, engine := n.Cells[id], cellEngine(n.Cells[id])
		if n.MeasurementState.held() { // no peer and no rank (held_ranks.go)
			continue
		}
		if c.SuccessRate.OK() {
			success[engine] = append(success[engine], c.SuccessRate)
		}
		if c.CostPer1kSuccess.OK() {
			cost[engine] = append(cost[engine], c.CostPer1kSuccess)
		}
	}
	for _, n := range nets {
		c, engine := n.Cells[id], cellEngine(n.Cells[id])
		c.SuccessRank = rankOf(c.SuccessRate, success[engine], true)
		c.CostRank = rankOf(c.CostPer1kSuccess, cost[engine], false)
		if n.MeasurementState.held() {
			c.SuccessRank.Rank, c.CostRank.Rank = nan, nan
		}
	}
}

// targetEntry is a target's meta, fleet means and score status.
func targetEntry(t model.TargetMeta, weights map[string]Num, nets []TargetNetwork) TargetEntry {
	weight, ok := weights[t.ID]
	if !ok {
		weight = nan
	}
	te := TargetEntry{ID: t.ID, Category: t.Category, Difficulty: t.Difficulty, ScoreWeight: weight,
		Engine: t.Engine, Group: t.Group, Sources: t.Sources,
		Card: t.Group == nil && t.Source == model.SourceMeasured, measured: t.Source == model.SourceMeasured}
	if !te.Difficulty.OK() {
		te.Difficulty = weight
	}
	if te.Sources == nil {
		te.Sources = []string{}
	}
	te.Fleet, te.ScoreStatus = fleetOf(t.ID, nets)
	engines := []string{}
	switch {
	case model.SV(t.Engine) == model.EngineBrowser:
		engines = TargetEngines
	case te.measured:
		engines = []string{model.EngineHTTP}
	}
	for _, engine := range engines {
		if _, ok := te.ScoreStatus[engine]; !ok {
			te.ScoreStatus[engine] = ScoreStatus{Status: notEnoughData, RankedOf: nan}
		}
	}
	return te
}

// fleetOf is a target's mean success per engine over the networks with tries
// of it (an engine's successes / tries on a browser target, the success rate
// on a network target, whose engine is http) and each engine's shared score status.
func fleetOf(id string, nets []TargetNetwork) (map[string]FleetMean, map[string]ScoreStatus) {
	fleet, status, sum := map[string]FleetMean{}, map[string]ScoreStatus{}, map[string]float64{}
	add := func(engine string, requests, rate Num) {
		if requests > 0 && rate.OK() {
			f := fleet[engine]
			f.Networks++
			fleet[engine], sum[engine] = f, sum[engine]+rate.F()
		}
	}
	for _, n := range nets {
		c := n.Cells[id]
		switch {
		case c == nil:
		case c.BrowserCell == nil:
			add(model.EngineHTTP, c.Requests, c.SuccessRate)
			shareStatus(status, model.EngineHTTP, c.Scores)
		default:
			for name, e := range c.engines {
				add(name, e.Requests, e.Successes/e.Requests)
				shareStatus(status, name, e.Scores)
			}
		}
	}
	for engine, f := range fleet {
		f.MeanSuccess = Num(sum[engine] / float64(f.Networks))
		f.SuccessScore = absoluteScore(f.MeanSuccess, FleetScoreBasis)
		fleet[engine] = f
	}
	return fleet, status
}

// shareStatus keeps an engine's target-level status: the first network's,
// replaced by the first one ranked for the target (a status that is not
// not_enough_data, which every such network shares).
// Scores nil (a snapshot without scores) and a held network's (held, its own,
// API-HELD-STATUS-1) leave it unchanged.
func shareStatus(status map[string]ScoreStatus, engine string, scores *model.TargetScores) {
	if scores == nil || scores.Success.Status == scoreHeld {
		return
	}
	m := scores.Success
	if cur, seen := status[engine]; !seen || cur.Status == notEnoughData && m.Status != notEnoughData {
		status[engine] = ScoreStatus{Status: m.Status, RankedOf: m.RankedOf}
	}
}
