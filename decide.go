package main

// The decisions: no clock, no machine, no files in here. The same rules as in the Python version, checked against its answers
// (testdata/decisions.json.gz).

import (
	"fmt"
	"math"
	"slices"
	"sort"
	"strconv"
	"strings"
)

// The knobs. Memory in GB, time in seconds.
const (
	pollS      = 2
	ceiling    = 6         // never more runs than this, whatever the measurements say
	floorRuns  = 2         // so many runs at once go whatever the estimates say, while the pressure is 1 and swap does not grow
	stepS      = 30.0      // one point of a learned memory curve
	personS    = 5 * 60.0  // a key or the mouse in this time = at the Mac
	tightS     = 10.0      // pressure 2 for this long with more runs than the floor = tight (4 = at once, for any number)
	swapGB     = 1.0       // swap that grew by this much ...
	swapS      = 30.0      // ... in this time = tight
	calmS      = 30.0      // after it was tight, nothing over the floor for this long, and beside others nobody who was stopped
	grantS     = 30.0      // a place given by the hook is held this long for a run that is not seen yet
	stopGapS   = 20.0      // between two stops, so that the first one has shown its effect
	maxStops   = 2         // then the run is not stopped again
	holdS      = 10 * 60.0 // whoever is first in line and waited this long is not passed any more
	mineMax    = 8 * 60    // minutes the person can keep the Mac for in one go
	freshOwner = 60.0      // a waiting owner that did not look for this long is passed over (suspended, not dead)
	ghostS     = 15 * 60.0 // who asks again in this time after its wait was cut off has its old place
	hungS      = 20 * 60.0 // a run whose whole tree used no processor for this long in a row is not counted
	shortMin   = 2.0
	longMin    = 15.0
)

// So long nothing starts beside a run that has the Mac alone, and so long the line stands still for one that waits. The Python version had 20
// minutes: its answers are checked with that (decide_test.go).
var aloneS = 10 * 60.0

// Without a charger nothing heavy starts below this charge in %: what is left is for the person. The Python version went on down to 10, and a
// night of tests emptied the battery.
var emptyAt = 20

const oneAt = 30 // below it one heavy run at a time

// A run that holds less GB is not stopped. The Python version looked at no memory here.
var stopsFrom = 1.0

const (
	release = iota
	short
	normal
	long
)

var class = [...]string{"release", "short", "normal", "long"}

// A class is only a start in the one line by time.
var start = [...]float64{release: -600, short: -1800, normal: 0, long: 0}

// First guess per kind until the recorder knows better: peak GB, cores, minutes.
var guess = map[string][3]float64{"browser": {2.5, 1.5, 3}, "browser-all": {10, 5, 45}, "int": {2.5, 3, 4}, "unit": {2, 2, 2},
	"typecheck": {2, 1.5, .3}, "build": {2, 2, .5}, "install": {1.5, 2, 1}, "check": {6, 5, 12}, "other": {3, 3, 10}}

// Moment is what the decisions know of the machine.
type Moment struct {
	Avail    float64 `json:"avail"`
	Idle     float64 `json:"idle"`
	Swap     float64 `json:"swap"`
	Pressure int     `json:"pressure"`
	Person   bool    `json:"person"`
	Battery  *int    `json:"battery"` // nil at a charger
}

