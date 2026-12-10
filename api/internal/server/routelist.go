package server

// The route list (ENDPOINT-COMPARE-1): every GET route of the API with the
// parameters it takes and the values to ask it with, printed by
// `siteapi routes --json` for scripts/api/endpoint_snapshot.py. The routes
// are the real mux's; a registered answer's parameters and their allowed
// values come from its own Key, so a new answer is listed with no edit here.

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

// RouteParam is one path or query parameter of a route and what to ask it
// with: Values (fixed codes) or Source, values the API under test lists in its
// own index answers, filled by the snapshot tool (docs/endpoint-snapshot.md).
// A parameter with neither is listed but never varied (free text, a cursor or
// a time).
type RouteParam struct {
	Name   string   `json:"name"`
	Values []string `json:"values,omitempty"`
	Source string   `json:"source,omitempty"`
}

// Route is one GET route: its pattern ("/v1/networks/{slug}/chart"), the
// registered answer that serves it (empty for the built-in routes), its path
// parameters and the query parameters it takes.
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
	"page": {Source: "pages"}, "q": {Source: "query"}, "country": {Source: "countries"},
	"network": {Source: "networks"}, "target": {Source: "targets"}, "limit": {Values: []string{"1", "500"}},
}

// builtin is a route served before the registry: its path parameters and
// the names of its query parameters (values from paramDefaults unless given).
type builtin struct {
	path  []RouteParam
	query []RouteParam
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
	// builtinRoutes is every route served before the registry, by pattern;
	// TestEveryRouteIsListed checks it against the mux and the handlers.
	builtinRoutes = map[string]builtin{
		"/v1/dataset":                      {},
		"/v1/files/{name}":                 {path: []RouteParam{{Name: "name", Source: "dataset-file"}}},
		"/v1/coverage":                     {},
		"/v1/coverage/{slug}":              {path: []RouteParam{{Name: "slug", Source: "coverage"}}},
		versionPath:                        {},
		"/healthz":                         {},
		"/v1/search":                       {query: []RouteParam{{Name: "q", Source: "search"}}},
		build.MethodologyPrefix + "{name}": {path: []RouteParam{{Name: "name", Source: "methodology"}}},
		"/v1/networks":                     {},
		"/v1/countries":                    {},
		"/v1/rankings":                     {query: params("range", "kind")},
		"/v1/networks/{slug}":              {path: slugPath, query: params("kind")},
		"/v1/networks/{slug}/chart":        {path: slugPath, query: params("kind", "range")},
		"/v1/networks/{slug}/coverage":     {path: slugPath, query: params("kind", "range", "q", "country", "page")},
		"/v1/networks/{slug}/places": {path: slugPath, query: append(params("kind", "range", "q", "country", "page"),
			RouteParam{Name: "dimension", Values: []string{"country", "region", "city", "asn"}})},
		"/v1/countries/{cc}":         {path: ccPath},
		"/v1/countries/{cc}/cities":  {path: ccPath, query: params("range", "q", "page")},
		"/v1/countries/{cc}/regions": {path: ccPath, query: params("range", "q", "page")},
		"/v1/places/{dimension}/{key}": {path: []RouteParam{{Name: "dimension", Values: []string{"region", "city"}},
			{Name: "key", Source: "places"}}, query: params("range")},
		"/v1/events": {query: append(params("network", "country", "target", "proxyKind", "limit", "q", "product", "since", "after", "before"),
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
		b := builtinRoutes[pattern]
		r := Route{Pattern: pattern, Path: b.path, Query: withDefaults(b.query)}
		if b.path == nil {
			r.Path = pathParams(pattern) // unlisted: sourceless, so the tool refuses it
		}
		out.Routes = append(out.Routes, r)
	}
	return out
}

var pathVar = regexp.MustCompile(`\{([a-z]+)\}`)

// pathParams is pattern's path parameters, with no values.
func pathParams(pattern string) []RouteParam {
	var out []RouteParam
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

// answerRoute is a registered answer's route: a {slug} is a network (or
// "all"); its query parameters are the names of ParamNames its Key takes,
// each with the values Key allows when it names them.
func answerRoute(a build.PageAnswer, pattern string) Route {
	r := Route{Pattern: pattern, Answer: a.Name, Path: pathParams(pattern), Query: []RouteParam{}}
	for i := range r.Path {
		if r.Path[i].Name == "slug" {
			r.Path[i].Source = "networks"
		}
	}
	for _, name := range ParamNames {
		// A well-formed value no list holds: a Key that takes name refuses
		// it with the values it allows, when it has a list.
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

// keyError is a.Key's error for a request with name=value, "all" in every
// path parameter.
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
