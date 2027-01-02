package main

import (
	"bufio"
	"compress/gzip"
	"encoding/json"
	"maps"
	"os"
	"reflect"
	"slices"
	"testing"
)

// The answers of the Python version (branch first-version) to the questions of its own tests and to made-up states.
func TestDecidesLikePython(t *testing.T) {
	was, from, below := aloneS, stopsFrom, emptyAt
	aloneS, stopsFrom, emptyAt = 20*60, 0, 10
	defer func() { aloneS, stopsFrom, emptyAt = was, from, below }()
	raw, err := os.Open("testdata/decisions.json.gz")
	if err != nil {
		t.Fatal(err)
	}
	defer raw.Close()
	z, err := gzip.NewReader(raw)
	if err != nil {
		t.Fatal(err)
	}
	lines, count, wrong := bufio.NewScanner(z), map[string]int{}, 0
	lines.Buffer(nil, 1<<24)
	for lines.Scan() {
		var c struct {
			What, Turn, Kind, Project string
			St, After                 State
			M                         Moment
			Now, Until                float64
			Dead                      []int
			Why                       map[string]string
			E                         *Run
			Run                       bool
			Sums                      []uint32
			Texts                     []string
			Records                   []Record
			Folder                    *string
			Plan                      Plan
		}
		if err := json.Unmarshal(lines.Bytes(), &c); err != nil {
			t.Fatal(err)
		}
		count[c.What]++
		var got, want any = &c.St, &c.After
		switch c.What {
		case "tick":
			c.St.tick(c.M, c.Now, func(pid int, _ uint64) bool { return !slices.Contains(c.Dead, pid) })
		case "next":
			turn, why := c.St.next(c.M, c.Now)
			got, want = []any{turn, why}, []any{c.Turn, c.Why}
			if turn == c.Turn && maps.Equal(why, c.Why) {
				continue
			}
		case "enter":
			c.St.enter(c.E, c.Now, c.Run)
		case "keep":
			c.St.keep(c.Until, c.Now)
		case "estimate":
			got, want = estimate(c.Kind, c.Sums, c.Texts, c.Project, c.Records, c.Folder), c.Plan
		default:
			t.Fatal(c.What)
		}
		a, _ := json.Marshal(got)
		b, _ := json.Marshal(want)
		var x, y any
		json.Unmarshal(a, &x)
		json.Unmarshal(b, &y)
		if !reflect.DeepEqual(empty(x), empty(y)) {
			if wrong++; wrong <= 5 {
				t.Errorf("%s\n go     %s\n python %s", c.What, a, b)
			}
		}
	}
	if err := lines.Err(); err != nil {
		t.Fatal(err)
	}
	t.Log(count, "wrong:", wrong)
	for _, what := range []string{"tick", "next", "enter", "keep", "estimate"} {
		if count[what] == 0 {
			t.Error("no case of", what)
		}
	}
}

// empty makes an empty list and none the same.
func empty(x any) any {
	switch v := x.(type) {
	case []any:
		if len(v) == 0 {
			return nil
		}
		for i := range v {
			v[i] = empty(v[i])
		}
	case map[string]any:
		for k := range v {
			v[k] = empty(v[k])
		}
	}
	return x
}

func TestAloneIsForTenMinutes(t *testing.T) {
	st := &State{Runs: []*Run{{ID: "a", State: "running", Alone: true, Cls: normal}, {ID: "b", State: "waiting", Cls: normal, Beat: 1e4, Asked: 1e4}}}
	free := Moment{Avail: 30, Idle: 12, Pressure: 1}
	for ago, want := range map[float64]string{9 * 60: "", 11 * 60: "b"} {
		st.Runs[0].Started = 1e4 - ago
		if id, why := st.next(free, 1e4); id != want {
			t.Errorf("%v min after its start: next is %q, %v", ago/60, id, why)
		}
	}
}

func TestAStoppedRunAsksForWhatItHeld(t *testing.T) {
	on := &Run{ID: "a", State: "running", Kind: "unit", Cls: normal, GB: 6, Curve: []float64{6}, Started: 1e4 - 60}
	two := &Run{ID: "b", State: "running", Kind: "unit", Cls: normal, GB: 1, Curve: []float64{1}, Started: 1e4 - 60}
	back := &Run{ID: "c", State: "waiting", Kind: "unit", Cls: normal, GB: 3.5, Curve: []float64{3.5, 3.5}, Beat: 1e4, Asked: 1e4 - 60}
	st := &State{Runs: []*Run{on, two, back}}
	free := Moment{Avail: 14, Idle: 12, Pressure: 1} // 7 go to the two that are on
	if id, why := st.next(free, 1e4); id != "c" {
		t.Fatalf("by its plan it fits: %q, %v", id, why)
	}
	back.tookAtLeast(3)
	if back.GB != 3.5 || back.Curve == nil {
		t.Error("less than the plan changes nothing")
	}
	back.tookAtLeast(7.3)
	if id, _ := st.next(free, 1e4); id != "" || back.willHold(0) != 7.3 {
		t.Errorf("it took 7.3 GB and is let in again: %q, %v", id, back.willHold(0))
	}
}

func TestWhoHoldsLittleIsNotStopped(t *testing.T) {
	small := &Run{ID: "small", State: "running", Kind: "unit", Cls: long, Mem: .4, Started: 1}
	big := &Run{ID: "big", State: "running", Kind: "unit", Cls: normal, Mem: 11, Started: 5000}
	if v := (&State{Runs: []*Run{small, big}}).victim(1e4); v != big {
		t.Errorf("%v is stopped", v)
	}
	if v := (&State{Runs: []*Run{small}}).victim(1e4); v != nil {
		t.Errorf("%s is stopped for 0.4 GB", v.ID)
	}
}

func TestBelowTwentyPercentNothingStarts(t *testing.T) {
	st := &State{Runs: []*Run{{ID: "a", State: "waiting", Cls: normal, GB: 1, Beat: 1e4, Asked: 1e4}}}
	for charge, want := range map[int]string{19: "", 20: "a", 29: "a"} {
		if id, why := st.next(Moment{Avail: 30, Idle: 12, Pressure: 1, Battery: &charge}, 1e4); id != want {
			t.Errorf("%d%%: next is %q, %v", charge, id, why)
		}
	}
}

func TestAGuessSettlesAfterFiveMinutes(t *testing.T) {
	plan := []float64{7.66, 7.66}
	for _, c := range []struct {
		known         int
		peak, minutes float64
		want          float64
	}{{0, 1, 4, 7.66}, {0, 1, 6, 3}, {0, 3, 7, 7}, {0, 9, 8, 7.66}, {3, 1, 6, 7.66}} {
		e := &Run{Known: c.known, GB: 3, Curve: []float64{3, 3}} // as an earlier look left it
		if c.known >= 3 || c.minutes < 5 {
			e.GB, e.Curve = 7.66, plan
		}
		if e.settles(7.66, plan, c.peak, c.minutes); e.GB != c.want || e.willHold(c.minutes) != c.want {
			t.Errorf("%+v: %v GB, %v", c, e.GB, e.Curve)
		}
	}
	if plan[0] != 7.66 {
		t.Error("the first plan is lost")
	}
}
