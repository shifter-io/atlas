package server

// The route list (ENDPOINT-COMPARE-1, `siteapi routes --json`): every GET
// route of the mux with its parameters and their values, for
// scripts/api/endpoint_snapshot.py. A registered answer's parameters and
// allowed values come from its own Key: a new answer needs no edit here.

import (
	"errors"
	"io"
	"log/slog"
	"net/http"
	"regexp"
	"strings"

	"github.com/shifter-io/atlas/api/internal/build"
	"github.com/shifter-io/atlas/api/internal/model"
)

// RouteParam is a path or query parameter and its values: fixed codes, or
// Source, a list the snapshot tool reads from the API under test's index
// answers (docs/endpoint-snapshot.md). With neither it is never varied.
type RouteParam struct {
	Name   string   `json:"name"`
	Values []string `json:"values,omitempty"`
	Source string   `json:"source,omitempty"`
}

// Route is a GET route: its pattern, the registered answer that serves it
// (empty for a built-in route) and its path and query parameters.
type Route struct {
	Pattern string       `json:"pattern"`
	Answer  string       `json:"answer,omitempty"`
	Path    []RouteParam `json:"path"`
	Query   []RouteParam `json:"query"`
}

// RouteList is every route, with the ranges and proxy kinds of the API.
type RouteList struct {
	Ranges []string `json:"ranges"`
	Kinds  []string `json:"kinds"`
	Routes []Route  `json:"routes"`
}

// ParamNames is every query parameter name a route may take. A route's
// parameters are those of these names it does not refuse as unknown
// (TestEveryRouteIsListed fails on a sample with another name).
var ParamNames = []string{"after", "before", "country", "dimension", "engine", "event", "kind", "limit", "network",
	"page", "product", "proxyKind", "q", "range", "rating", "since", "status", "target", "verified"}

// paramDefaults are a parameter's values when its route gives no list of its own.
var paramDefaults = map[string]RouteParam{
	"range": {Values: build.RangeIDs}, "kind": {Source: "kinds"}, "proxyKind": {Values: model.ProxyKinds},
	"q": {Source: "query"}, "country": {Source: "countries"},
	"network": {Source: "networks"}, "target": {Source: "targets"}, "limit": {Values: []string{"1", "500"}},
}

func params(names ...string) []RouteParam {
	out := make([]RouteParam, 0, len(names))
	for _, n := range names {
		out = append(out, RouteParam{Name: n})
	}
	return out
}

var (
	slugPath = []RouteParam{{Name: "slug", Source: "networks"}}
	ccPath   = []RouteParam{{Name: "cc", Source: "countries"}}
	// builtinRoutes is every route served before the registry, by pattern
	// (query values from paramDefaults unless given); TestEveryRouteIsListed
	// checks it against the mux.
	builtinRoutes = map[string]Route{
		"/v1/dataset":                      {},
		"/v1/files/{name}":                 {Path: []RouteParam{{Name: "name", Source: "dataset-file"}}},
		"/v1/coverage":                     {},
		"/v1/coverage/{slug}":              {Path: []RouteParam{{Name: "slug", Source: "coverage"}}},
		versionPath:                        {},
		"/healthz":                         {},
		"/v1/search":                       {Query: []RouteParam{{Name: "q", Source: "search"}}},
		build.MethodologyPrefix + "{name}": {Path: []RouteParam{{Name: "name", Source: "methodology"}}},
		"/v1/networks":                     {},
		"/v1/countries":                    {},
		"/v1/rankings":                     {Query: params("range", "kind")},
		"/v1/networks/{slug}":              {Path: slugPath, Query: params("kind")},
		"/v1/networks/{slug}/chart":        {Path: slugPath, Query: params("kind", "range")},
		"/v1/networks/{slug}/coverage":     {Path: slugPath, Query: params("kind", "range", "q", "country", "page")},
		"/v1/networks/{slug}/places": {Path: slugPath, Query: append(params("kind", "range", "q", "country", "page"),
			RouteParam{Name: "dimension", Values: []string{"country", "region", "city", "asn"}})},
		"/v1/countries/{cc}":         {Path: ccPath},
		"/v1/countries/{cc}/cities":  {Path: ccPath, Query: params("range", "q", "page")},
		"/v1/countries/{cc}/regions": {Path: ccPath, Query: params("range", "q", "page")},
		"/v1/places/{dimension}/{key}": {Path: []RouteParam{{Name: "dimension", Values: []string{"region", "city"}},
			{Name: "key", Source: "places"}}, Query: params("range")},
		"/v1/events": {Query: append(params("network", "country", "target", "proxyKind", "limit", "q", "product", "since", "after", "before"),
			RouteParam{Name: "kind", Values: categories}, RouteParam{Name: "event", Values: build.EventCodeNames()})},
	}
)

