package server

import (
	"encoding/json"
	"net/url"
	"slices"
	"strings"
	"testing"

	"github.com/shifter-io/atlas/api/internal/build"
)

// TestEveryRouteIsListed (ENDPOINT-COMPARE-1): the route list holds every GET
// route of the mux and every registered answer, no stale built-in entry, and
// a value source for every path parameter. A new answer is listed by its Key
// alone; a new built-in route fails here until builtinRoutes lists it.
func TestEveryRouteIsListed(t *testing.T) {
	t.Parallel()
	list := Routes()
	listed := map[string]Route{}
	for _, r := range list.Routes {
		listed[r.Pattern] = r
	}
	for _, p := range newTestServer(t, &fakeSource{}).routes().patterns {
		if pattern, ok := strings.CutPrefix(p, "GET "); ok {
			if _, ok := listed[pattern]; !ok {
				t.Errorf("the route %s is not listed", pattern)
			}
		}
	}
	for pattern := range builtinRoutes {
		if r, ok := listed[pattern]; !ok || r.Answer != "" {
			t.Errorf("builtinRoutes lists %s, which the mux does not route before the registry", pattern)
		}
	}
	for _, a := range build.Answers() {
		r, ok := listed[strings.TrimPrefix(a.Route, "GET ")]
		if !ok || r.Answer != a.Name {
			t.Errorf("the answer %s is not listed (%+v)", a.Name, r)
		}
		checkSamples(t, a, r)
	}
	for _, r := range list.Routes {
		for _, p := range r.Path {
			if p.Source == "" && len(p.Values) == 0 {
				t.Errorf("%s: path parameter %s has no values: add the route to builtinRoutes", r.Pattern, p.Name)
			}
		}
	}
	if !slices.Equal(list.Ranges, build.RangeIDs) || len(list.Kinds) != 4 {
		t.Errorf("ranges %v, kinds %v", list.Ranges, list.Kinds)
	}
}

// checkSamples fails when a sample of a uses a parameter its route does not
// list, or a value outside a listed parameter's values.
func checkSamples(t *testing.T, a build.PageAnswer, r Route) {
	t.Helper()
	byName := map[string]RouteParam{}
	for _, p := range r.Query {
		byName[p.Name] = p
	}
	for _, s := range a.Samples {
		u, err := url.Parse(s)
		if err != nil {
			t.Fatal(err)
		}
		for name, values := range u.Query() {
			p, ok := byName[name]
			switch {
			case !ok:
				t.Errorf("%s: sample %s uses %s, which the route list does not hold", a.Name, s, name)
			case len(p.Values) > 0 && !slices.Contains(p.Values, values[0]):
				t.Errorf("%s: sample %s: %s=%s is outside the listed %v", a.Name, s, name, values[0], p.Values)
			}
		}
	}
}

// TestEveryListedParameterIsTaken asks every route with each name of
// ParamNames: a listed one is never refused as unknown, any other always is.
func TestEveryListedParameterIsTaken(t *testing.T) {
	t.Parallel()
	h := newTestServer(t, &fakeSource{}).Handler()
	for _, r := range Routes().Routes {
		path := r.Pattern
		for _, p := range r.Path {
			path = strings.Replace(path, "{"+p.Name+"}", samplePathValue(p), 1)
		}
		takes := map[string]bool{}
		for _, p := range r.Query {
			takes[p.Name] = true
		}
		for _, name := range ParamNames {
			rec := get(h, path+"?"+url.Values{name: {"x"}}.Encode())
			var body struct {
				Error build.APIError `json:"error"`
			}
			_ = json.Unmarshal(rec.Body.Bytes(), &body)
			if unknown := body.Error.Code == build.ErrUnknownParameter; unknown == takes[name] {
				t.Errorf("%s?%s=x: %d %s, listed %v", path, name, rec.Code, rec.Body, takes[name])
			}
		}
	}
}

// samplePathValue is a well-formed value for a path parameter: its first
// listed value, a country code, else "all".
func samplePathValue(p RouteParam) string {
	switch {
	case len(p.Values) > 0:
		return p.Values[0]
	case p.Name == "cc":
		return "AA"
	}
	return "all"
}
