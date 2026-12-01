package build

import (
	"encoding/json"
	"maps"
	"slices"
	"strconv"
	"strings"
	"testing"

	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/store"
	"github.com/shifter-io/atlas/api/internal/testscale"
)

func TestEveryNAReasonCode(t *testing.T) {
	t.Parallel()
	all := naFacts{measured: true, ran: true, priced: true, claimed: true}
	unpriced := naFacts{measured: true, ran: true, claimed: true}
	for _, c := range []struct {
		f          naFacts
		path, want string
	}{
		{all, "listRate", NACatalog},
		{all, "pricing.trialKind", NACatalog},
		{all, "pricing.hasTrial", NACatalog},
		{all, "ranks.listRate.rank", NACatalog},
		{all, "kycVerified", NACatalog},
		{unpriced, "costPer1kSuccess", NACatalog},
		{unpriced, "costRank.rank", NACatalog},
		{unpriced, "cost.allTargets.cheapest", NACatalog},
		{all, "costPer1kSuccess", NAInsufficient}, // priced, no wire bytes
		{naFacts{measured: true, ran: true, priced: true}, "claimShare", NACatalog},
		{all, "claimShare", NAInsufficient},
		{naFacts{}, "successRate", NANotMeasured},
		{all, "latencyP99", NANotMeasured},
		{all, "market.medianLatency", NANotMeasured},
		{all, "blacklistHitRate", NANotMeasured},
		// MEASURED-FIELDS-1: never tested, run or not; exit addresses never
		// published; the payload without wire bytes; a price rank without a price.
		{naFacts{measured: true}, "trust.blacklistHitRate", NANotMeasured},
		{naFacts{measured: true}, "trust.leakChecks", NANotMeasured},
		{naFacts{measured: true, priced: true}, "trust.stickinessHoldRate", NANotMeasured},
		{naFacts{}, "ipSamples", NANotPublished},
		{all, "ipSamples", NANotPublished},
		{all, "pricing.avgPayloadKb", NANotMeasured},
		{naFacts{measured: true}, "pricing.avgPayloadKb", NANoRun},
		{unpriced, "pricing.headlinePriceRank", NACatalog},
		{all, "founded", NACatalog},
		{all, "observedDays", NAHistoryCoversRange},
		{naFacts{measured: true}, "observedDays", NANoRun},
		{naFacts{measured: true}, "successRate", NANoRun},
		{naFacts{measured: true}, "uptimePct", NANoRun},
		// No run in the window comes before the cadence, evidence and
		// calculator reasons (NO-RUN-WINDOW-1), not before the catalog's.
		{naFacts{measured: true, priced: true}, "latencyP50", NANoRun},
		{naFacts{measured: true, priced: true}, "uniqueIps", NANoRun},
		{naFacts{measured: true, priced: true}, "downtimeMinutes", NANoRun},
		{naFacts{measured: true, priced: true}, "captchaRate", NANoRun},
		{naFacts{measured: true, priced: true}, "costPer1kSuccess", NANoRun},
		{naFacts{measured: true}, "listRate", NACatalog},
		{all, "uptimePct", NANoEvidence},
		{all, "ranks.uptimePct.rank", NANoEvidence},
		{all, "downtimeMinutes", NANoEvidence},
		{all, "captchaRate", NAInsufficient},
		{all, "score", NAInsufficient},
	} {
		if got := c.f.code(c.path); got != c.want {
			t.Errorf("%+v %s: %s, want %s", c.f, c.path, got, c.want)
		}
	}
}

