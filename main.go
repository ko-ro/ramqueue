// ramqueue: a queue for the heavy commands (test suites, builds, type checks) of many Claude Code sessions on one Mac.
//
// No daemon: whoever waits or runs does a share of the queue's work under one lock. State in `/.claude/ramqueue (RAMQUEUE_DIR): mode ("on",
// anything else: every command goes), state.json, runs.jsonl (what the runs took). How it decides: README.md.
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"
)

const usageText = `usage:
  ramqueue on [settings.json …]       puts the hook into the settings of Claude Code (~/.claude/settings.json) and a copy of itself into
                                      ~/.claude/ramqueue; each settings file is copied beside itself first
  ramqueue on --beside [settings …]   the same, but it holds nobody: it only writes down in beside.jsonl what it would have said
  ramqueue off [settings.json …]      the way back: no new command is held in any session
  ramqueue dash [port]                the dashboard, http://127.0.0.1:4747; /?demo shows invented runs
  ramqueue run -- <command…>          for the big runs: waits for a place, runs the command, gives back its exit code; is stopped and
                                      started again by itself when the memory gets tight
  ramqueue run --alone -- <command…>  for a measurement: starts when nothing heavy is on, and nothing heavy starts beside it for its
                                      first 20 minutes; says at the end whether it was alone
  ramqueue mine <minutes>             the Mac is for the person: nothing heavy starts for so long (480 at most), what is on goes to
                                      its end; "mine 0" ends it
  ramqueue status                     who runs, who waits and why, what is free, who holds memory for nothing
  ramqueue hook                       the PreToolUse(Bash) hook of Claude Code; starts "ramqueue watch", the recorder, by itself
`

func main() { os.Exit(command(os.Args[1:])) }

func command(a []string) int {
	switch {
	case len(a) > 2 && a[0] == "run" && a[1] == "--":
		return run(a[2:], false)
	case len(a) > 3 && a[0] == "run" && a[1] == "--alone" && a[2] == "--":
		return run(a[3:], true)
	case len(a) == 2 && a[0] == "mine":
		return mine(a[1])
	case len(a) == 1 && a[0] == "status":
		return status()
	case len(a) == 1 && a[0] == "dash":
		return serve(4747)
	case len(a) == 2 && a[0] == "dash":
		if port, err := strconv.ParseUint(a[1], 10, 16); err == nil && port > 0 {
			return serve(int(port))
		}
	case len(a) > 0 && (a[0] == "on" || a[0] == "off"):
		change := installOn
		if a[0] == "off" {
			change = installOff
		}
		if err := change(a[1:]); err != nil {
			return fail(err)
		}
		return 0
	case len(a) == 1 && a[0] == "watch":
		return watch()
	case len(a) == 1 && a[0] == "hook":
		return hook(os.Stdin, os.Stdout)
	}
	fmt.Fprint(os.Stderr, usageText)
	return 64
}

func fail(err error) int {
	fmt.Fprintln(os.Stderr, "ramqueue:", err)
	return 1
}

// mine: nothing heavy starts for so many minutes from now; 0 ends it. Counts from the next look of whoever waits.
func mine(text string) int {
	until, err := keepFor(text)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 64
	}
	if until > clock() {
		fmt.Println("nothing heavy starts until", time.Unix(int64(until), 0).Format("15:04"))
	} else {
		fmt.Println("heavy runs start again")
	}
	return 0
}

func keepFor(text string) (until float64, err error) {
	minutes, err := strconv.ParseFloat(text, 64)
	if err != nil || !(minutes >= 0 && minutes <= mineMax) { // also false for nan
		return 0, fmt.Errorf("minutes from 0 to %d", mineMax)
	}
	err = queue(func(st *State) error {
		now := clock()
		until = now + minutes*60 // 0: until now, so kept places count from here (tick)
		st.keep(until, now)
		return nil
	})
	return until, err
}

