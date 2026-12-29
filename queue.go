package main

// From the machine to the queue: what a command will take, which runs are on, and one look at it all.

import (
	"bytes"
	"cmp"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"syscall"
	"time"
)

const (
	askS  = 2 * time.Second // for the folder of a run: git answers in 0.03 s, a dead network folder never
	leftS = 5 * time.Second // what a finished command left behind has this long to end by itself (a cleaner at work)
	waitS = 540             // the hook waits so long, then it refuses. Its timeout in the settings must stay above this
	limit = 2               // heavy runs at once while the queue itself fails
)

// ourName stands before what we say; a wrapper with a name of its own sets RAMQUEUE_NAME.
var ourName = cmp.Or(os.Getenv("RAMQUEUE_NAME"), "ramqueue")

func say(format string, a ...any) { fmt.Fprintf(os.Stderr, "["+ourName+"] "+format+"\n", a...) }

// ---- processes

// canRun: the programs whose command line is read at every look: those that can be a run, start one or be ramqueue itself.
func canRun(comm string) bool {
	switch comm {
	case "node", "go", "sh", "bash", "zsh", "dash", "npm", "pnpm", "ramqueue":
		return true
	}
	return strings.HasPrefix(strings.ToLower(comm), "python")
}

func children(procs map[int]*Proc) map[int][]int {
	kids := make(map[int][]int, len(procs))
	for pid, p := range procs {
		kids[p.Ppid] = append(kids[p.Ppid], pid)
	}
	return kids
}

// family: these processes and all below them.
func family(kids map[int][]int, roots ...int) map[int]bool {
	pids, todo := map[int]bool{}, slices.Clone(roots)
	for len(todo) > 0 {
		pid := todo[len(todo)-1]
		todo = todo[:len(todo)-1]
		if !pids[pid] {
			pids[pid] = true
			todo = append(todo, kids[pid]...)
		}
	}
	return pids
}

func ancestors(pid int, procs map[int]*Proc) []*Proc {
	var up []*Proc
	for p := procs[pid]; p != nil; {
		next := procs[p.Ppid]
		if next == nil || next == p || slices.Contains(up, next) {
			break
		}
		up, p = append(up, next), next
	}
	return up
}

func alive(pid int, born uint64) bool {
	b, _, _, ok := usage(pid)
	return ok && b == born
}

var (
	ours      = regexp.MustCompile(`^\S*ramqueue run\b`) // the process itself, not a shell with these words in its line
	releasing = regexp.MustCompile(`(?i)^\S*(?:python[\d.]*|sh|node) \S*(?:release|deploy|land|merge)[\w-]*\.(?:py|sh|m?js)(?:\s|$)`)
	launcher  = regexp.MustCompile(`^node \S+\.m?js\b.* -- |/(?:pnpm|npm|npx)\b`)
	only      string // tests: only processes with this word in their line count, not what else is on on this Mac
)

// heavyRoots: the heavy runs outside the queue, each once by its outermost process. every: also those of the queue.
func heavyRoots(procs map[int]*Proc, every bool) []int {
	var roots []int
	is := func(p *Proc) bool { return holdsSlot(p) && strings.Contains(p.Args, only) }
	for pid, p := range procs {
		if is(p) && !slices.ContainsFunc(ancestors(pid, procs), func(a *Proc) bool {
			return is(a) || !every && ours.MatchString(a.Args) && strings.Contains(a.Args, only)
		}) {
			roots = append(roots, pid)
		}
	}
	return roots
}

// typed: the outermost node process of a run (pnpm, or a script that is given the command behind a "--"): the command as it was typed.
// npm hides its command line behind a title.
func typed(pid int, procs map[int]*Proc) int {
	for _, up := range ancestors(pid, procs) {
		if !strings.HasPrefix(up.Args, "npm ") && !(up.Comm == "node" && launcher.MatchString(up.Args)) {
			break
		}
		pid = up.Pid
	}
	return pid
}

// ---- requests

