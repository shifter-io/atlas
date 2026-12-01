package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"slices"
	"testing"

	"github.com/shifter-io/atlas/api/internal/build"
	"github.com/shifter-io/atlas/api/internal/snap"
	"github.com/shifter-io/atlas/api/internal/store"
	"github.com/shifter-io/atlas/api/internal/testscale"
)

// OVERLAP-EST-6: the build stores, inside each network window's overlap, the
// counted figures and the estimate it served instead of them (for a network
// whose range overlaps a period in which a network that limits our account
// did so). The API serves only the top-level exclusive_share and
// shared_share: the same fields, with no new key.

// The shares the build serves, and the counted ones it keeps beside them.
const (
	servedExclusive, servedShared   = 0.75, 0.25
	countedExclusive, countedShared = 0.123456789, 0.876543211
)

// storedOnly are the keys of the stored blocks that no answer carries.
var storedOnly = []string{"counted", "outside_normal", "outside_normal_limited", "limited", "estimate", "factor"}

// estimatePaths are the answers that serve a network's shares.
var estimatePaths = []string{"/v1/overlap", "/v1/home", "/v1/rankings", "/v1/networks/net00", "/v1/dataset"}

// overlapBlocks are the counted and estimate blocks of one window.
func overlapBlocks() map[string]any {
	return map[string]any{
		"counted": map[string]any{"exclusive_share": countedExclusive, "shared_share": countedShared, "ips": 1000,
			"outside_normal": 600, "outside_normal_limited": 200, "limited": []string{"net-b"}},
		"estimate": map[string]any{"factor": 0.5, "groups": []string{"limit-1"}},
	}
}

// A window's overlap with the stored blocks decodes to its four fields, the
// top-level shares.
func TestAnOverlapWithTheStoredBlocksDecodes(t *testing.T) {
	t.Parallel()
	raw := map[string]any{"exclusive_share": servedExclusive, "shared_share": servedShared, "compared_products": 2,
		"peers": []map[string]any{{"provider": "net-b", "product_id": 2, "shared_ips": 250, "ips_ours": 1000, "ips_theirs": 900}}}
	for k, v := range overlapBlocks() {
		raw[k] = v
	}
	body, err := json.Marshal(map[string]any{"overlap": raw})
	if err != nil {
		t.Fatal(err)
	}
	var w struct {
		Overlap snap.WindowOverlap `json:"overlap"`
	}
	if err := json.Unmarshal(body, &w); err != nil {
		t.Fatal(err)
	}
	o := w.Overlap
	if o.ExclusiveShare.F() != servedExclusive || o.SharedShare.F() != servedShared || o.ComparedProducts.F() != 2 ||
		len(o.Peers) != 1 || o.Peers[0].SharedIps.F() != 250 {
		t.Errorf("decoded %+v", o)
	}
}

// A v4 build whose windows carry the stored blocks serves every answer with
// the same keys as without them, the top-level shares and none of the
// blocks' keys or counted values.
func TestTheStoredOverlapBlocksAreNeverServed(t *testing.T) {
	t.Parallel()
	plain, stored := estimateHandler(t, false), estimateHandler(t, true)
	for _, path := range estimatePaths {
		without, with := servedJSON(t, plain, path), servedJSON(t, stored, path)
		keys, shares := map[string]bool{}, map[string]bool{}
		walkJSON("", with, keys, shares)
		for _, k := range storedOnly {
			if keys[k] {
				t.Errorf("%s serves %q", path, k)
			}
		}
		if shares[fmt.Sprint(countedExclusive)] || shares[fmt.Sprint(countedShared)] {
			t.Errorf("%s serves a counted share: %v", path, shares)
		}
		if path == "/v1/overlap" && !shares[fmt.Sprint(servedExclusive)] {
			t.Errorf("%s does not serve the top-level share: %v", path, shares)
		}
		if a, b := keyPaths(without), keyPaths(with); !slices.Equal(a, b) {
			t.Errorf("%s: the keys differ with the stored blocks\nwithout %v\nwith    %v", path, a, b)
		}
	}
}

// estimateHandler serves a v4 build of two networks whose windows have the
// served shares and, when stored, the counted and estimate blocks too.
func estimateHandler(t *testing.T, stored bool) http.Handler {
	t.Helper()
	shape := testscale.NetworkShape{Shape: testscale.Shape{Networks: 2, Countries: 1, Exits: 3, Tail: 30, CityAsn: 60}, Requested: 2}
	in, err := testscale.Inputs(shape.Shape)
	if err != nil {
		t.Fatal(err)
	}
	head, lists, err := testscale.Networks(in.Snapshot, shape.Requested)
	if err != nil {
		t.Fatal(err)
	}
	if head, err = withOverlap(head, stored); err != nil {
		t.Fatal(err)
	}
	in.Snapshot = &store.SnapshotRow{BuildID: in.Snapshot.BuildID, ContentHash: in.Snapshot.ContentHash, Payload: head}
	if err := in.Snapshot.SetNetworks(lists); err != nil {
		t.Fatal(err)
	}
	res, err := build.Build(in)
	if err != nil {
		t.Fatal(err)
	}
	v, err := RenderVersion(1, res, Options{FilesDir: t.TempDir()})
	if err != nil {
		t.Fatal(err)
	}
	srv := New(&fakeSource{}, Options{})
	srv.current.Store(v)
	return srv.Handler()
}

// withOverlap sets every network window's top-level shares and, when
// stored, adds the counted and estimate blocks beside them.
func withOverlap(head []byte, stored bool) ([]byte, error) {
	var doc map[string]any
	if err := json.Unmarshal(head, &doc); err != nil {
		return nil, err
	}
	for _, n := range doc["networks"].([]any) {
		for _, w := range n.(map[string]any)["windows"].(map[string]any) {
			o := w.(map[string]any)["overlap"].(map[string]any)
			o["exclusive_share"], o["shared_share"], o["compared_products"] = servedExclusive, servedShared, 1
			if stored {
				for k, v := range overlapBlocks() {
					o[k] = v
				}
			}
		}
	}
	return json.Marshal(doc)
}

func servedJSON(t *testing.T, h http.Handler, path string) any {
	t.Helper()
	rec := get(h, path)
	var body any
	if rec.Code != http.StatusOK || json.Unmarshal(rec.Body.Bytes(), &body) != nil {
		t.Fatalf("%s: %d %.300s", path, rec.Code, rec.Body.String())
	}
	return body
}

// walkJSON records every key of v and every value of a share key.
func walkJSON(key string, v any, keys, shares map[string]bool) {
	switch x := v.(type) {
	case map[string]any:
		for k, c := range x {
			keys[k] = true
			walkJSON(k, c, keys, shares)
		}
	case []any:
		for _, c := range x {
			walkJSON(key, c, keys, shares)
		}
	case float64:
		if slices.Contains([]string{"exclusiveShare", "sharedShare", "exclusive_share", "shared_share"}, key) {
			shares[fmt.Sprint(x)] = true
		}
	}
}

// keyPaths is every key path of v, list items as "[]", sorted and unique.
func keyPaths(v any) []string {
	set := map[string]bool{}
	var walk func(prefix string, v any)
	walk = func(prefix string, v any) {
		switch x := v.(type) {
		case map[string]any:
			for k, c := range x {
				set[prefix+"."+k] = true
				walk(prefix+"."+k, c)
			}
		case []any:
			for _, c := range x {
				walk(prefix+"[]", c)
			}
		}
	}
	walk("", v)
	out := make([]string, 0, len(set))
	for k := range set {
		out = append(out, k)
	}
	slices.Sort(out)
	return out
}