func status() int {
	var m meter
	now, others, err := m.look()
	if err != nil {
		return fail(err)
	}
	var st *State
	var why map[string]string
	at := clock()
	if err := queue(func(s *State) error {
		s.see(others, m.procs, at)
		s.tick(now, at, alive)
		_, why = s.next(now, at)
		st = s
		return nil
	}); err != nil {
		return fail(err)
	}
	who, kept := "away", "1 GB, 0 cores"
	if now.Person {
		who, kept = "at the Mac", "2 GB, 1 cores"
	}
	fmt.Printf("free: %.1f GB, %.1f of %d cores; pressure %d, swap %.1f GB; kept for the person (%s): %s; mode %s\n", now.Avail, now.Idle, cores, now.Pressure, now.Swap, who, kept, mode())
	if st.Mine > at {
		fmt.Printf("the person has the Mac for %.0f min more, nothing heavy starts (ramqueue mine 0 ends it)\n", math.Ceil((st.Mine-at)/60))
	}
	on := slices.DeleteFunc(slices.Clone(st.Runs), func(e *Run) bool { return e.State == "waiting" })
	slices.SortStableFunc(on, func(a, b *Run) int { return int(a.Started - b.Started) })
	for _, e := range on {
		cmd := []rune(e.Cmd)
		fmt.Printf("%-8s %-7s %5.1f min  %.1f of %.1f GB  %.1f cores  %s: %s\n", e.State, class[e.Cls], (at-e.Started)/60, e.Mem, e.GB, e.CPU, e.Label, string(cmd[:min(80, len(cmd))]))
	}
	for _, e := range st.inLine(at) {
		text := why[e.ID]
		if text == "" {
			text = "next"
		}
		fmt.Printf("waiting  %-7s %5.1f min  %s: %s\n", class[e.Cls], e.waited(at)/60, e.Label, text)
	}
	found := holders(m.mac)
	if len(found) == 0 {
		fmt.Println("held for nothing: nothing found")
		return 0
	}
	sum := 0.0
	for _, f := range found {
		sum += f.GB
	}
	fmt.Printf("held for nothing: %.1f GB (only listed; end it yourself if it is yours)\n", sum)
	for _, f := range found {
		fmt.Printf("  %5.1f GB  %-12s %s: %s\n", f.GB, f.What, f.Whose, f.Why)
	}
	return 0
}

// watch is the recorder: writes what the runs that came by the hook take. The hook starts it, it ends after ten idle minutes.
func watch() int {
	lock, err := tryLock("watch.lock")
	if lock == nil {
		if err != nil {
			return fail(err)
		}
		return 0
	}
	defer lock.Close()
	type seen struct {
		*Run
		*tree
		late bool
	}
	var m meter
	on, busy, asked := map[int]*seen{}, clock(), 0.0
	for clock()-busy < 600 {
		time.Sleep(pollS * time.Second)
		if _, err := os.Stat(lock.Name()); err != nil {
			return 0
		}
		now, others, err := m.look()
		if err != nil {
			continue // the runs themselves see it too, and say it
		}
		var left [][2]uint64
		at := clock()
		queue(func(st *State) error {
			st.see(others, m.procs, at)
			st.tick(now, at, alive)
			left, st.Orphans = st.Orphans, nil
			return nil
		})
		endLeftBehind(left)
		for pid, e := range others {
			if on[pid] == nil {
				t := newTree(pid)
				t.t0 = e.Started
				on[pid] = &seen{e, t, at-e.Started > 60} // it came late: the peak may be missed
			}
		}
		for pid, s := range on {
			if alive(pid, s.Born) {
				s.look(m.procs, at)
			} else {
				s.record(s.Run, "watch", nil, s.late)
				delete(on, pid)
			}
		}
		if len(on) > 0 {
			busy = at
		}
		if at-asked >= 300 { // the idle time of a database is known only from looks before
			asked = at
			go lookAtDatabases() // Docker may take seconds
		}
	}
	return 0
}

var plainRun = regexp.MustCompile(`^[ \t]*(\S*ramqueue)[ \t]+run(?:[ \t]+--alone)?[ \t]+--[ \t][\w./:=@%+,\x7e \t-]+$`)

