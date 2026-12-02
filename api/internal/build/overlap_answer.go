package build

import (
	"math"
	"net/http"
	"sort"

	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
)

// /v1/overlap?kind=&range= (api/answers/overlap.md): every network of a kind
// with its pool basis, exclusivity and its score, ownership label, likely
// upstream and every pair, and the kind's market duplication, for one range.

func init() {
	RegisterAnswer(PageAnswer{
		Name:      "overlap",
		Build:     buildOverlap,
		Route:     "GET /v1/overlap",
		Key:       overlapKey,
		InDataset: true,
		Request:   func(p string) string { return queryRequest(p, "/v1/overlap", "kind", "range") },
		Samples: []string{"/v1/overlap", "/v1/overlap?range=24h", "/v1/overlap?kind=residential&range=7d",
			"/v1/overlap?kind=residential&range=30d"},
	})
}

// OverlapAnswer is one kind and range of /v1/overlap.
type OverlapAnswer struct {
	GeneratedAt string           `json:"generatedAt"`
	Kind        string           `json:"kind"`
	Range       string           `json:"range"`
	Networks    []OverlapNetwork `json:"networks"`
	Market      OverlapMarket    `json:"market"`
	// NAList lists the market's nulls; each network has its own.
	NAList
}

// OverlapNetwork is one network's pool against the other networks of its kind.
type OverlapNetwork struct {
	Slug string `json:"slug"`
	Name string `json:"name"`
	// PoolIps is the range's uniqueIps by the hour formula, else the
	// observed pool; PoolBasis names it (EXCLUSIVE-ESTIMATE-1).
	PoolIps   Num       `json:"poolIps"`
	PoolBasis model.Str `json:"poolBasis"`
	// ObservedPoolIps is the measured pool the shares were computed on.
	ObservedPoolIps Num `json:"observedPoolIps"`
	ExclusiveShare  Num `json:"exclusiveShare"`
	SharedShare     Num `json:"sharedShare"`
	// ExclusiveIps is PoolIps × ExclusiveShare, ObservedExclusiveIps
	// ObservedPoolIps × ExclusiveShare, both rounded.
	ExclusiveIps         Num `json:"exclusiveIps"`
	ObservedExclusiveIps Num `json:"observedExclusiveIps"`
	// ExclusiveScore is ExclusiveIps on the 1-10 scale among the networks of
	// the kind (exclusiveScores); null without ExclusiveIps.
	ExclusiveScore *model.MetricScore `json:"exclusiveScore"`
	Label          model.Str          `json:"label"`
	LikelyUpstream *OverlapUpstream   `json:"likelyUpstream"`
	Peers          []OverlapPeer      `json:"peers"`
	// SuccessScore is the network's overall success score in the range;
	// null when the snapshot has none.
	SuccessScore *model.SuccessScore `json:"successScore"`
	// MeasurementState is the network's measurement in the range
	// (STANDING-FREEZE-1): a held network's row is marked held, its
	// valuesAsOf the cutoff of its held values (CHART-HELD-1). It keeps its
	// place in the exclusive score: see overlap.md, "Held networks".
	MeasurementState Measurement `json:"measurementState"`
	NAList
	// ran: the window holds a run of the network (its nulls' reason).
	ran bool
}

// Pool bases: where a network's poolIps comes from.
const (
	// PoolBasisUnique: the range's uniqueIps, the hour formula's
	// (estimatedIps): the pool every other answer shows. Its name never
	// says so (K8).
	PoolBasisUnique = "unique_ips"
	// PoolBasisOverlap: the overlap rows' ips_ours, the measured pool the
	// shares were computed on, for a window without the hour formula.
	PoolBasisOverlap = "overlap_ips_ours"
	// PoolBasisWindow: the window's measured pool.unique_ips, for a network
	// with no pair to read ips_ours from and no hour formula.
	PoolBasisWindow = "window_unique_ips"
)

const overlapDefaultKind = "residential"

func overlapPath(kind, rangeID string) string { return "/v1/overlap/" + kind + "/" + rangeID }