// Run is one entry of the queue.
type Run struct {
	ID      string      `json:"id"`
	State   string      `json:"state"` // waiting, granted, running, stopping, outside
	Pid     int         `json:"pid"`
	Born    uint64      `json:"born"`
	Cwd     string      `json:"cwd"`
	Cmd     string      `json:"cmd"`
	Sum     uint32      `json:"sum"`
	Kind    string      `json:"kind"`
	Project string      `json:"project"`
	Folder  *string     `json:"folder"`
	Label   string      `json:"label"`
	Cls     int         `json:"cls"`
	GB      float64     `json:"gb"`
	Cores   float64     `json:"cores"`
	Min     float64     `json:"min"`
	Known   int         `json:"known"`
	Curve   []float64   `json:"curve"`
	Line    uint32      `json:"line"`
	Lines   []uint32    `json:"lines"`
	Stops   int         `json:"stops"`
	Mem     float64     `json:"mem"`
	CPU     float64     `json:"cpu"`
	Started float64     `json:"started"`
	Asked   float64     `json:"asked"`
	Beat    float64     `json:"beat"`
	Alone   bool        `json:"alone"`
	Had     float64     `json:"had"` // seconds it was on before it was stopped
	Idle    float64     `json:"idle"`
	Once    bool        `json:"once"` // it reads from a pipe or a file: a second start would find nothing
	Tree    [][2]uint64 `json:"tree"`
	Last    [2]float64  `json:"last"` // outside the queue: when its processor time was looked at, and how much it was
}

// Ghost is the place of a wait that was cut off.
type Ghost struct {
	Cwd   string  `json:"cwd"`
	Kind  string  `json:"kind"`
	Asked float64 `json:"asked"`
	Stops int     `json:"stops"`
	Left  float64 `json:"left"`
}

// State is all the queue knows, one file.
type State struct {
	Runs     []*Run       `json:"runs"`
	Ghosts   []Ghost      `json:"ghosts"`
	Swap     [][2]float64 `json:"swap"`
	Since    float64      `json:"since"`
	Tight    float64      `json:"tight"`
	Stopped  float64      `json:"stopped"`
	Swapping bool         `json:"swapping"`
	Open     float64      `json:"open"`
	Still    float64      `json:"still"`
	Orphans  [][2]uint64  `json:"orphans"`
	Mine     float64      `json:"mine"`

	Databases map[string][2]float64 `json:"databases"` // bytes received, since when: a database without traffic is idle
}

func (e *Run) waited(now float64) float64 { return now - e.Asked }
func (e *Run) order() float64             { return e.Asked + start[e.Cls] }

// aloneLeft: seconds for which a run still has the Mac alone; what it had before a stop for memory counts.
func (e *Run) aloneLeft(now float64) float64 {
	if !e.Alone {
		return 0
	}
	return aloneS - e.Had - (now - e.Started)
}

// running: who has a place, all but those that wait and those whose owner has seen them hang.
func (st *State) running() []*Run {
	var on []*Run
	for _, e := range st.Runs {
		if e.State != "waiting" && e.Idle < hungS {
			on = append(on, e)
		}
	}
	return on
}

// inLine: who waits, in the order of the turns, by time. While a project has nothing on, its first run stands before the runs of
// those that have, but passes nobody who has waited ten minutes.
func (st *State) inLine(now float64) []*Run {
	var line []*Run
	for _, e := range st.Runs {
		if e.State == "waiting" && now-e.Beat < freshOwner {
			line = append(line, e)
		}
	}
	sort.SliceStable(line, func(i, j int) bool { return line[i].order() < line[j].order() })
	seen := map[string]bool{} // projects that have a run on, or whose first one is found
	for _, e := range st.running() {
		seen[e.Project] = true
	}
	first, held := map[*Run]bool{}, 0
	for n, e := range line {
		if !seen[e.Project] {
			seen[e.Project], first[e] = true, true
		}
		if e.waited(now) >= holdS {
			held = n + 1
		}
	}
	rest := line[held:]
	sort.SliceStable(rest, func(i, j int) bool { return first[rest[i]] && !first[rest[j]] })
	return line
}

// settles: the plan of a command that is not known yet is a guess. After five minutes it has shown what it takes: of 296 such runs one grew
// past twice its peak so far and 1 GB. gb and curve: the plan it began with, so that a run that grows gets its room back.
func (e *Run) settles(gb float64, curve []float64, peak, minutes float64) {
	if e.Known >= 3 || minutes < 5 {
		return
	}
	most := round(2*peak+1, 2)
	e.GB, e.Curve = min(gb, most), slices.Clone(curve)
	for i, v := range e.Curve {
		e.Curve[i] = min(v, most)
	}
}