func TestAnNAListKeepsItsCommonReasonOnce(t *testing.T) {
	t.Parallel()
	type entity struct {
		A, B, C Num
		D       []string
		NAList
	}
	e := entity{A: nan, B: nan, C: 1, D: []string{}}
	code := func(p string) string { return map[string]string{"A": NACatalog, "B": NACatalog, "D": NANoRun}[p] }
	if err := e.NAList.list(e, []string{"D"}, code); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(e.NA, []string{"A", "B", "D"}) || e.Reason != NACatalog || !maps.Equal(e.Reasons, map[string]string{"D": NANoRun}) {
		t.Fatalf("na %v reason %s reasons %v", e.NA, e.Reason, e.Reasons)
	}
	if e.ReasonOf("A") != NACatalog || e.ReasonOf("D") != NANoRun || e.ReasonOf("C") != "" {
		t.Errorf("ReasonOf: %s %s %q", e.ReasonOf("A"), e.ReasonOf("D"), e.ReasonOf("C"))
	}
	e = entity{D: []string{"x"}}
	if err := e.NAList.list(e, []string{"D"}, code); err != nil {
		t.Fatal(err)
	}
	if raw, _ := json.Marshal(e.NAList); string(raw) != `{"na":[]}` {
		t.Errorf("no N/A: %s", raw)
	}
}

// Overlap pairs are computed in every range, 24h too: a null of a network
// with a run is insufficient_data, of one with no run in the range
// no_run_in_window, the market's insufficient_data (NO-RUN-WINDOW-1).
func TestOverlapNAIsNoRunOnlyWithoutARun(t *testing.T) {
	t.Parallel()
	for _, rangeID := range []string{"24h", "7d"} {
		for ran, want := range map[bool]string{true: NAInsufficient, false: NANoRun} {
			a := &OverlapAnswer{Range: rangeID, Networks: []OverlapNetwork{{Slug: "a", PoolIps: 5, ObservedPoolIps: 5, ExclusiveShare: nan, SharedShare: nan,
				ExclusiveIps: nan, ObservedExclusiveIps: nan, Peers: []OverlapPeer{}, ran: ran}}, Market: OverlapMarket{SumOfPools: nan, SharedIps: nan, DistinctIps: nan,
				DuplicatedShare: nan, LikelyResellers: []string{}}}
			if err := a.listNA(); err != nil {
				t.Fatal(err)
			}
			n := a.Networks[0]
			// A row without a standing (a snapshot from before it) lists its
			// measurementState's nulls too (CHART-HELD-1).
			if !slices.Equal(n.NA, []string{"exclusiveIps", "exclusiveScore", "exclusiveShare", "label", "measurementState.frozenSince",
				"measurementState.lastMeasuredAt", "measurementState.status", "measurementState.valuesAsOf", "observedExclusiveIps", "peers",
				"poolBasis", "sharedShare", "successScore"}) ||
				n.ReasonOf("peers") != want || n.ReasonOf("label") != want || a.ReasonOf("market.distinctIps") != NAInsufficient {
				t.Errorf("%s ran %v: na %v reason %s, market na %v", rangeID, ran, n.NA, n.ReasonOf("peers"), a.NA)
			}
		}
	}
}

