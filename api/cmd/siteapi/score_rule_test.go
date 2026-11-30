package main

import (
	"flag"
	"testing"

	"github.com/shifter-io/atlas/api/internal/build"
)

// --score-min-targets sets the targets a ranked success score needs
// (PARTIAL-RANK-1): 8 by default, under 1 refused.
func TestScoreMinTargetsFlag(t *testing.T) {
	defer func() { build.ScoreMinTargets = build.DefaultScoreMinTargets }()
	for _, tc := range []struct {
		args []string
		want int
		ok   bool
	}{{nil, 8, true}, {[]string{"--score-min-targets", "6"}, 6, true}, {[]string{"--score-min-targets", "0"}, 0, false}} {
		var c common
		fs := flag.NewFlagSet("test", flag.ContinueOnError)
		c.register(fs)
		if err := fs.Parse(tc.args); err != nil {
			t.Fatal(err)
		}
		build.ScoreMinTargets = build.DefaultScoreMinTargets
		err := c.scoreRule()
		if (err == nil) != tc.ok || tc.ok && build.ScoreMinTargets != tc.want {
			t.Errorf("%v: %d, %v; want %d, ok %v", tc.args, build.ScoreMinTargets, err, tc.want, tc.ok)
		}
	}
}