// tookAtLeast: a run that was stopped comes back with what it has really held, when that is more than its plan. Else it would be let in
// beside the same others again, and stopped again.
func (e *Run) tookAtLeast(gb float64) {
	if gb > e.GB {
		e.GB, e.Curve = round(gb, 2), nil // no curve: that much all the time
	}
}

// willHold: GB a run holds at this minute of its life by its learned curve, a step to each side taken in; its peak all the time
// while no curve is known.
func (e *Run) willHold(minute float64) float64 {
	if len(e.Curve) == 0 {
		return e.GB
	}
	at := min(int(minute*60/stepS), len(e.Curve)-1)
	return slices.Max(e.Curve[max(0, at-1):min(at+2, len(e.Curve))])
}

// memoryGap: GB e needs and GB the running ones will have grown by, at the worst moment of e's life. Peaks that do not come together
// are not added up.
func memoryGap(e *Run, running []*Run, now float64) (need, growth float64) {
	worst := math.Inf(-1)
	for i := range max(1, min(240, int(e.Min*60/stepS)+1)) {
		t, grown := float64(i)*stepS/60, 0.0
		for _, r := range running {
			grown += max(0, r.willHold((now-r.Started)/60+t)-r.Mem)
		}
		if own := e.willHold(t); own+grown > worst {
			worst, need, growth = own+grown, own, grown
		}
	}
	return
}

// lacks: why e cannot start on top of the floor, "" when it can. 2 GB and a core stay for the person at the Mac, 1 GB when away.
func lacks(e *Run, running []*Run, m Moment, now float64) string {
	keepGB, keepCores := 1.0, 0.0
	if m.Person {
		keepGB, keepCores = 2, 1
	}
	need, growth := memoryGap(e, running, now)
	free, idle := m.Avail-keepGB-growth, m.Idle-keepCores
	for _, r := range running { // a run that is quiet for a moment keeps its claim on its usual cores
		idle -= max(0, r.Cores-r.CPU)
	}
	if need > free {
		return fmt.Sprintf("needs %.1f GB, %.1f free", need, max(free, 0))
	}
	if e.Cores > idle && e.Cls != short {
		return fmt.Sprintf("needs %.1f cores, %.1f idle", e.Cores, max(idle, 0))
	}
	return ""
}

// shareWithAlone keeps the line from standing still for runs that want the Mac alone, however many there are: until Open the others go
// before all of them, since Still nobody could start for one that waits.
func (st *State) shareWithAlone(now float64) {
	if slices.ContainsFunc(st.running(), func(r *Run) bool { return r.aloneLeft(now) > 0 }) {
		st.Open, st.Still = max(now, st.Mine)+holdS, 0
		return
	}
	waits := slices.ContainsFunc(st.inLine(now), func(e *Run) bool { return e.Alone && e.waited(now) >= holdS })
	if st.Mine > now || now < st.Open || !waits {
		st.Still = 0
		return
	}
	if st.Still == 0 {
		st.Still = now
	}
	if now-st.Still >= aloneS {
		st.Open, st.Still = now+holdS, 0
	}
}

// keep: the Mac is for the person until then. What is left of the ten minutes of the others comes after it.
func (st *State) keep(until, now float64) {
	left := max(0, st.Open-max(now, st.Mine))
	st.Mine = until
	if left > 0 {
		st.Open = until + left
	}
}