// Every page answer added from Phase 3, on a production-sized build without
// catalog rows (as staging's): every null is listed in an na around it or
// null by contract, every listed path is null or empty, and the reasons are
// the catalog's, the window's and the cadence's. Its tape has census rows
// without a country, region or target (API-NA-3).
func TestEveryPhase3AnswerListsItsNulls(t *testing.T) {
	t.Parallel()
	res := targetsScaleBuild(t, func(s testscale.Shape) (*store.Inputs, error) {
		in, err := testscale.WeekInputs(s)
		if err == nil {
			in.TapeHeads = placelessTape(18)
		}
		return in, err
	})
	pg := res.Pages
	bodies := map[string]any{}
	for k, a := range pg.Rankings {
		bodies["rankings "+k] = a
	}
	for k, a := range pg.RankingsByKind {
		bodies["rankings "+k] = a
	}
	for k, a := range pg.Network {
		bodies["network "+k] = a
	}
	for p, b := range pg.Registered {
		for _, family := range []string{"/v1/home/", "/v1/targets/", "/v1/overlap/", "/v1/meta"} {
			if strings.HasPrefix(p, family) {
				bodies[p] = b
			}
		}
	}
	// A target the browser score does not weigh has no weight by contract,
	// a browser target's missing one is listed: scoreWeightNA checks both.
	exempt := map[string]bool{"targets[].scoreWeight": true}
	for name, b := range bodies {
		for _, p := range naProblems(t, b, exempt) {
			t.Errorf("%s: %s", name, p)
		}
	}
	meta := pg.Registered["/v1/meta"].(MetaAnswer)
	scoreWeightNA(t, meta, pg.Registered)
	tapeNullsSeen(t, pg.Registered["/v1/home/24h"].(*HomeAnswer).Tape)
	reasons := []struct {
		of   *NAList
		path string
		want string
	}{
		{&pg.Rankings["24h"].NAList, "profiles", NACatalog},
		{&pg.Rankings["24h"].NAList, "cost.allTargets.cheapest", NACatalog},
		{&pg.Rankings["24h"].Networks[0].NAList, "listRate", NACatalog},
		{&pg.Rankings["24h"].Networks[0].NAList, "downtimeMinutes", NANoEvidence},
		{&pg.Rankings["24h"].Networks[0].NAList, "stickinessHoldRate", NANotMeasured},
		{&pg.Network["net00/residential"].NAList, "reviews", NACatalog},
		{&pg.Network["net00/residential"].Profile.NAList, "pricing.listRate", NACatalog},
		// Empty lists that mean "not collected" stay listed, as in the provider's na.
		{&pg.Network["net00/residential"].Profile.NAList, "ipSamples", NANotPublished},
		{&pg.Network["net00/residential"].Profile.NAList, "trust.blacklistHitRate", NANotMeasured},
		{&pg.Network["net00/residential"].Profile.NAList, "trust.stickinessHoldRate", NANotMeasured},
		{&pg.Network["net00/residential"].Profile.NAList, "trust.leakChecks", NANotMeasured},
		{&pg.Network["net00/residential"].Profile.NAList, "founded", NACatalog},
		{&pg.Network["net00/residential"].Stats["24h"].NAList, "claimShare", NACatalog},
		{&pg.Network["net00/residential"].Stats["24h"].NAList, "ranks.listRate.rank", NACatalog},
		{&pg.Registered["/v1/home/24h"].(*HomeAnswer).NAList, "profiles", NACatalog},
		{&pg.Registered["/v1/home/24h"].(*HomeAnswer).NAList, "market.cheapest", NACatalog},
		{&pg.Registered["/v1/targets/residential/24h"].(*TargetsAnswer).NAList, "targets[].difficulty", NACatalog},
		// The default body mixes engines per cell (API-NA-3).
		{&pg.Registered["/v1/targets/residential/24h"].(*TargetsAnswer).NAList, "engine", NANotApplicable},
		{&pg.Registered["/v1/targets/residential/24h"].(*TargetsAnswer).NAList, "networks[].cells.amazon_pdp.costPer1kSuccess", NACatalog},
		{&pg.Registered["/v1/overlap/residential/24h"].(*OverlapAnswer).Networks[0].NAList, "peers", NAInsufficient},
		{&meta.NAList, "profiles", NACatalog},
	}
	for _, r := range reasons {
		if got := r.of.ReasonOf(r.path); got != r.want {
			t.Errorf("%s: %q, want %s (na %v)", r.path, got, r.want, r.of.NA)
		}
	}
	// MEASURED-FIELDS-1: a network answer's every null has a reason code.
	ans := pg.Network["net00/residential"]
	lists := []*NAList{&ans.NAList, &ans.Profile.NAList}
	for _, s := range ans.Stats {
		lists = append(lists, &s.NAList)
	}
	for _, l := range lists {
		for _, p := range l.NA {
			if l.ReasonOf(p) == "" {
				t.Errorf("net00/residential: %s has no reason code", p)
			}
		}
	}
	// The headline latency is the daily tests' own (no load test), so the
	// home's market has a median and a fastest network.
	if m := pg.Registered["/v1/home/24h"].(*HomeAnswer).Market; !m.MedianLatency.OK() || m.Fastest == nil {
		t.Errorf("market latency %v fastest %v", m.MedianLatency, m.Fastest)
	}
	// A browser target's score status names every engine (TGT-3).
	for _, te := range pg.Registered["/v1/targets/residential/24h"].(*TargetsAnswer).Targets {
		if model.SV(te.Engine) == model.EngineBrowser && len(te.ScoreStatus) != len(TargetEngines) {
			t.Errorf("%s: score status %v", te.ID, te.ScoreStatus)
		}
	}
}

