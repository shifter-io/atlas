package main

import (
	"bytes"
	"encoding/json"
	"testing"

	"github.com/shifter-io/atlas/api/internal/server"
)

func TestRoutesPrintsEveryRouteAsJSON(t *testing.T) {
	t.Parallel()
	var out bytes.Buffer
	if err := writeRoutes(&out, []string{"--json"}); err != nil {
		t.Fatal(err)
	}
	var got server.RouteList
	if err := json.Unmarshal(out.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if len(got.Routes) == 0 || len(got.Routes) != len(server.Routes().Routes) || len(got.Ranges) != 3 {
		t.Errorf("printed %d routes, ranges %v", len(got.Routes), got.Ranges)
	}
	if err := writeRoutes(&out, []string{"--bogus"}); err == nil {
		t.Error("an unknown flag was accepted")
	}
}