// Routes is every GET route of the API, in the mux's order.
func Routes() RouteList {
	s := New(nil, Options{Logger: slog.New(slog.NewTextHandler(io.Discard, nil))})
	registered := map[string]build.PageAnswer{}
	for _, a := range build.Answers() {
		registered[a.Route] = a
	}
	out := RouteList{Ranges: build.RangeIDs, Kinds: model.ProxyKinds}
	for _, p := range s.routes().patterns {
		pattern, ok := strings.CutPrefix(p, "GET ")
		if !ok {
			continue // "/": the not-found and method answers
		}
		if a, ok := registered[p]; ok {
			out.Routes = append(out.Routes, answerRoute(a, pattern))
			continue
		}
		r := builtinRoutes[pattern]
		r.Pattern, r.Query = pattern, withDefaults(r.Query)
		if r.Path == nil {
			r.Path = pathParams(pattern) // no values: the test fails, the tool asks none
		}
		out.Routes = append(out.Routes, r)
	}
	return out
}

var pathVar = regexp.MustCompile(`\{([a-z]+)\}`)

func pathParams(pattern string) []RouteParam {
	out := []RouteParam{} // never null in the JSON: the tool iterates it
	for _, m := range pathVar.FindAllStringSubmatch(pattern, -1) {
		out = append(out, RouteParam{Name: m[1]})
	}
	return out
}

func withDefaults(ps []RouteParam) []RouteParam {
	out := []RouteParam{}
	for _, p := range ps {
		if p.Values == nil && p.Source == "" {
			d := paramDefaults[p.Name]
			p.Values, p.Source = d.Values, d.Source
		}
		out = append(out, p)
	}
	return out
}

// answerRoute is a registered answer's route: a {slug} is a network; its
// query parameters are the names of ParamNames its Key takes, each with the
// values Key allows (for a well-formed value no list holds) when it has a list.
func answerRoute(a build.PageAnswer, pattern string) Route {
	r := Route{Pattern: pattern, Answer: a.Name, Path: pathParams(pattern), Query: []RouteParam{}}
	for i := range r.Path {
		if r.Path[i].Name == "slug" {
			r.Path[i].Source = "networks"
		}
	}
	for _, name := range ParamNames {
		var bad build.APIError
		err := keyError(a, pattern, name, "zz0")
		if errors.As(err, &bad) && bad.Code == build.ErrUnknownParameter {
			continue
		}
		p := withDefaults([]RouteParam{{Name: name}})[0]
		if allowed, ok := bad.Params["allowed"].([]string); ok && bad.Code == build.ErrInvalidParameter && bad.Params["name"] == name {
			p.Values, p.Source = allowed, ""
		}
		r.Query = append(r.Query, p)
	}
	return r
}

// keyError is a.Key's error for name=value, "all" in every path parameter.
func keyError(a build.PageAnswer, pattern, name, value string) error {
	path := pathVar.ReplaceAllString(pattern, "all")
	req, err := http.NewRequest(http.MethodGet, path+"?"+name+"="+value, nil)
	if err != nil {
		return err
	}
	for _, p := range pathParams(pattern) {
		req.SetPathValue(p.Name, "all")
	}
	_, err = a.Key(req)
	return err
}