// A /v1/targets target the browser overall does not weigh (an HTTP or a
// catalog-only one) has no scoreWeight by contract, as on /v1/meta; a browser
// target's missing one is listed (API-NA-3).
func TestTargetsListOnlyABrowserTargetsMissingWeight(t *testing.T) {
	t.Parallel()
	for engine, want := range map[string]bool{model.EngineHTTP: false, "": false, model.EngineBrowser: true} {
		te := TargetEntry{ID: "x", Difficulty: 1, ScoreWeight: nan, Sources: []string{}, Fleet: map[string]FleetMean{},
			ScoreStatus: map[string]ScoreStatus{}, measured: engine != ""}
		if engine != "" {
			te.Engine = model.S(engine)
		}
		a := &TargetsAnswer{Targets: []TargetEntry{te}, Networks: []TargetNetwork{}}
		if err := a.listNA(TargetEngines[0]); err != nil {
			t.Fatal(err)
		}
		if slices.Contains(a.NA, "targets[].scoreWeight") != want || slices.Contains(a.NA, "engine") {
			t.Errorf("engine %q: na %v", engine, a.NA)
		}
	}
}

// placelessTape is testscale.TapeEvents with census rows as production
// writes them: an hour release without a country or region, an overlap
// audit without a country; the info kinds have no target.
func placelessTape(networks int) []store.Event {
	out := testscale.TapeEvents(networks)
	for i := range out {
		switch out[i].Kind {
		case "estimate_hour_released":
			out[i].Country, out[i].Region = nil, nil
		case "ip_overlap":
			out[i].Country = nil
		}
	}
	return out
}

// tapeNullsSeen fails unless tape has a row without a country, one without
// a region and one without a target: the walker saw each contract null.
func tapeNullsSeen(t *testing.T, tape []model.TapeEvent) {
	t.Helper()
	var country, region, target bool
	for _, r := range tape {
		country, region, target = country || r.Country == nil, region || r.Region == nil, target || r.Target == nil
	}
	if !country || !region || !target {
		t.Errorf("home tape (%d rows): a null country %v, region %v, target %v", len(tape), country, region, target)
	}
}

// scoreWeightNA checks targets[].scoreWeight the same way on /v1/meta and
// every /v1/targets body: null by contract (in no na) on a target the
// browser overall does not weigh, listed on a browser target without one
// (API-NA-3).
func scoreWeightNA(t *testing.T, meta MetaAnswer, registered map[string]any) {
	t.Helper()
	contract, browserGap := 0, false
	for _, mt := range meta.Targets {
		if mt.ScoreWeight.OK() {
			continue
		}
		browser := model.SV(mt.Engine) == model.EngineBrowser
		browserGap = browserGap || browser
		if !browser {
			contract++
		}
		if slices.Contains(mt.NA, "scoreWeight") != browser {
			t.Errorf("/v1/meta %s (engine %q): na %v", mt.ID, model.SV(mt.Engine), mt.NA)
		}
	}
	if contract == 0 {
		t.Error("/v1/meta: no target without a weight by contract")
	}
	for p, b := range registered {
		if a, ok := b.(*TargetsAnswer); ok && slices.Contains(a.NA, "targets[].scoreWeight") != browserGap {
			t.Errorf("%s: na %v, a browser target without a weight %v", p, a.NA, browserGap)
		}
	}
}

// naFrame is an object with an na around a value, and the value's path
// from it.
type naFrame struct {
	na   map[string]bool
	path string
}

// deeper is frames with each path one key (or []) deeper.
func deeper(frames []naFrame, key string) []naFrame {
	out := make([]naFrame, len(frames))
	for i, f := range frames {
		out[i] = naFrame{f.na, key}
		if f.path != "" && key == "[]" {
			out[i].path = f.path + key
		} else if f.path != "" {
			out[i].path = f.path + "." + key
		}
	}
	return out
}

