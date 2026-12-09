package build

import (
	"encoding/json"
	"slices"
	"strings"
	"testing"

	"github.com/shifter-io/atlas/api/internal/model"
	"github.com/shifter-io/atlas/api/internal/snap"
)

// VALUE-FILL-1: the value component's filled_targets (a card target with no
// cost in the range, costed from the network's shortest longer range) are
// served on insights.valueAll's row and the range's window figures.
func TestFilledTargetsAreServedWithTheBill(t *testing.T) {
	t.Parallel()
	inputs := vaCarriedInputs(nil, map[string]float64{})
	inputs["filled_targets"] = []map[string]string{{"target": "amazon_pdp", "range": "30d"}}
	e := vaCarried(t, inputs)
	want := []model.FilledTarget{{Target: "amazon_pdp", Range: "30d"}}
	row := homeValueAll(vaContext(e), vaRows("late"), "24h").Rows[0]
	if row.CostPer1k != 1.5 || len(row.MissingTargets) != 0 || !slices.Equal(row.FilledTargets, want) {
		t.Errorf("row %+v", row)
	}
	e.P.Pricing = e.P.ProductMeasurements.Get(valueAllKind).Pricing
	ws := windowStats(e.P, e.Snap[valueAllKind], "24h", vaCards)
	if !slices.Equal(ws.FilledTargetsAllTargets, want) {
		t.Errorf("filledTargetsAllTargets %v", ws.FilledTargetsAllTargets)
	}
}

// Nothing filled, or a payload from before VALUE-FILL-1 (no filled_targets):
// both fields are served as [], never null or absent.
func TestNothingFilledIsAnEmptyList(t *testing.T) {
	t.Parallel()
	for _, filled := range []any{nil, []any{}} {
		inputs := vaCarriedInputs("7d", map[string]float64{})
		if filled != nil {
			inputs["filled_targets"] = filled
		}
		e := vaCarried(t, inputs)
		row := homeValueAll(vaContext(e), vaRows("late"), "24h").Rows[0]
		b, err := json.Marshal(row)
		if err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(string(b), `"filledTargets":[]`) {
			t.Errorf("filled %v: row %s", filled, b)
		}
		e.P.Pricing = e.P.ProductMeasurements.Get(valueAllKind).Pricing
		ws := windowStats(e.P, e.Snap[valueAllKind], "24h", vaCards)
		if b, err = json.Marshal(ws); err != nil || !strings.Contains(string(b), `"filledTargetsAllTargets":[]`) {
			t.Errorf("filled %v: window figures %s (%v)", filled, b, err)
		}
	}
	var unpublished WindowFigures // a payload from before VALUE-ALL-RANK-1: billOver's bill
	unpublished.setAllTargets(2, vaEntry("old", 2, 1, nil).Snap[valueAllKind].Windows["30d"], vaCards, snap.Component{})
	if unpublished.FilledTargetsAllTargets == nil || len(unpublished.FilledTargetsAllTargets) != 0 {
		t.Errorf("unpublished filledTargetsAllTargets %v", unpublished.FilledTargetsAllTargets)
	}
}