// standsItself: one plain command that is "ramqueue run" and nothing else stands in the line by itself, without the nine minutes.
func standsItself(cmd string) bool {
	if named := byOurName(cmd); named != cmd {
		return plainRun.MatchString(named)
	}
	m := plainRun.FindStringSubmatch(cmd)
	if m == nil {
		return false
	}
	path := m[1]
	if home, err := os.UserHomeDir(); err == nil && strings.HasPrefix(path, "\x7e/") {
		path = home + path[1:]
	}
	path, err := exec.LookPath(path)
	if err != nil {
		return false
	}
	a, _ := filepath.EvalSymlinks(path)
	self, _ := os.Executable()
	b, _ := filepath.EvalSymlinks(self)
	return a != "" && a == b
}

// hook answers Claude Code before a Bash command: nothing (go), another command, or no. A heavy one waits here for nine minutes, then it is
// refused; its place in the line is kept for another 15.
func hook(in io.Reader, out io.Writer) (code int) {
	defer func() {
		if r := recover(); r != nil { // Go's own exit code for this is 2, and Claude Code takes that for a no
			fmt.Fprintln(os.Stderr, "ramqueue:", r)
			code = 1
		}
	}()
	how := mode()
	if how == "off" {
		return 0
	}
	var call struct {
		Cwd   string
		Input map[string]json.RawMessage `json:"tool_input"`
	}
	if err := json.NewDecoder(in).Decode(&call); err != nil {
		return fail(err)
	}
	var cmd string
	json.Unmarshal(call.Input["command"], &cmd)
	if call.Cwd == "" {
		call.Cwd, _ = os.Getwd()
	}
	if how == "beside" {
		if _, waits, _ := judge(cmd); waits && !standsItself(cmd) {
			startRecorder()
			p, begun := place{cmd: cmd, cwd: call.Cwd, to: "granted", beside: true}, time.Now()
			turn, why := p.look()
			note(&p, turn, why, time.Since(begun))
		}
		return 0
	}
	answer := map[string]any{"hookEventName": "PreToolUse"}
	deny := func(why string) { answer["permissionDecision"], answer["permissionDecisionReason"] = "deny", why }
	never, waits, changed := judge(cmd)
	if never {
		deny("Never load jest or vitest inside node -e/-p: each forked worker inherits -e and starts a new full run (a fork bomb), and the test file " +
			"after -- is lost. Run `npx jest --maxWorkers=4 <file>` instead.")
	}
	if changed != cmd {
		call.Input["command"], _ = toJSON(changed)
		answer["updatedInput"] = call.Input
	}
	if waits && !standsItself(cmd) {
		startRecorder()
		p := place{cmd: cmd, cwd: call.Cwd, to: "granted"}
		end := time.Now().Add(hookWait)
		ok, why := p.look()
		for !ok && time.Now().Before(end) {
			time.Sleep(pollS * time.Second)
			ok, why = p.look()
		}
		if !ok {
			deny("Heavy run held back: " + why + ". Other Claude sessions are running test suites, type checks or builds. Wait a few minutes and retry, " +
				"run only the test files you changed, or type-check named files (`tsc --noEmit a.ts b.ts`).")
		}
	}
	if len(answer) > 1 {
		b, err := toJSON(map[string]any{"hookSpecificOutput": answer})
		if err != nil {
			return fail(err)
		}
		out.Write(b)
	}
	return 0
}

// RAMQUEUE_WAIT: tests, for whom nine minutes are long.
var hookWait = func() time.Duration {
	if d, err := time.ParseDuration(os.Getenv("RAMQUEUE_WAIT")); err == nil {
		return d
	}
	return waitS * time.Second
}()

// startRecorder starts "ramqueue watch" when none is on. Without one nothing is learned, but the run is held all the same.
func startRecorder() {
	lock, _ := tryLock("watch.lock")
	if lock == nil {
		return
	}
	lock.Close()
	self, err := os.Executable()
	if err != nil {
		return
	}
	cmd := exec.Command(self, "watch")
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	cmd.Start()
}
