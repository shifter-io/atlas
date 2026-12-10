package main

import (
	"encoding/json"
	"errors"
	"io"

	"github.com/shifter-io/atlas/api/internal/server"
)

// writeRoutes prints every GET route with its parameters and their values
// (server.Routes) as JSON, for scripts/api/endpoint_snapshot.py
// (ENDPOINT-COMPARE-1). It reads no database and starts no server.
func writeRoutes(w io.Writer, args []string) error {
	if len(args) > 1 || len(args) == 1 && args[0] != "--json" {
		return errors.New("usage: siteapi routes [--json]")
	}
	enc := json.NewEncoder(w)
	enc.SetIndent("", "  ")
	return enc.Encode(server.Routes())
}
