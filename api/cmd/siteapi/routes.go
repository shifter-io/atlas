package main

import (
	"encoding/json"
	"flag"
	"io"
	"os"

	"github.com/shifter-io/atlas/api/internal/server"
)

// routesCmd prints every GET route with its parameters and the values to ask
// them with (server.Routes), for scripts/api/endpoint_snapshot.py
// (ENDPOINT-COMPARE-1). It reads no database and starts no server.
func routesCmd(args []string) error {
	return writeRoutes(os.Stdout, args)
}

func writeRoutes(w io.Writer, args []string) error {
	fs := flag.NewFlagSet("routes", flag.ContinueOnError)
	fs.Bool("json", true, "print JSON (the only format)")
	if err := fs.Parse(args); err != nil {
		return err
	}
	enc := json.NewEncoder(w)
	enc.SetIndent("", "  ")
	return enc.Encode(server.Routes())
}
