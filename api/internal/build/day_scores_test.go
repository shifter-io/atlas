package build

import (
	"encoding/json"
	"strconv"
	"testing"

	"github.com/shifter-io/atlas/api/internal/snap"
)

// dayScoresOf is the day rows of dates after setRangeScores on a snapshot
// product (JSON): each row's successScore as JSON.
func dayScoresOf(t *testing.T, product string, dates ...string) map[string]string {
	t.Helper()
	var sp snap.Product
	if err := json.Unmarshal([]byte(product), &sp); err != nil {
		t.Fatal(err)
	}
	a := &NetworkAnswer{Kind: "residential", Ranges: map[string]*RangeTotals{}}
	for _, d := range dates {
		a.Days = append(a.Days, DayRow{Day: d})
	}
	for _, r := range Ranges {
		a.Ranges[r.ID] = &RangeTotals{}
	}
	a.setRangeScores(&sp)
	out := make(map[string]string, len(a.Days))
	for _, d := range a.Days {
		out[d.Day] = jsonString(t, d.SuccessScore)
	}
	return out
}

// A calculation day is a 24-hour slice of the 30d window from the build's
// time of day (DAYS-SCORE-1): a build at 18:10 scores 28 Nov 18:10 to 29 Nov
// 18:10 and 29 Nov 18:10 to the build, which are mostly on 29 and 30 Nov, so
// they are filed there with their windows (not under the dates they start
// on, next to the calendar days' requests). A held 30d window's days are
// filed the same way by their own windows, which end at its frozen end.
func TestDayScoresAreFiledUnderTheDateHoldingMostOfTheirWindow(t *testing.T) {
	t.Parallel()
	day := func(start string, score int) string {
		return `{"start":"` + start + `","success_overall":{"score":` + strconv.Itoa(score) +
			`,"rank":1,"ranked_of":2,"status":"ranked","targets":{"generic_http":9}}}`
	}
	want := func(score int, start, end string) string {
		return `{"score":` + strconv.Itoa(score) + `,"rank":1,"rankedOf":2,"status":"ranked","basis":"card_targets",` +
			`"targets":["generic_http"],"targetsScored":1,"scoreWindow":{"start":"` + start + `","end":"` + end + `"}}`
	}
	cases := []struct {
		name, product string
		want          map[string]string
	}{
		{"measured", `{"windows":{"30d":{"period":{"start":"2026-10-31T18:10:00+00:00","end":"2026-11-30T18:10:00+00:00","hours":720},
		  "standing":{"status":"measured"}}},"days":[` + day("2026-11-28T18:10:00+00:00", 7) + `,` + day("2026-11-29T18:10:00+00:00", 8) + `]}`,
			map[string]string{"2026-11-28": "null",
				"2026-11-29": want(7, "2026-11-28T18:10:00.000Z", "2026-11-29T18:10:00.000Z"),
				"2026-11-30": want(8, "2026-11-29T18:10:00.000Z", "2026-11-30T18:10:00.000Z")}},
		{"held", `{"windows":{"30d":{"period":{"start":"2026-10-21T20:00:00+00:00","end":"2026-11-20T20:00:00+00:00","hours":720},
		  "standing":{"status":"frozen","frozen_since":"2026-11-21T01:00:00+00:00","values_from":"2026-11-20T20:00:00+00:00"}}},
		  "days":[` + day("2026-11-18T20:00:00+00:00", 5) + `,` + day("2026-11-19T20:00:00+00:00", 6) + `]}`,
			map[string]string{"2026-11-18": "null",
				"2026-11-19": want(5, "2026-11-18T20:00:00.000Z", "2026-11-19T20:00:00.000Z"),
				"2026-11-20": want(6, "2026-11-19T20:00:00.000Z", "2026-11-20T20:00:00.000Z")}},
	}
	for _, c := range cases {
		dates := []string{}
		for d := range c.want {
			dates = append(dates, d)
		}
		got := dayScoresOf(t, c.product, dates...)
		for d, w := range c.want {
			if got[d] != w {
				t.Errorf("%s %s: %s, want %s", c.name, d, got[d], w)
			}
		}
	}
}

// A day's window ends a day after its start, or at the 30d window's end when
// earlier; it is filed under the date of its middle (a window from noon under
// its end's date), and a start that is no time has none.
func TestDayScoreWindowEndsADayLaterOrAtTheWindowsEnd(t *testing.T) {
	t.Parallel()
	cases := []struct {
		start, end, date, from, to string
		ok                         bool
	}{
		{"2026-11-26T06:10:00+00:00", "", "2026-11-26", "2026-11-26T06:10:00.000Z", "2026-11-27T06:10:00.000Z", true},
		{"2026-11-26T12:00:00+00:00", "2026-12-20T00:00:00+00:00", "2026-11-27", "2026-11-26T12:00:00.000Z", "2026-11-27T12:00:00.000Z", true},
		{"2026-11-26T13:00:00Z", "2026-11-27T01:00:00Z", "2026-11-26", "2026-11-26T13:00:00.000Z", "2026-11-27T01:00:00.000Z", true},
		{"2026-11-26T13:00:00Z", "2026-11-26T13:00:00Z", "2026-11-27", "2026-11-26T13:00:00.000Z", "2026-11-27T13:00:00.000Z", true},
		{"not a time", "", "", "", "", false},
	}
	for _, c := range cases {
		date, w, ok := dayScoreWindow(c.start, c.end)
		if date != c.date || w.Start != c.from || w.End != c.to || ok != c.ok {
			t.Errorf("%s to %q: %s %+v %v, want %s %s %s %v", c.start, c.end, date, w, ok, c.date, c.from, c.to, c.ok)
		}
	}
}