// next: the id of the run that starts now or "", and why the others wait. The first in line starts; while it does not fit, others that
// fit may pass it for its first ten minutes. A place of the floor always goes to the first in line.
func (st *State) next(m Moment, now float64) (string, map[string]string) {
	line, why := st.inLine(now), map[string]string{}
	if st.Mine > now {
		for _, e := range line {
			why[e.ID] = fmt.Sprintf("the person has the Mac for %.0f min more", math.Ceil((st.Mine-now)/60))
		}
		return "", why
	}
	running := st.running()
	var alone *Run
	var on []string
	for _, r := range running {
		on = append(on, r.Label)
		if alone == nil && r.aloneLeft(now) > 0 {
			alone = r
		}
	}
	most := math.MaxInt // without a charger only so many heavy runs at once
	if m.Battery != nil && *m.Battery < emptyAt {
		most = 0
	} else if m.Battery != nil && *m.Battery < oneAt {
		most = 1
	}
	busy, calm := len(running), now-st.Tight >= calmS
	othersFirst := now < st.Open && slices.ContainsFunc(line, func(e *Run) bool { return !e.Alone })
	for _, e := range line {
		text := ""
		switch {
		case alone != nil:
			text = fmt.Sprintf("%s has the Mac alone, for %.0f min more at most", alone.Label, alone.aloneLeft(now)/60)
		case e.Alone && busy > 0:
			text = "wants the Mac alone, still on: " + strings.Join(on, ", ")
		case e.Alone && othersFirst:
			text = "wants the Mac alone, the others go first now"
		case busy >= most && most == 0:
			text = fmt.Sprintf("on battery, %d%%: nothing heavy starts without a charger", *m.Battery)
		case busy >= most:
			text = fmt.Sprintf("on battery, %d%%: one heavy run at a time", *m.Battery)
		case busy == 0 && m.Pressure < 4: // nothing to wait for
		case m.Pressure >= 2:
			text = fmt.Sprintf("memory pressure %d", m.Pressure)
		case st.Swapping:
			text = "swap grows"
		case !calm && (e.Stops > 0 || busy >= floorRuns):
			text = "the memory was tight a moment ago"
		case busy < floorRuns:
		case busy >= ceiling:
			text = fmt.Sprintf("%d heavy runs, the ceiling is %d", busy, ceiling)
		default:
			text = lacks(e, running, m, now)
		}
		why[e.ID] = text
		if text == "" {
			return e.ID, why
		}
		if e.waited(now) >= holdS && !(e.Alone && othersFirst) {
			for _, x := range line {
				if _, told := why[x.ID]; !told {
					why[x.ID] = fmt.Sprintf("stands behind %s, which has waited %.0f min", e.Label, e.waited(now)/60)
				}
			}
			return "", why
		}
	}
	return "", why
}

// victim: the run to stop, only of those that "run" started: the lowest class, then the one that loses least. Never an unknown command
// (it may not bear a second start), never one that reads from a pipe, never one that was stopped twice, never two at a time. Nor one that
// holds little: that frees nothing, and threw away an hour of tests once.
func (st *State) victim(now float64) *Run {
	if now-st.Stopped < stopGapS {
		return nil
	}
	var v *Run
	for _, e := range st.Runs {
		if e.State == "running" && e.Mem >= stopsFrom && e.Kind != "other" && !e.Once && e.Stops < maxStops &&
			(v == nil || e.Cls > v.Cls || e.Cls == v.Cls && e.Started > v.Started) {
			v = e
		}
	}
	return v
}