// naProblems is every null of body that no na around it lists (by its path
// from that object, positions as []) and no contract or score status
// explains, and every listed path that reaches no null or empty value.
func naProblems(t *testing.T, body any, exempt map[string]bool) []string {
	t.Helper()
	g, err := decode(body)
	if err != nil {
		t.Fatal(err)
	}
	var out []string
	var visit func(v any, frames []naFrame)
	visit = func(v any, frames []naFrame) {
		switch x := v.(type) {
		case nil:
			for _, f := range frames {
				if f.na[f.path] || byContract(f.path) || exempt[f.path] {
					return
				}
			}
			out = append(out, "null at "+frames[0].path+" not listed")
		case map[string]any:
			if na, ok := x["na"].([]any); ok {
				f := naFrame{na: map[string]bool{}}
				for _, p := range na {
					s := bracket.ReplaceAllString(p.(string), "[]")
					f.na[s] = true
					if !reachesNull(x, s) {
						out = append(out, s+" listed but has a value")
					}
				}
				frames = append(frames, f)
			}
			for k, child := range x {
				if k != "na" && k != "naReason" && k != "naReasons" {
					visit(child, deeper(frames, k))
				}
			}
		case []any:
			for _, child := range x {
				visit(child, deeper(frames, "[]"))
			}
		}
	}
	visit(g, []naFrame{{na: map[string]bool{}}})
	slices.Sort(out)
	return slices.Compact(out)
}

// naWithoutReason is every path of an na in body that has no reason: no
// naReasons entry and no naReason around it (#994).
func naWithoutReason(t *testing.T, body any) []string {
	t.Helper()
	g, err := decode(body)
	if err != nil {
		t.Fatal(err)
	}
	var out []string
	var visit func(v any, at string)
	visit = func(v any, at string) {
		switch x := v.(type) {
		case map[string]any:
			na, _ := x["na"].([]any)
			reasons, _ := x["naReasons"].(map[string]any)
			for _, p := range na {
				if r, _ := reasons[p.(string)].(string); r == "" && x["naReason"] == nil {
					out = append(out, at+": "+p.(string)+" has no reason")
				}
			}
			for k, child := range x {
				visit(child, at+"."+k)
			}
		case []any:
			for i, child := range x {
				visit(child, at+"["+strconv.Itoa(i)+"]")
			}
		}
	}
	visit(g, "")
	slices.Sort(out)
	return out
}

// byContract reports whether a null is explained without an na: null by
// contract in its entity (a list element's path from it), or a score's
// field its status explains.
func byContract(p string) bool {
	if isScorePart(p) || strings.Contains(p, "scoreStatus.") && strings.HasSuffix(p, ".rankedOf") {
		return true
	}
	for {
		if contractNull[p] || tapeByContract(p) {
			return true
		}
		i := strings.Index(p, "[].")
		if i < 0 {
			return false
		}
		p = p[i+3:]
	}
}

// tapeByContract reports whether p, from an object holding a tape, is a tape
// row's null by contract (tapeContractNull).
func tapeByContract(p string) bool {
	rest, ok := strings.CutPrefix(p, "tape[].")
	field, _, _ := strings.Cut(rest, ".")
	return ok && slices.Contains(tapeContractNull, field)
}

// reachesNull reports whether path (keys and []) reaches a null, or an
// empty list or object, from v.
func reachesNull(v any, path string) bool {
	cur := []any{v}
	for _, key := range strings.Split(strings.ReplaceAll(path, "[]", ".[]"), ".") {
		var next []any
		for _, c := range cur {
			switch x := c.(type) {
			case nil:
				return true
			case []any:
				if len(x) == 0 {
					return true
				}
				if key == "[]" {
					next = append(next, x...)
				}
			case map[string]any:
				if len(x) == 0 {
					return true
				}
				if child, ok := x[key]; ok {
					next = append(next, child)
				}
			}
		}
		cur = next
	}
	for _, c := range cur {
		if c == nil || emptyValue(c) {
			return true
		}
	}
	return false
}
