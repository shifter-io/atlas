package server

import (
	"bytes"
	"encoding/json"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"

	"github.com/shifter-io/atlas/api/internal/store"
)

// TestTheSnapshotToolAsksEveryRouteOfTheFixture runs
// scripts/api/endpoint_snapshot.py against this package's real handlers over
// the every-request fixture (one published network, listed in the catalog):
// every route with a value is asked, no request is malformed (400) or fails
// (5xx), and a snapshot compared with itself has no difference. A 404 is a
// variant the fixture has no data for (logged). Skipped without python3.
func TestTheSnapshotToolAsksEveryRouteOfTheFixture(t *testing.T) {
	t.Parallel()
	python, err := exec.LookPath("python3")
	if err != nil {
		t.Skip("no python3")
	}
	_, file, _, _ := runtime.Caller(0)
	script := filepath.Join(filepath.Dir(file), "..", "..", "..", "scripts", "api", "endpoint_snapshot.py")
	s, _ := freshServer(t, newFreshSource(t, store.ProviderRow{Slug: "shifter", Name: "Shifter", Kinds: []string{"residential"},
		FrameworkProvider: sptr("shifter"), Listed: true, Strengths: []string{}, Weaknesses: []string{}}))
	srv := httptest.NewServer(s.Handler())
	defer srv.Close()
	dir := t.TempDir()
	routes, err := json.Marshal(Routes())
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "routes.json"), routes, 0o600); err != nil {
		t.Fatal(err)
	}
	run := func(args ...string) (string, string, int) {
		var out, errs bytes.Buffer
		cmd := exec.Command(python, append([]string{script}, args...)...)
		cmd.Stdout, cmd.Stderr = &out, &errs
		err := cmd.Run()
		if _, ok := err.(*exec.ExitError); err != nil && !ok {
			t.Fatal(err)
		}
		return out.String(), errs.String(), cmd.ProcessState.ExitCode()
	}
	common := []string{"--base", srv.URL, "--routes", filepath.Join(dir, "routes.json"), "--rate", "0", "--retries", "0"}
	plan, _, code := run(append([]string{"snapshot", "--plan"}, common...)...)
	if code != 0 {
		t.Fatalf("plan exits %d:\n%s", code, plan)
	}
	t.Logf("plan:\n%s", plan)
	snap := filepath.Join(dir, "snap")
	out, errs, code := run(append([]string{"snapshot", "--out", snap}, common...)...)
	lines := strings.Split(strings.TrimSpace(out), "\n")
	var summary struct {
		Requests, Variants, Routes, Non2xx int
		NotAsked, Unvaried                 []string
	}
	if err := json.Unmarshal([]byte(lines[len(lines)-1]), &summary); err != nil || code > 1 {
		t.Fatalf("snapshot exits %d (%v):\n%s\n%s", code, err, out, errs)
	}
	t.Logf("%d routes, %d variants asked, %d non-2xx; not asked (no value): %v; never varied: %v",
		summary.Routes, summary.Variants, summary.Non2xx, summary.NotAsked, summary.Unvaried)
	for _, l := range strings.Split(strings.TrimSpace(errs), "\n") {
		if strings.HasPrefix(l, "non-2xx") && !strings.HasPrefix(l, "non-2xx 404:") {
			t.Errorf("%s", l)
		}
	}
	t.Logf("404 (no data in the fixture):\n%s", errs)
	if strings.Contains(out+errs, srv.URL) {
		t.Error("the base URL was printed")
	}
	for _, r := range Routes().Routes {
		if r.Answer != "" && slices.Contains(summary.NotAsked, r.Pattern) {
			t.Errorf("the registered answer %s was not asked", r.Answer)
		}
	}
	if summary.Variants < 3*summary.Routes {
		t.Errorf("asked %d variants of %d routes", summary.Variants, summary.Routes)
	}
	cmp, _, code := run("compare", snap, snap, "--allow-status", "404")
	if code != 0 {
		t.Errorf("a snapshot compared with itself exits %d:\n%s", code, cmp)
	}
}