// ask runs a command that may never answer: then it is killed and not waited for, stuck in a dead network folder it does not even end.
func ask(limit time.Duration, args ...string) (string, error) {
	var out bytes.Buffer
	cmd := exec.Command(args[0], args[1:]...)
	cmd.Stdout = &out
	if err := cmd.Start(); err != nil {
		return "", err
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	select {
	case err := <-done:
		return out.String(), err
	case <-time.After(limit):
		cmd.Process.Kill()
		return "", errors.New(args[0] + " does not answer")
	}
}

// placeOf: the project, and the folder below the root of its worktree ("" is the root, nil when it is not known). Only git touches the
// folder, not we: a network folder that does not answer holds whoever does.
func placeOf(cwd string) (string, *string) {
	text, err := ask(askS, "git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir", "--show-prefix")
	lines := strings.Split(text, "\n")
	if err != nil || len(lines) < 2 {
		return filepath.Base(cwd), nil
	}
	folder := strings.TrimRight(lines[1], "/")
	return filepath.Base(filepath.Dir(lines[0])), &folder
}

var cdFirst = regexp.MustCompile(`^\s*cd\s+(` + value + `)\s*(?:&&|;|\n)`)

// typedPlace: the folder a typed line runs in, a "cd" at its start is followed, and placeOf it.
func typedPlace(cmd, cwd string) (string, string, *string) {
	cd := cdFirst.FindStringSubmatch(cmd)
	if cd == nil {
		project, folder := placeOf(cwd)
		return cwd, project, folder
	}
	to := quotes.ReplaceAllString(cd[1], "")
	if home, err := os.UserHomeDir(); err == nil && (to == "~" || strings.HasPrefix(to, "~/")) {
		to = home + to[1:]
	}
	if !filepath.IsAbs(to) {
		to = filepath.Join(cwd, to)
	}
	project, folder := placeOf(to)
	if folder == nil {
		if _, err := ask(askS, "test", "-d", to); err != nil { // not there: a variable in it, say
			project, _ = placeOf(cwd)
			to = cwd
		}
	}
	return to, project, folder
}

// request: the queue entry of a command: its kind, class and what it is expected to take. nil when its process is gone.
func request(cmd, cwd string, procs map[int]*Proc, pid int) *Run {
	born, _, _, ok := usage(pid)
	if !ok {
		return nil
	}
	kind, text, now := kindOf(cmd), plain(cmd), clock()
	cwd, project, folder := typedPlace(cmd, cwd)
	known := records(0)
	// the hook sees a whole line, the process list only the run in it. A wrong cut costs a wrong guess, no more
	var sums []uint32
	var texts []string
	for _, part := range splitter.Split(text, -1) {
		sums, texts = append(sums, textSum(part)), append(texts, shown(part))
	}
	plan := estimate(kind, sums, texts, project, known, folder)
	isRelease := slices.ContainsFunc(ancestors(pid, procs), func(p *Proc) bool { return releasing.MatchString(p.Args) })
	repeated := slices.ContainsFunc(known, func(r Record) bool {
		return slices.Contains(sums, r.Sum) && r.Cwd == cwd && now-r.At < 3600 && !r.Stopped
	})
	return &Run{ID: fmt.Sprintf("%d-%.3f", pid, now), Pid: pid, Born: born, Cwd: cwd, Cmd: shown(text), Sum: textSum(text), Kind: kind, Project: project, Folder: folder,
		Label: kind + " of " + filepath.Base(cwd), Cls: classOf(plan, isRelease, repeated), GB: round(plan.GB, 2), Cores: round(plan.Cores, 2), Min: round(plan.Min, 1),
		Known: plan.Known, Curve: plan.Curve, Line: lineSum(cmd), Lines: linesIn(cmd)}
}

// ---- one look

type asked struct {
	pid  int
	born uint64
}

// meter looks at the machine for one process of ramqueue.
type meter struct {
	mac   *Mac
	all   bool // with the command line of every process, for the dashboard
	procs map[int]*Proc
	asked map[asked]*Run // what was asked already about the runs outside the queue; nil: it had ended meanwhile
}

func (m *meter) read() (Moment, error) {
	var now Moment
	if m.mac == nil {
		mac, err := newMac()
		if err != nil {
			return now, err
		}
		m.mac, m.asked = mac, map[asked]*Run{}
	}
	r, err := m.mac.Read()
	if err != nil {
		return now, err
	}
	wanted := canRun
	if m.all {
		wanted = func(string) bool { return true }
	}
	procs, err := m.mac.Processes(wanted)
	if err != nil {
		return now, err
	}
	m.procs = procs
	now = Moment{Avail: r.Avail, Idle: r.Idle, Swap: r.Swap, Pressure: r.Pressure, Person: r.IdleS < personS}
	if r.Battery >= 0 {
		now.Battery = &r.Battery
	}
	if path := os.Getenv("RAMQUEUE_MEASURE"); path != "" { // tests: values in place of the measured ones
		if b, err := os.ReadFile(path); err == nil {
			test := struct {
				*Moment
				Only *string `json:"only"`
			}{&now, &only}
			if err := json.Unmarshal(b, &test); err != nil {
				return now, err
			}
		}
	}
	return now, nil
}

// look: what is free, and the runs beside "ramqueue run". To ask about a new one may take seconds, then the numbers are of before: they are
// read again, and what was answered is kept.
func (m *meter) look() (Moment, map[int]*Run, error) {
	for {
		now, err := m.read()
		if err != nil {
			return now, nil, err
		}
		before := len(m.asked)
		others := m.outsiders()
		if len(m.asked) == before {
			return now, others, nil
		}
	}
}

// outsiders are asked before the lock is taken: a new one takes git and the whole history, and its folder may not answer.
func (m *meter) outsiders() map[int]*Run {
	st, _ := readState()
	known, found := map[int]*Run{}, map[int]*Run{}
	for _, e := range st.Runs {
		if e.State == "outside" {
			known[e.Pid] = e
		}
	}
	for _, root := range heavyRoots(m.procs, false) {
		pid := typed(root, m.procs)
		born, _, _, ok := usage(pid)
		if !ok || found[pid] != nil {
			continue
		}
		e := known[pid]
		if e == nil || e.Born != born {
			key := asked{pid, born}
			was := false
			if e, was = m.asked[key]; !was {
				if e = request(m.procs[pid].Args, cwdOf(pid), m.procs, pid); e != nil {
					e.State, e.Started = "outside", float64(m.procs[pid].Start)/1e6
				}
				m.asked[key] = e
			}
		}
		if e != nil {
			found[pid] = e
		}
	}
	return found
}

// see brings the runs of outsiders into the state, with what each holds now.
func (st *State) see(others map[int]*Run, procs map[int]*Proc, now float64) {
	in := map[int]bool{}
	st.Runs = slices.DeleteFunc(st.Runs, func(e *Run) bool {
		if e.State != "outside" {
			return false
		}
		o := others[e.Pid]
		in[e.Pid] = o != nil && o.Born == e.Born
		return !in[e.Pid]
	})
	for pid, e := range others {
		if !in[pid] {
			st.takeGranted(func(g *Run) bool { return strings.HasPrefix(e.Cwd+"/", g.Cwd+"/") }) // its folder, or one below it
			st.Runs = append(st.Runs, e)
		}
	}
	kids := children(procs)
	for _, e := range st.Runs {
		if e.State != "outside" {
			continue
		}
		var mem, total float64
		for pid := range family(kids, e.Pid) {
			if _, m, c, ok := usage(pid); ok {
				mem, total = mem+m, total+c
			}
		}
		e.Mem = round(mem, 2)
		if e.Last[0] == 0 {
			e.Last = [2]float64{now, total}
		} else if gap := now - e.Last[0]; gap >= 1 {
			if math.Abs(total-e.Last[1])/gap >= .01 {
				e.Idle = 0
			} else { // it may hang; a time without looks (the Mac asleep) counts with one look at most
				e.Idle += min(gap, 5*pollS)
			}
			e.CPU, e.Last = round(max(0, total-e.Last[1])/gap, 2), [2]float64{now, total}
		}
	}
}

// ---- the processes of one run

// tree is a process tree and what it took. Only processes once seen under the root belong to it, by pid and start mark, so a server that
// detached itself is still ours and a reused pid is not.
type tree struct {
	pid                       int
	owned                     map[int]uint64
	t0, peak, mem, cpu, total float64
	last                      [2]float64
	curve                     []float64
	used                      map[int]float64 // processor time of each process
	idle, looked              float64         // seconds in a row without any
}

func newTree(pid int) *tree {
	now := clock()
	t := &tree{pid: pid, owned: map[int]uint64{}, t0: now, last: [2]float64{now, 0}, used: map[int]float64{}, looked: now}
	if born, _, _, ok := usage(pid); ok { // only here: once it has ended, its pid may be somebody else's
		t.owned[pid] = born
	}
	return t
}

func (t *tree) living() []int {
	var on []int
	for pid, born := range t.owned {
		if alive(pid, born) {
			on = append(on, pid)
		}
	}
	return on
}

func (t *tree) look(procs map[int]*Proc, now float64) {
	roots := t.living()
	owned, used := map[int]uint64{}, map[int]float64{}
	mem, total, busy := 0.0, 0.0, 0.0
	for pid := range family(children(procs), roots...) {
		born, m, c, ok := usage(pid)
		if !ok {
			continue
		}
		owned[pid], used[pid] = born, c
		mem, total, busy = mem+m, total+c, busy+max(0, c-t.used[pid]) // a new process counts with all it used
	}
	gap := max(now-t.looked, .001)
	if busy/gap >= .01 {
		t.idle = 0
	} else {
		t.idle += min(gap, 5*pollS)
	}
	t.owned, t.used, t.looked, t.mem, t.peak = owned, used, now, mem, max(t.peak, mem)
	step := max(0, min(int((now-t.t0)/stepS), 239))
	for len(t.curve) <= step {
		t.curve = append(t.curve, round(mem, 1))
	}
	t.curve[step] = max(t.curve[step], round(mem, 1))
	t.total = max(t.total, total)
	if gap := now - t.last[0]; gap >= 1 {
		t.cpu, t.last = max(0, t.total-t.last[1])/gap, [2]float64{now, t.total}
	}
}

func (t *tree) marks() [][2]uint64 {
	var m [][2]uint64
	for pid, born := range t.owned {
		m = append(m, [2]uint64{uint64(pid), born})
	}
	return m
}

func (t *tree) lookAgain(m *meter) {
	if m.mac == nil {
		return
	}
	if procs, err := m.mac.Processes(canRun); err == nil { // else what is known already has to do
		t.look(procs, clock())
	}
}

// kill: SIGTERM to all of it, SIGKILL to what is left after the grace. What the tree starts meanwhile to clean up after itself is not
// disturbed until then.
func (t *tree) kill(m *meter, grace time.Duration) {
	t.lookAgain(m)
	t.signal(syscall.SIGTERM)
	for end := time.Now().Add(grace); time.Now().Before(end) && len(t.living()) > 0; {
		time.Sleep(300 * time.Millisecond)
		t.lookAgain(m)
	}
	t.signal(syscall.SIGKILL)
}

func (t *tree) signal(sig syscall.Signal) {
	for _, pid := range t.living() {
		syscall.Kill(pid, sig)
	}
}

// record writes what a run took. stopped: not the whole run, so nothing is learned from it.
func (t *tree) record(e *Run, src string, exit *int, stopped bool) error {
	took := clock() - t.t0
	return Record{At: math.Round(clock()), Src: src, Kind: e.Kind, Project: e.Project, Folder: e.Folder, Cwd: e.Cwd, Cmd: e.Cmd, Sum: e.Sum, GB: round(t.peak, 2),
		Cores: round(t.total/max(took, 1), 2), Min: round(took/60, 2), Curve: t.curve, Exit: exit, Stopped: stopped}.write()
}

// endLeftBehind ends the processes of a run whose owner was killed, each only if it is still the same one.
func endLeftBehind(marks [][2]uint64) {
	if len(marks) == 0 {
		return
	}
	for _, sig := range []syscall.Signal{syscall.SIGTERM, syscall.SIGKILL} {
		for _, m := range marks {
			if alive(int(m[0]), m[1]) {
				syscall.Kill(int(m[0]), sig)
			}
		}
		if sig == syscall.SIGTERM {
			time.Sleep(2 * time.Second)
		}
	}
}

// ---- a place in the line

// place is one request in the line, of the hook or of "ramqueue run".
type place struct {
	cmd, cwd, to string // to: the state a place turns it into
	alone        bool
	once         bool // it reads from a pipe or a file and cannot be started again
	beside       bool // only asks: takes no place, not even in the line
	meter        meter
	e            *Run
	errors       int
}

// mine: our entry in the state; put in again when the state was lost.
func (p *place) mine(st *State) *Run {
	if i := slices.IndexFunc(st.Runs, func(r *Run) bool { return r.ID == p.e.ID }); i >= 0 {
		p.e = st.Runs[i]
	} else {
		st.Runs = append(st.Runs, p.e)
	}
	return p.e
}

// look: whether it is our turn, else why not. After three errors in a row a simple limit of two runs answers.
func (p *place) look() (bool, string) {
	turn, why, err := p.try()
	if err == nil {
		p.errors = 0
		return turn, why
	}
	if p.errors++; p.errors < 3 {
		return false, err.Error()
	}
	if p.errors == 3 {
		say("the queue failed (%v); the simple limit of %d runs holds", err, limit)
	}
	mac, err := newMac()
	if err == nil {
		var procs map[int]*Proc
		if procs, err = mac.Processes(canRun); err == nil {
			n := len(heavyRoots(procs, true))
			return n < limit, fmt.Sprintf("%d heavy runs already on (limit %d)", n, limit)
		}
	}
	return p.errors*pollS > waitS, err.Error() // macOS does not say what is on: held, but not for ever
}

func (p *place) try() (turn bool, why string, err error) {
	defer func() {
		if r := recover(); r != nil { // a mistake of ours must not let everything through
			turn, err = false, fmt.Errorf("%v", r)
		}
	}()
	now, others, err := p.meter.look()
	if err != nil {
		return false, "", err
	}
	var fresh *Run
	if p.e == nil { // before the lock: its folder may take seconds
		if fresh = request(p.cmd, p.cwd, p.meter.procs, os.Getpid()); fresh == nil {
			return false, "", errors.New("macOS does not know this process")
		}
		fresh.Once = p.once
		if p.alone { // no start in the line: everybody waits for it, however short it is
			fresh.Alone, fresh.Cls = true, max(fresh.Cls, normal)
		}
	}
	var left [][2]uint64
	err = queue(func(st *State) error {
		at := clock()
		st.see(others, p.meter.procs, at)
		st.tick(now, at, alive)
		if fresh != nil {
			st.enter(fresh, at, p.to == "running")
			p.e = fresh
		}
		e := p.mine(st)
		e.Beat = at
		left, st.Orphans = st.Orphans, nil
		id, whys := st.next(now, at)
		if p.beside {
			defer func() { st.Runs = slices.DeleteFunc(st.Runs, func(r *Run) bool { return r.ID == e.ID }) }()
		}
		if id == e.ID {
			e.State, e.Started = p.to, at
			turn = true
			return nil
		}
		line := st.inLine(at)
		if why = whys[e.ID]; why == "" {
			why = "its turn is next"
		}
		why = fmt.Sprintf("place %d of %d (%s): %s", slices.Index(line, e)+1, len(line), class[e.Cls], why)
		return nil
	})
	if err != nil {
		if turn { // nobody was told: it still waits
			p.e.State, p.e.Started = "waiting", 0
		}
		return false, "", err
	}
	endLeftBehind(left)
	return turn, why, nil
}
