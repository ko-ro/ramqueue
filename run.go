package main

// "ramqueue run": waits for a place, runs one command, stops and starts it again when the memory is tight.

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"os/signal"
	"slices"
	"strings"
	"syscall"
	"time"
)

type runner struct {
	argv   []string
	place  place
	got    chan os.Signal
	sig    syscall.Signal // the signal that ends us, 0: none yet
	tree   *tree          // the processes of the attempt that is on
	began  *Run           // the plan that attempt began with
	toldAt time.Time
	told   string
}

func run(argv []string, alone bool) int {
	if os.Getenv("RAMQUEUE_RUN") != "" { // inside a run that has its place already
		if alone {
			say("inside a run that has its place already: --alone changes nothing here")
		}
		path, err := exec.LookPath(argv[0])
		if err == nil {
			err = syscall.Exec(path, argv, os.Environ())
		}
		say("%v", err)
		return 127
	}
	cwd, _ := os.Getwd()
	words := make([]string, len(argv))
	for i, w := range argv {
		words[i] = quote(w)
	}
	r := &runner{argv: argv, place: place{cmd: strings.Join(words, " "), cwd: cwd, to: "running", alone: alone, once: readsInput()}, got: make(chan os.Signal, 4)}
	for _, s := range []os.Signal{syscall.SIGTERM, syscall.SIGINT, syscall.SIGHUP} {
		if !signal.Ignored(s) { // nohup, or a job of a script: it stays ignored
			signal.Notify(r.got, s)
		}
	}
	defer r.leave()
	for {
		if !r.wait() {
			return 128 + int(r.sig)
		}
		if code := r.attempt(); code >= 0 {
			return code
		}
	}
}

// quote writes a word as a shell reads it.
func quote(w string) string {
	if w != "" && !strings.ContainsFunc(w, func(c rune) bool { return c >= 128 || !isWord(byte(c)) && !strings.ContainsRune("@%+=:,./-", c) }) {
		return w
	}
	return "'" + strings.ReplaceAll(w, "'", "'\"'\"'") + "'"
}

// readsInput: stdin is a pipe, a socket or a file: what the first attempt reads is gone for a second one.
func readsInput() bool {
	i, err := os.Stdin.Stat()
	return err == nil && (i.Mode().IsRegular() || i.Mode()&(os.ModeNamedPipe|os.ModeSocket) != 0)
}

// pause until the next look; ends early with a signal or the command.
func (r *runner) pause(ended <-chan struct{}) {
	select {
	case s := <-r.got:
		r.sig = s.(syscall.Signal)
	case <-ended:
	case <-time.After(pollS * time.Second):
	}
}

// wait for the place; false when a signal came first.
func (r *runner) wait() bool {
	for r.sig == 0 {
		ok, why := r.place.look()
		if ok {
			return true
		}
		if where, _, _ := strings.Cut(why, ":"); r.told != where || time.Since(r.toldAt) > 5*time.Minute {
			r.told, r.toldAt = where, time.Now()
			if strings.Contains(why, "GB") {
				why += "; ramqueue status shows what holds memory for nothing"
			}
			say("waits, %s", why)
		}
		r.pause(nil)
	}
	return false
}

// attempt runs the command once: its exit code, or -1 when it was stopped and waits again.
func (r *runner) attempt() int {
	before, _ := os.Stdout.Stat()
	cmd := exec.Command(r.argv[0], r.argv[1:]...)
	cmd.Stdin, cmd.Stdout, cmd.Stderr = os.Stdin, os.Stdout, os.Stderr
	cmd.Env = append(os.Environ(), "RAMQUEUE_RUN=1") // a "ramqueue run" inside it does not wait again
	// the same process group: whoever kills the caller's group reaches the command too
	if err := cmd.Start(); err != nil {
		var inner *exec.Error
		if errors.As(err, &inner) {
			err = inner.Err
		}
		say("%s: %v", r.argv[0], err)
		return 127
	}
	ended := make(chan struct{})
	go func() { cmd.Wait(); close(ended) }()
	over := func() bool {
		select {
		case <-ended:
			return true
		default:
			return false
		}
	}
	p, t := &r.place, newTree(cmd.Process.Pid)
	r.tree, r.began = t, nil
	stop, hard, blind, beside := false, false, p.e == nil || p.errors > 0, map[string]bool{}
	for !over() && r.sig == 0 && !stop {
		var err error
		if stop, hard, err = r.look(beside); err != nil { // nothing in here may end a running test
			blind = true
		}
		if !stop {
			r.pause(ended)
		}
	}
	if r.sig != 0 {
		t.kill(&p.meter, graceS)
		return 128 + int(r.sig)
	}
	if stop && !over() {
		grace := time.Duration(graceS)
		if hard {
			grace = 5 * time.Second
		}
		t.kill(&p.meter, grace)
		<-ended
		text := fmt.Sprintf("stopped for memory after %.1f min (stop %d of %d), starts again by itself: what it printed until here is not a test result",
			(clock()-t.t0)/60, p.e.Stops+1, maxStops)
		// A file is never cut: another command may write to it too. A line there says where the void attempt ends, unless nothing was
		// written yet (a JSON report comes at the very end and stays clean) or stderr goes there anyway.
		after, err := os.Stdout.Stat()
		errs, err2 := os.Stderr.Stat()
		if err == nil && before != nil && after.Mode().IsRegular() && after.Size() > before.Size() && (err2 != nil || !os.SameFile(after, errs)) {
			fmt.Fprintf(os.Stdout, "[%s] %s\n", ourName, text)
		}
		say("%s", text)
		r.done(nil, true)
		return -1
	}
	if p.alone {
		var names []string
		for name := range beside {
			names = append(names, name)
		}
		slices.Sort(names)
		switch {
		case len(names) > 0:
			say("NOT alone, beside it: %s", strings.Join(names, ", "))
		case blind:
			say("not known whether it was alone: a look at the queue failed")
		default:
			say("no other heavy run was on beside it")
		}
	}
	r.clearUp()
	code := cmd.ProcessState.ExitCode()
	if ws, ok := cmd.ProcessState.Sys().(syscall.WaitStatus); ok && ws.Signaled() {
		code = -int(ws.Signal())
	}
	r.done(&code, false)
	if code < 0 {
		return 128 - code
	}
	return code
}