// tick is the shared part of every look at the queue: forget the dead, notice that it is tight, choose whom to stop.
func (st *State) tick(m Moment, now float64, alive func(pid int, born uint64) bool) {
	st.Runs = slices.DeleteFunc(st.Runs, func(e *Run) bool { return e.State == "granted" && now-e.Started >= grantS })
	for _, e := range slices.Clone(st.Runs) {
		if e.State != "granted" && !alive(e.Pid, e.Born) {
			st.leave(e, now)
			st.Orphans = append(st.Orphans, e.Tree...) // what a killed owner left behind; whoever looks next ends it
		}
	}
	givenBack := min(st.Mine, now) // nobody could come back to a place while the person had the Mac
	st.Ghosts = slices.DeleteFunc(st.Ghosts, func(g Ghost) bool { return now-max(g.Left, givenBack) >= ghostS })
	st.Swap = slices.DeleteFunc(st.Swap, func(s [2]float64) bool { return now-s[0] < 0 || now-s[0] > swapS })
	st.Swap = append(st.Swap, [2]float64{now, m.Swap})
	if m.Pressure < 2 {
		st.Since = 0
	} else if st.Since == 0 {
		st.Since = now
	}
	least := m.Swap
	for _, s := range st.Swap {
		least = min(least, s[1])
	}
	st.Swapping = m.Swap-least >= swapGB
	if m.Pressure >= 2 || st.Swapping {
		st.Tight = now
	}
	st.shareWithAlone(now)
	// At pressure 2 the floor's runs go on. What came in on top of them is stopped; at 4 or with growing swap any run is.
	if m.Pressure >= 4 || st.Swapping || len(st.running()) > floorRuns && st.Since != 0 && now-st.Since >= tightS {
		if e := st.victim(now); e != nil {
			e.State, st.Stopped = "stopping", now
		}
	}
}

// leave takes a run out of the queue. One that was still waiting may come back to its place.
func (st *State) leave(e *Run, now float64) {
	st.Runs = slices.DeleteFunc(st.Runs, func(r *Run) bool { return r.ID == e.ID })
	if e.State == "waiting" {
		st.Ghosts = append(st.Ghosts, Ghost{e.Cwd, e.Kind, e.Asked, e.Stops, now})
	}
}

// takeGranted takes the place the hook has given for a run out of the state.
func (st *State) takeGranted(its func(*Run) bool) *Run {
	i := slices.IndexFunc(st.Runs, func(g *Run) bool { return g.State == "granted" && its(g) })
	if i < 0 {
		return nil
	}
	g := st.Runs[i]
	st.Runs = slices.Delete(st.Runs, i, i+1)
	return g
}

// enter puts a new request into the queue, or back to the place it had. byRun: "ramqueue run", whose line the hook may have let through
// just now; it goes on with that place, only of the same folder and the same line.
func (st *State) enter(e *Run, now float64, byRun bool) {
	e.State, e.Beat, e.Asked = "waiting", now, now
	var g *Run
	if byRun {
		g = st.takeGranted(func(g *Run) bool { return g.Cwd == e.Cwd && slices.Contains(g.Lines, e.Line) })
	}
	if g != nil {
		e.Asked, e.Stops = g.Asked, g.Stops
	} else if i := slices.IndexFunc(st.Ghosts, func(g Ghost) bool { return g.Cwd == e.Cwd && g.Kind == e.Kind }); i >= 0 {
		e.Asked, e.Stops = st.Ghosts[i].Asked, st.Ghosts[i].Stops
		st.Ghosts = slices.Delete(st.Ghosts, i, i+1)
	}
	st.Runs = append(st.Runs, e)
}

// Record is one line of the recorder.
type Record struct {
	Src     string    `json:"src,omitempty"`
	At      float64   `json:"at"`
	Kind    string    `json:"kind"`
	Project string    `json:"project"`
	Folder  *string   `json:"folder"`
	Cwd     string    `json:"cwd"`
	Cmd     string    `json:"cmd"`
	Sum     uint32    `json:"sum"`
	GB      float64   `json:"gb"`
	Cores   float64   `json:"cores"`
	Min     float64   `json:"min"`
	Curve   []float64 `json:"curve"`
	Exit    *int      `json:"exit"`
	Stopped bool      `json:"stopped"`
}

// Plan is what a run is expected to take.
type Plan struct {
	GB    float64   `json:"gb"`
	Cores float64   `json:"cores"`
	Min   float64   `json:"min"`
	Short bool      `json:"short"`
	Known int       `json:"known"`
	Curve []float64 `json:"curve"`
}

func round(x float64, digits int) float64 {
	v, _ := strconv.ParseFloat(strconv.FormatFloat(x, 'f', digits, 64), 64)
	return v
}

func pick(rs []Record, ok func(Record) bool) []Record {
	var out []Record
	for _, r := range rs {
		if ok(r) {
			out = append(out, r)
		}
	}
	return out
}