func overlapKey(r *http.Request) (string, error) {
	q, err := Query(r, "kind", "range")
	if err != nil {
		return "", err
	}
	kind, err := QueryKind(q, overlapDefaultKind)
	if err != nil {
		return "", err
	}
	rangeID, err := QueryRange(q)
	if err != nil {
		return "", err
	}
	return overlapPath(kind, rangeID), nil
}

// buildOverlap is every measured kind's body per range, and residential's
// always (empty without a snapshot), so the default request answers.
func buildOverlap(c *Context) (map[string]any, error) {
	kinds := map[string]bool{overlapDefaultKind: true}
	for _, e := range c.Entries {
		for k := range e.Snap {
			kinds[k] = true
		}
	}
	out := map[string]any{}
	for kind := range kinds {
		for _, r := range Ranges {
			ans := OverlapFor(c, kind, r.ID)
			if err := ans.listNA(); err != nil {
				return nil, err
			}
			out[overlapPath(kind, r.ID)] = ans
		}
	}
	return out, nil
}

// OverlapFor is the kind's overlap in one range: every network measured in
// that kind, in catalog order, and their market.
func OverlapFor(c *Context, kind, rangeID string) *OverlapAnswer {
	ans := &OverlapAnswer{GeneratedAt: c.GeneratedAt, Kind: kind, Range: rangeID, Networks: []OverlapNetwork{}}
	byID := map[int]*entry{}
	for _, e := range c.Entries {
		if sp := e.Snap[kind]; sp != nil {
			byID[int(sp.ProductID.F())] = e
		}
	}
	pairs := kindPairs(c.Snapshot, byID, kind, rangeID)
	for _, e := range c.Entries {
		if sp := e.Snap[kind]; sp != nil {
			n := overlapNetwork(e, sp.Window(rangeID), pairs[int(sp.ProductID.F())])
			n.MeasurementState = measurement(sp, rangeID)
			ans.Networks = append(ans.Networks, n)
		}
	}
	exclusiveScores(ans.Networks)
	ans.Market = MarketOverlap(ans.Networks, kindFleetDistinct(c.Snapshot, kind, rangeID))
	return ans
}

// networkPairs is one network's pairs in a range and its ips_ours.
type networkPairs struct {
	peers []OverlapPeer
	ours  Num
}

// kindPairs reads the snapshot's overlap rows of the range between two of
// the kind's networks (byID: by product id), from both sides. A v4 build's
// rows are its networks' windows[r].overlap.peers (store/network.go), one
// per pair: each side then reads its own window's peer row (ownPeerRows),
// so the two sides may carry different counts. Without one (older payloads,
// group windows) both sides read the pair's one row, mirrored.
func kindPairs(s *snap.Snapshot, byID map[int]*entry, kind, rangeID string) map[int]*networkPairs {
	out := map[int]*networkPairs{}
	if s == nil {
		return out
	}
	own := ownPeerRows(byID, kind, rangeID)
	side := func(id, other int, shared, ours, theirs Num) {
		if p, ok := own[id][other]; ok {
			shared, ours, theirs = p.SharedIps, p.IpsOurs, p.IpsTheirs
		}
		np := out[id]
		if np == nil {
			np = &networkPairs{ours: nan}
			out[id] = np
		}
		if !np.ours.OK() {
			np.ours = ours
		}
		o := byID[other].P
		np.peers = append(np.peers, OverlapPeer{Slug: o.Slug, SharedIps: shared, ShareOfOurs: share(shared, ours),
			ShareOfTheirs: share(shared, theirs), name: o.Name, observed: shared})
	}
	seen := map[[2]int]bool{}
	for _, r := range s.Overlap {
		a, b := int(r.ProductA.F()), int(r.ProductB.F())
		ea, eb := byID[a], byID[b]
		pair := [2]int{min(a, b), max(a, b)}
		if r.Window != rangeID || ea == nil || eb == nil || a == b || r.Cohort != ea.Snap[kind].Cohort || seen[pair] {
			continue
		}
		seen[pair] = true
		side(a, b, r.SharedIps, r.IpsA, r.IpsB)
		side(b, a, r.SharedIps, r.IpsB, r.IpsA)
	}
	for _, np := range out {
		sort.SliceStable(np.peers, func(i, j int) bool {
			pi, pj := np.peers[i], np.peers[j]
			return pi.SharedIps > pj.SharedIps || pi.SharedIps == pj.SharedIps && pi.Slug < pj.Slug
		})
	}
	return out
}