const graceS = 15 * time.Second // from SIGTERM to SIGKILL, for a run to clean up (drop its test database)

// look is one look at the machine and the queue while the command is on. stop: it has to make room; hard: at once.
func (r *runner) look(beside map[string]bool) (stop, hard bool, err error) {
	defer func() {
		if x := recover(); x != nil {
			stop, err = false, fmt.Errorf("%v", x)
		}
	}()
	p, t := &r.place, r.tree
	now, others, err := p.meter.look()
	if err != nil {
		return false, false, err // never with an old list: a pid in it may be somebody else's by now
	}
	at := clock()
	t.look(p.meter.procs, at)
	if p.e == nil {
		return false, false, nil
	}
	var left [][2]uint64
	err = queue(func(st *State) error {
		e := p.mine(st)
		if e.State == "waiting" { // the simple limit let it in
			e.State, e.Started = "running", t.t0
		}
		e.Beat, e.Once, e.Mem, e.CPU, e.Idle, e.Tree = at, p.once, round(t.mem, 2), round(t.cpu, 2), t.idle, t.marks()
		if r.began == nil {
			r.began = &Run{GB: e.GB, Curve: e.Curve}
		}
		e.settles(r.began.GB, r.began.Curve, t.peak, (at-t.t0)/60)
		st.see(others, p.meter.procs, at)
		for _, o := range st.running() {
			if o.ID != e.ID {
				beside[o.Label] = true
			}
		}
		st.tick(now, at, alive)
		left, st.Orphans = st.Orphans, nil
		stop, hard = e.State == "stopping", now.Pressure >= 4
		return nil
	})
	if len(left) > 0 {
		go endLeftBehind(left)
	}
	return stop && err == nil, hard, err
}

// clearUp: a run that is over leaves nothing running: a server or a browser it started and did not end is ended here.
func (r *runner) clearUp() {
	t := r.tree
	t.lookAgain(&r.place.meter)
	left := t.living()
	for end := time.Now().Add(leftS); len(left) > 0 && time.Now().Before(end); left = t.living() {
		time.Sleep(200 * time.Millisecond)
	}
	if len(left) > 0 {
		say("ends %d process(es) the command left behind, %.1f GB", len(left), t.mem)
		t.kill(&r.place.meter, 5*time.Second)
	}
}

// done writes down what the attempt took. A stopped one keeps its place in the line.
func (r *runner) done(exit *int, stopped bool) {
	p := &r.place
	if p.e == nil {
		return
	}
	r.tree.record(p.e, "queue", exit, stopped)
	queue(func(st *State) error {
		e, now := p.mine(st), clock()
		if !stopped {
			st.leave(e, now)
			return nil
		}
		e.State, e.Stops, e.Had, e.Beat = "waiting", e.Stops+1, e.Had+now-e.Started, now
		e.Mem, e.CPU, e.Idle, e.Tree = 0, 0, 0, nil
		e.tookAtLeast(r.tree.peak)
		return nil
	})
}

// leave: whatever happened, our place is free. Normally no process is left; after an error of ours the next look of somebody ends it.
func (r *runner) leave() {
	if r.place.e == nil {
		return
	}
	queue(func(st *State) error {
		if slices.ContainsFunc(st.Runs, func(e *Run) bool { return e.ID == r.place.e.ID }) {
			st.leave(r.place.mine(st), clock())
		}
		if r.tree != nil {
			for _, m := range r.tree.marks() {
				if alive(int(m[0]), m[1]) {
					st.Orphans = append(st.Orphans, m)
				}
			}
		}
		return nil
	})
}