func last8(rs []Record) []Record { return rs[max(0, len(rs)-8):] }

func column(rs []Record, of func(Record) float64) []float64 {
	var v []float64
	for _, r := range rs {
		v = append(v, of(r))
	}
	slices.Sort(v)
	return v
}

func gbOf(r Record) float64    { return r.GB }
func coresOf(r Record) float64 { return r.Cores }
func minOf(r Record) float64   { return r.Min }

// estimate: what to plan with. The highest peak of the last runs of the same command (one of sums) in the same folder of the repository;
// else in any folder; else of the commands that look the same once masked (texts); else what three of four runs of its kind stay under.
// Until the command has three runs of its own, never less than the first guess.
func estimate(kind string, sums []uint32, texts []string, project string, records []Record, folder *string) Plan {
	g := guess[kind]
	good := pick(records, func(r Record) bool {
		return r.Kind == kind && !r.Stopped && !(r.Exit != nil && *r.Exit != 0 && r.Min < 0.1)
	})
	here := pick(good, func(r Record) bool { return r.Project == project })
	isSame := func(r Record) bool { return slices.Contains(sums, r.Sum) }
	same := pick(here, isSame)
	few := func(rs []Record) bool { // none, or one or two so small that they may be broken ones
		return len(rs) == 0 || len(rs) < 3 && slices.Max(column(rs, gbOf)) < g[0]
	}
	own := last8(pick(same, func(r Record) bool { return folder != nil && r.Folder != nil && *r.Folder == *folder }))
	if few(own) {
		own = last8(same)
	}
	known := len(own)
	if few(own) {
		alike := pick(here, func(r Record) bool { return slices.Contains(texts, r.Cmd) && !isSame(r) })
		own = append(slices.Clone(own), last8(alike)...)
	}
	pool, part := own, 1.0
	if len(own) == 0 {
		part = 0.75
		if len(here) >= 3 {
			pool = last8(here)
		} else if len(good) >= 3 {
			pool = last8(good)
		} else {
			return Plan{GB: g[0], Cores: g[1], Min: g[2]}
		}
	}
	at := func(of func(Record) float64, part float64) float64 {
		return column(pool, of)[int(float64(len(pool)-1)*part)]
	}
	p := Plan{GB: at(gbOf, part), Cores: at(coresOf, .5), Min: at(minOf, .5), Known: known}
	if known < 3 { // one that was broken off early must not make a whole suite look small
		p.GB, p.Cores, p.Min = max(p.GB, g[0]), max(p.Cores, g[1]), max(p.Min, g[2])
	}
	p.Short = slices.Max(column(pool, minOf)) < shortMin && (known >= 2 || known == 0 && kind == "typecheck")
	for _, s := range shape(pool) {
		p.Curve = append(p.Curve, round(s*p.GB, 1))
	}
	return p
}

// shape: how these runs fill their memory over time, as parts of the peak, the highest of them at each step. nil for fewer than three curves.
func shape(rs []Record) []float64 {
	var curves [][]float64
	longest := 0
	for _, r := range rs {
		if len(r.Curve) == 0 || slices.Max(r.Curve) <= 0 {
			continue
		}
		c, peak := make([]float64, len(r.Curve)), slices.Max(r.Curve)
		for i, v := range r.Curve {
			c[i] = v / peak
		}
		curves, longest = append(curves, c), max(longest, len(c))
	}
	if len(curves) < 3 {
		return nil
	}
	out := make([]float64, longest)
	for i := range out {
		for _, c := range curves {
			out[i] = max(out[i], c[min(i, len(c)-1)])
		}
		out[i] = round(out[i], 2)
	}
	return out
}

func classOf(p Plan, isRelease, repeated bool) int {
	switch {
	case isRelease:
		return release
	case p.Short:
		return short
	case p.Min >= longMin || repeated && p.Min >= shortMin:
		return long
	}
	return normal
}