// ownPeerRows is each network's own peer rows in the range (ownPeers), by
// its product id. Empty for windows without peers.
func ownPeerRows(byID map[int]*entry, kind, rangeID string) map[int]map[int]snap.OverlapPeer {
	out := map[int]map[int]snap.OverlapPeer{}
	for id, e := range byID {
		if own := ownPeers(e.Snap[kind], rangeID); own != nil {
			out[id] = own
		}
	}
	return out
}

// ownPeers is a network's own peer rows of a window (a v4 window's
// overlap.peers) by the peer's product id, the first row per peer; nil
// without peers (older payloads, group windows).
func ownPeers(sp *snap.Product, window string) map[int]snap.OverlapPeer {
	var out map[int]snap.OverlapPeer
	for _, p := range sp.Window(window).Overlap.Peers {
		if !p.ProductID.OK() {
			continue
		}
		if out == nil {
			out = map[int]snap.OverlapPeer{}
		}
		if _, dup := out[int(p.ProductID.F())]; !dup {
			out[int(p.ProductID.F())] = p
		}
	}
	return out
}

// share is part of whole, NaN when whole is unknown or zero.
func share(part, whole Num) Num {
	if !part.OK() || !whole.OK() || whole <= 0 {
		return nan
	}
	return part / whole
}

// overlapNetwork is e's row from its window and its pairs (nil: no pair).
// The shares stay the measured ones; every IP count is on poolIps, the
// range's uniqueIps by the hour formula when the window has it
// (EXCLUSIVE-ESTIMATE-1). The overlap is counted per network, not per
// country, so the network's share scales the network's estimate.
func overlapNetwork(e *entry, w snap.Window, np *networkPairs) OverlapNetwork {
	n := OverlapNetwork{Slug: e.P.Slug, Name: e.P.Name, ExclusiveShare: w.Overlap.ExclusiveShare,
		SharedShare: w.Overlap.SharedShare, Peers: []OverlapPeer{}, ObservedPoolIps: nan, SuccessScore: successScore(w), ran: ranIn(w)}
	switch {
	case np != nil && np.ours.OK():
		n.ObservedPoolIps, n.PoolBasis = np.ours, model.S(PoolBasisOverlap)
	case w.Pool.UniqueIps.OK():
		n.ObservedPoolIps, n.PoolBasis = w.Pool.UniqueIps, model.S(PoolBasisWindow)
	}
	n.PoolIps = n.ObservedPoolIps
	if est := estimatedIps(w); est.OK() {
		n.PoolIps, n.PoolBasis = est, model.S(PoolBasisUnique)
	}
	if np != nil {
		n.Peers = peersOn(np.peers, n.PoolIps)
	}
	n.ExclusiveIps, n.ObservedExclusiveIps = ofPool(n.PoolIps, n.ExclusiveShare), ofPool(n.ObservedPoolIps, n.ExclusiveShare)
	n.Label = OwnershipLabel(n.ExclusiveShare, n.SharedShare)
	n.LikelyUpstream = LikelyUpstream(n.Peers)
	return n
}

// ofPool is share of pool, rounded; NaN when either is unknown.
func ofPool(pool, share Num) Num {
	if !pool.OK() || !share.OK() {
		return nan
	}
	return Num(math.Round(pool.F() * share.F()))
}

// peersOn is peers with each sharedIps on our pool: shareOfOurs × pool,
// rounded. The order and the shares stay the measured pair's.
func peersOn(peers []OverlapPeer, pool Num) []OverlapPeer {
	out := make([]OverlapPeer, len(peers))
	for i, p := range peers {
		if v := ofPool(pool, p.ShareOfOurs); v.OK() {
			p.SharedIps = v
		}
		out[i] = p
	}
	return out
}
