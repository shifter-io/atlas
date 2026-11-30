package build

import (
	"sort"
	"time"

	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
)

// DayScoreBasis is a day's successScore basis (DAY-SCORE-1): the day's card
// target tries, the same rule as the window's successScore (SUCCESS-ALL-8-1).
const DayScoreBasis = "card_targets"

// DayScore is a day's overall success score: the calculation's
// success_overall of the network on that day, ranked among the networks of
// its kind, with the targets it counted (sorted) and the window it covers.
type DayScore struct {
	model.MetricScore
	Basis   string   `json:"basis"`
	Targets []string `json:"targets"`
	// TargetsScored is how many card targets back the score (PARTIAL-RANK-1).
	TargetsScored int         `json:"targetsScored"`
	ScoreWindow   ScoreWindow `json:"scoreWindow"`
}

// ScoreWindow is the span a day's score was computed over (DAYS-SCORE-1):
// the calculation's day, a 24-hour slice of the 30d window counted from the
// window's start, so it starts at the build's time of day, not at midnight.
type ScoreWindow struct {
	Start string `json:"start"`
	End   string `json:"end"`
}

// setRangeScores sets each range's overall success score, Atlas Score trend
// and measurement state, and each day's success score, from the network's
// product of its kind (none without one).
func (a *NetworkAnswer) setRangeScores(sp *snap.Product) {
	if sp == nil {
		return
	}
	for _, r := range Ranges {
		a.Ranges[r.ID].SuccessScore = successScore(sp.Window(r.ID))
		a.Ranges[r.ID].MeasurementState = measurement(sp, r.ID)
		atlas := atlasScoreSpark(sp.Window(r.ID))
		a.Ranges[r.ID].AtlasScoreSpark = &atlas
	}
	a.setDayScores(sp.Days, sp.Window("30d").Period.End)
}

// filedDay is a calculation day's score and the window it covers.
type filedDay struct {
	o      *snap.SuccessOverall
	window ScoreWindow
}

// setDayScores sets days[].successScore from the network's days
// (DAY-SCORE-1), each filed under the UTC date that holds most of its window
// (dayScoreWindow; periodEnd is the 30d window's end, a held one's own); a
// date with no such day, or whose day has no score, keeps none.
func (a *NetworkAnswer) setDayScores(days []snap.Day, periodEnd string) {
	byDay := make(map[string]filedDay, len(days))
	for _, d := range days {
		date, window, ok := dayScoreWindow(d.Start, periodEnd)
		if ok && d.SuccessOverall != nil {
			byDay[date] = filedDay{d.SuccessOverall, window}
		}
	}
	for i := range a.Days {
		f, ok := byDay[a.Days[i].Day]
		if !ok {
			continue
		}
		o := f.o
		targets := make([]string, 0, len(o.Targets))
		for id := range o.Targets {
			targets = append(targets, id)
		}
		sort.Strings(targets)
		a.Days[i].SuccessScore = &DayScore{MetricScore: model.MetricScore{Score: o.Score, Rank: o.Rank, RankedOf: o.RankedOf, Status: o.Status},
			Basis: DayScoreBasis, Targets: targets, TargetsScored: len(targets), ScoreWindow: f.window}
	}
}

// dayScoreWindow is a calculation day's window, from its start to a day
// later (or the 30d window's end, when earlier), and the UTC date holding most
// of it: the date of its middle. A window from 26 Nov 18:10 to 27 Nov 18:10 is
// filed under 27 Nov, one from 26 Nov 06:10 to 27 Nov 06:10 under 26 Nov. Not
// ok when the start is no time.
func dayScoreWindow(start, periodEnd string) (string, ScoreWindow, bool) {
	from, ok := snap.ParseTime(start)
	if !ok {
		return "", ScoreWindow{}, false
	}
	to := from.Add(24 * time.Hour)
	if end, ok := snap.ParseTime(periodEnd); ok && end.After(from) && end.Before(to) {
		to = end
	}
	middle := from.Add(to.Sub(from) / 2).UTC()
	return middle.Format(time.DateOnly), ScoreWindow{Start: JSISO(from), End: JSISO(to)}, true
}

// addSuccessScores sets the scores the build derives (SUCCESS-SCORE-ALL-1):
// the place table of rated and each network answer's top countries'.
func (pg *Pages) addSuccessScores(rated placeRatings) {
	pg.standings = rated.standings()
	pg.scoreCountries()
}
