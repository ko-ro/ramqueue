package main

// Real processes in a throwaway RAMQUEUE_DIR, with a file in place of the measured machine. Needs node.

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"testing"
	"time"
)

var program string

func TestMain(m *testing.M) {
	tmp, err := os.MkdirTemp("", "ramqueue")
	if err != nil {
		panic(err)
	}
	program = filepath.Join(tmp, "ramqueue") // it is known by its name
	if out, err := exec.Command("go", "build", "-o", program, ".").CombinedOutput(); err != nil {
		fmt.Println(string(out))
		os.Exit(1)
	}
	code := m.Run()
	os.RemoveAll(tmp)
	os.Exit(code)
}

type world struct {
	*testing.T
	dir, word string
}

type started struct {
	*exec.Cmd
	out, err bytes.Buffer
	end      chan struct{}
}

func newWorld(t *testing.T) *world {
	t.Parallel()
	w := &world{T: t, dir: t.TempDir()}
	w.word = "standin-" + filepath.Base(filepath.Dir(w.dir))
	w.write("vitest.mjs", "setTimeout(() => {}, 12e4)")
	w.write("mode", "on")
	w.machine("")
	return w
}

func (w *world) path(name string) string { return filepath.Join(w.dir, name) }

func (w *world) write(name, text string) {
	w.Helper()
	os.WriteFile(w.path(name+".new"), []byte(text), 0o600) // whoever reads it never sees half of it
	if err := os.Rename(w.path(name+".new"), w.path(name)); err != nil {
		w.Fatal(err)
	}
}

func (w *world) read(name string) string {
	b, _ := os.ReadFile(w.path(name))
	return string(b)
}

// machine: what the program is told instead of the measured; more: other values, as JSON fields.
func (w *world) machine(more string) {
	w.Helper()
	m := map[string]any{"avail": 20, "idle": 10, "pressure": 1, "swap": 0, "person": false, "battery": nil, "only": w.word}
	if err := json.Unmarshal([]byte("{"+more+"}"), &m); err != nil {
		w.Fatal(err)
	}
	b, _ := json.Marshal(m)
	w.write("machine.json", string(b))
}

func (w *world) start(name string, args ...string) *started {
	w.Helper()
	s := &started{Cmd: exec.Command(name, args...), end: make(chan struct{})}
	s.Dir, s.Stdout, s.Stderr = w.dir, &s.out, &s.err
	s.Env = append(os.Environ(), "RAMQUEUE_DIR="+w.dir, "RAMQUEUE_MEASURE="+w.path("machine.json"), "RAMQUEUE_WAIT=1s", "RAMQUEUE_RUN=")
	s.WaitDelay = time.Second
	if err := s.Start(); err != nil {
		w.Fatal(err)
	}
	go func() { s.Wait(); close(s.end) }()
	w.Cleanup(func() { s.Process.Kill(); <-s.end })
	return s
}

func (w *world) run(args ...string) *started {
	w.Helper()
	return w.start(program, append([]string{"run", "--"}, args...)...)
}

// others: heavy runs that do not go through "ramqueue run".
func (w *world) others(n int) (on []*started) {
	for range n {
		on = append(on, w.start("node", w.path("vitest.mjs"), w.word))
	}
	return
}

func (w *world) code(s *started) int {
	w.Helper()
	select {
	case <-s.end:
	case <-time.After(60 * time.Second):
		w.Fatalf("%v did not end\n%s\n%s", s.Args, &s.err, w.read("state.json"))
	}
	if ws := s.ProcessState.Sys().(syscall.WaitStatus); ws.Signaled() {
		return 128 + int(ws.Signal())
	}
	return s.ProcessState.ExitCode()
}

func (w *world) until(what string, ok func() bool) {
	w.Helper()
	for end := time.Now().Add(60 * time.Second); !ok(); time.Sleep(50 * time.Millisecond) {
		if time.Now().After(end) {
			w.Fatalf("never: %s\n%s", what, w.read("state.json"))
		}
	}
}

func (w *world) states() (all []string) {
	var st State
	json.Unmarshal([]byte(w.read("state.json")), &st)
	for _, e := range st.Runs {
		all = append(all, e.State)
	}
	return
}

func (w *world) has(state string, n int) func() bool {
	return func() bool { return strings.Count(strings.Join(w.states(), " "), state) == n }
}

func (w *world) equal(got, want any) {
	w.Helper()
	if fmt.Sprint(got) != fmt.Sprint(want) {
		w.Errorf("got %v, not %v", got, want)
	}
}

func (w *world) contains(text, part string) {
	w.Helper()
	if !strings.Contains(text, part) {
		w.Errorf("%q is not in %q", part, text)
	}
}

func (w *world) hook(cwd, cmd string) string {
	w.Helper()
	in, _ := json.Marshal(map[string]any{"cwd": cwd, "tool_input": map[string]any{"command": cmd, "timeout": 600000}})
	w.write("in.json", string(in))
	s := w.start("sh", "-c", `exec "$0" hook < in.json`, program)
	w.equal(w.code(s), 0)
	w.equal(s.err.String(), "")
	return s.out.String()
}

func TestExitCodeOutputAndRecord(t *testing.T) {
	w := newWorld(t)
	s := w.run("sh", "-c", "echo out; echo err >&2; exit 3", "s3cret")
	w.equal(w.code(s), 3)
	w.equal(s.out.String(), "out\n")
	w.equal(s.err.String(), "err\n")
	w.equal(w.states(), "[]")
	w.contains(w.read("runs.jsonl"), `"exit":3`)
	w.equal(strings.Contains(w.read("runs.jsonl"), "s3cret"), false)
	w.equal(w.code(w.run("no-such-command")), 127)
	w.equal(w.code(w.run("sh", "-c", "kill -9 $$")), 137)
	w.equal(w.code(w.run(program, "run", "--", "sh", "-c", "exit 4")), 4) // inside a run it does not wait for itself
}

func TestWaitsForMemory(t *testing.T) {
	w := newWorld(t)
	w.others(2)
	time.Sleep(time.Second)
	w.machine(`"avail":1`)
	s := w.run("true")
	w.until("it waits beside two others", func() bool { return w.has("waiting", 1)() && w.has("outside", 2)() })
	time.Sleep(3 * time.Second)
	w.equal(w.has("waiting", 1)(), true)
	w.machine("")
	w.equal(w.code(s), 0)
	w.contains(s.err.String(), "place 1 of 1 (normal): needs 3.0 GB, 0.0 free")
}

// A command that holds more than stopsFrom for some seconds.
const holds = `node -e "const b = Buffer.alloc(13e8, 1); setTimeout(() => b.length, 6000)"`

func (w *world) holdsMuch() bool {
	var st State
	json.Unmarshal([]byte(w.read("state.json")), &st)
	return slices.ContainsFunc(st.Runs, func(e *Run) bool { return e.Mem >= stopsFrom })
}

func TestATightMacStopsARunAndItStartsAgain(t *testing.T) {
	w := newWorld(t)
	s := w.run("sh", "-c", "echo x >> n; echo started; "+holds+"; exit 5", "vitest")
	w.until("it is on", func() bool { return w.read("n") == "x\n" })
	unknown := w.run("sh", "-c", "echo x >> u; sleep 8")
	w.until("both are on", w.has("running", 2))
	w.until("its memory is seen", w.holdsMuch)
	w.machine(`"pressure":4`)
	w.until("it is stopped", w.has("waiting", 1))
	w.machine("")
	w.equal(w.code(s), 5)
	w.equal(w.read("n"), "x\nx\n")
	w.contains(s.err.String(), "stopped for memory after")
	w.contains(w.read("runs.jsonl"), `"stopped":true`)
	w.equal(w.code(unknown), 0)
	w.equal(w.read("u"), "x\n") // an unknown command is never stopped
}

func TestARunThatReadsFromAPipeIsNotStopped(t *testing.T) {
	w := newWorld(t)
	s := w.start("sh", "-c", `echo in | "$0" run -- sh -c 'cat; echo x >> n; `+holds+`' vitest`, program)
	w.until("it is on", func() bool { return w.read("n") != "" && strings.Contains(w.read("state.json"), `"once":true`) })
	w.until("its memory is seen", w.holdsMuch)
	w.machine(`"pressure":4`)
	w.equal(w.code(s), 0)
	w.equal(w.read("n"), "x\n")
	w.equal(s.out.String(), "in\n")
}

func TestSignalsReachTheWholeTree(t *testing.T) {
	w := newWorld(t)
	s := w.run("sh", "-c", "sleep 100 & echo $! > pid; wait")
	w.until("it is on", func() bool {
		return w.has("running", 1)() && w.read("pid") != "" && w.knows(2)
	})
	s.Process.Signal(syscall.SIGTERM)
	w.equal(w.code(s), 128+15)
	w.equal(w.gone("pid"), true)
	w.equal(w.states(), "[]")

	p := w.start("nohup", program, "run", "--", "sh", "-c", "sleep 4; exit 3")
	w.until("it is on", w.has("running", 1))
	p.Process.Signal(syscall.SIGHUP)
	w.equal(w.code(p), 3)
}

// knows: the state names so many processes of the one run.
func (w *world) knows(n int) bool {
	var st State
	json.Unmarshal([]byte(w.read("state.json")), &st)
	return len(st.Runs) == 1 && len(st.Runs[0].Tree) >= n
}

// gone: the process whose number is in this file has ended.
func (w *world) gone(name string) bool {
	pid := 0
	fmt.Sscan(w.read(name), &pid)
	_, _, _, on := usage(pid)
	return pid > 0 && !on
}

func TestAKilledOwnerFreesItsPlace(t *testing.T) {
	w := newWorld(t)
	s := w.run("sh", "-c", "sleep 100 & echo $! > pid; wait")
	w.until("its tree is known", func() bool { return w.read("pid") != "" && w.knows(2) })
	s.Process.Kill()
	w.equal(w.code(w.run("true")), 0)
	w.equal(w.states(), "[]")
	w.until("what it left is ended", func() bool { return w.gone("pid") })
}

func TestARunLeavesNothingRunning(t *testing.T) {
	w := newWorld(t)
	s := w.run("sh", "-c", "sleep 100 & echo $! > pid; sleep 3; exit 3")
	w.equal(w.code(s), 3)
	w.equal(w.gone("pid"), true)
	w.contains(s.err.String(), "ends 1 process(es) the command left behind")
	s = w.run("sh", "-c", "sleep 5 & sleep 3") // a cleaner at work may finish
	w.equal(w.code(s), 0)
	w.equal(s.err.String(), "")
}

func TestAloneAndMine(t *testing.T) {
	w := newWorld(t)
	first := w.run("sleep", "4")
	w.until("the first is on", w.has("running", 1))
	alone := w.start(program, "run", "--alone", "--", "sh", "-c", "sleep 3; echo a >> n")
	w.until("the one that wants the Mac alone waits", w.has("waiting", 1))
	w.equal(w.code(first), 0)
	w.until("it is on", w.has("running", 1))
	next := w.run("sh", "-c", "echo b >> n")
	w.equal(w.code(alone), 0)
	w.equal(w.code(next), 0)
	w.equal(w.read("n"), "a\nb\n")
	w.contains(alone.err.String(), "no other heavy run was on beside it")
	w.contains(next.err.String(), "has the Mac alone")

	for _, bad := range []string{"nan", "481", "-1", "x"} {
		w.equal(w.code(w.start(program, "mine", bad)), 64)
	}
	keep := w.start(program, "mine", "5")
	w.equal(w.code(keep), 0)
	w.contains(keep.out.String(), "nothing heavy starts until")
	s := w.run("true")
	w.until("it waits for the person", w.has("waiting", 1))
	time.Sleep(3 * time.Second)
	w.equal(w.has("waiting", 1)(), true)
	see := w.start(program, "status")
	w.equal(w.code(see), 0)
	w.contains(see.out.String(), "the person has the Mac for 5 min more")
	w.contains(see.out.String(), "waiting  normal")
	w.equal(w.code(w.start(program, "mine", "0")), 0)
	w.equal(w.code(s), 0)
}

func TestTheHook(t *testing.T) {
	w := newWorld(t)
	w.equal(w.hook("/usr", "ls"), "")
	w.contains(w.hook("/usr", "node -e \"require('jest')\""), `"permissionDecision":"deny"`)
	w.equal(w.hook("/usr", program+" run -- npx vitest run"), "") // it waits by itself
	w.equal(w.states(), "[]")
	said := w.hook("/usr", "npx jest a.spec.ts 2>&1")
	w.contains(said, `"command":"npx jest --maxWorkers=4 a.spec.ts 2>&1"`)
	w.contains(said, `"timeout":600000`)
	w.equal(w.states(), "[]") // a light one takes no place

	w.others(2)
	time.Sleep(time.Second)
	w.machine(`"avail":1`)
	said = w.hook("/usr", "npx jest")
	w.contains(said, "Heavy run held back: place 1 of 1 (normal): needs 2.0 GB, 0.0 free")
	asked := func(state string) (at float64) {
		var st State
		json.Unmarshal([]byte(w.read("state.json")), &st)
		for _, e := range st.Runs {
			if e.State == state {
				at = e.Asked
			}
		}
		return
	}
	w.until("the recorder is on", func() bool { lock, _ := os.Stat(w.path("watch.lock")); return lock != nil })
	w.until("its place is kept for it", func() bool { return strings.Contains(w.read("state.json"), `"left":`) })
	var st State
	json.Unmarshal([]byte(w.read("state.json")), &st)
	w.machine("")
	w.equal(strings.Contains(w.hook("/usr", "npx jest --silent"), "deny"), false) // the same folder and kind
	w.equal(asked("granted"), st.Ghosts[0].Asked)
	w.machine(`"avail":1`)
	w.write("mode", "beside")
	before := len(w.states())
	w.equal(w.hook("/opt", "npx jest"), "") // held by nobody, and no place is taken
	w.equal(len(w.states()), before)
	w.contains(w.read("beside.jsonl"), `"turn":false`)
	w.write("mode", "off")
	w.equal(w.hook("/usr", "npx jest"), "")
	os.Remove(w.path("watch.lock")) // ends the recorder
	time.Sleep(3 * time.Second)
}

func TestTheRecorderWritesWhatTheHookLetThrough(t *testing.T) {
	w := newWorld(t)
	rec := w.start(program, "watch")
	on := w.others(1)[0]
	w.until("it is seen", w.has("outside", 1))
	w.equal(w.code(w.start(program, "watch")), 0) // only one at a time
	time.Sleep(3 * time.Second)
	on.Process.Kill()
	w.until("it is written down", func() bool { return strings.Contains(w.read("runs.jsonl"), `"src":"watch"`) })
	w.contains(w.read("runs.jsonl"), `"cmd":"vitest.mjs …","sum"`)
	w.contains(w.read("runs.jsonl"), `"kind":"unit"`)
	os.Remove(w.path("watch.lock"))
	w.equal(w.code(rec), 0)
}

func TestTheQueueFails(t *testing.T) {
	w := newWorld(t)
	w.write("state.json", "{broken")
	w.equal(w.code(w.run("true")), 0) // a broken file: a new one
	w.equal(w.read("state.json.bad"), "{broken")

	os.Remove(w.path("state.lock"))
	os.Mkdir(w.path("state.lock"), 0o700) // no lock, no queue
	on := w.others(2)
	time.Sleep(time.Second)
	s := w.run("sh", "-c", "exit 3")
	time.Sleep(9 * time.Second)
	select {
	case <-s.end:
		t.Error("a third run was let through")
	default:
	}
	on[0].Process.Kill()
	w.equal(w.code(s), 3)
	w.contains(s.err.String(), "the simple limit of 2 runs holds")
}

func TestAReusedPidIsNotOurs(t *testing.T) {
	me := os.Getpid()
	procs := map[int]*Proc{me: {Pid: me, Ppid: 1}}
	tr := newTree(me)
	tr.look(procs, clock())
	if len(tr.owned) != 1 {
		t.Fatal("the root is not known")
	}
	tr.owned[me]++ // the root had this pid before, with another start
	for range 2 {  // at the second look the dead root is out of the list
		if tr.look(procs, clock()); len(tr.owned) != 0 {
			t.Fatal("somebody else's process is taken for ours")
		}
	}
}

func TestOnAndOff(t *testing.T) {
	w := newWorld(t)
	home := w.path("home")
	os.MkdirAll(filepath.Join(home, ".claude"), 0o700)
	settings := filepath.Join("home", ".claude", "settings.json")
	mine := `{"z":1,"a":"<b> & c","hooks":{"Stop":[],"PreToolUse":[{"matcher":"Bash","hooks":[{"type":"command","command":"mine"}]}]},"big":12345678901234567890}`
	w.write(settings, mine)
	in := func(args ...string) *started {
		return w.start("env", append([]string{"HOME=" + home, program}, args...)...)
	}
	same := func() bool {
		var a, b bytes.Buffer
		json.Compact(&a, []byte(w.read(settings)))
		json.Compact(&b, []byte(mine))
		return a.String() == b.String()
	}
	s := in("on")
	if w.code(s) != 0 {
		w.Fatal(s.err.String())
	}
	w.equal(strings.Count(w.read(settings), "/ramqueue/ramqueue"), 1)
	w.contains(w.read(settings), `"<b> & c"`)
	once := w.read(settings)
	w.equal(w.code(in("on")), 0)
	w.equal(w.read(settings), once)
	w.equal(w.code(in("on", "--beside")), 0)
	w.equal(w.read("home/.claude/ramqueue/mode"), "beside\n")
	w.equal(w.read(settings), once)
	w.equal(w.code(in("off")), 0)
	w.equal(same(), true) // the order of the fields and every value too
	_, err := os.Stat(filepath.Join(home, ".claude", "ramqueue", "ramqueue"))
	w.equal(os.IsNotExist(err), true)

	w.write(settings, "{broken")
	w.equal(w.code(in("on")), 1)
	w.equal(w.read(settings), "{broken")
	w.equal(w.code(in("on", "no-such-file.json")), 1)
}

func TestTheDashboard(t *testing.T) {
	w := newWorld(t)
	w.others(1)
	const port = "47479"
	at := "http://127.0.0.1:" + port
	w.start(program, "dash", port)
	ask := func(method, path, body string, head map[string]string) (int, string) {
		r, _ := http.NewRequest(method, at+path, strings.NewReader(body))
		for k, v := range head {
			if k == "Host" {
				r.Host = v
			}
			r.Header.Set(k, v)
		}
		got, err := http.DefaultClient.Do(r)
		if err != nil {
			return 0, ""
		}
		defer got.Body.Close()
		b, _ := io.ReadAll(got.Body)
		return got.StatusCode, string(b)
	}
	w.until("it has numbers", func() bool {
		_, body := ask("GET", "/data.json", "", nil)
		return strings.Contains(body, `"kind":"unit"`)
	})
	w.until("the page has numbers in it", func() bool {
		_, body := ask("GET", "/", "", nil)
		return !strings.Contains(body, "const FIRST=null")
	})
	code, body := ask("GET", "/", "", nil)
	w.equal(code, 200)
	w.contains(body, `const FIRST={"data":{`)
	code, _ = ask("GET", "/", "", map[string]string{"Host": "evil.example"})
	w.equal(code, 403)
	good := map[string]string{"Origin": at, "Content-Type": "application/json"}
	for _, c := range []struct {
		body string
		head map[string]string
		want int
	}{{`{"minutes":5}`, nil, 403}, {`{"minutes":5}`, map[string]string{"Origin": "http://evil.example", "Content-Type": "application/json"}, 403},
		{`{"minutes":481}`, good, 400}, {`{"minutes":"x"}`, good, 400}, {`{}`, good, 400}, {`{"minutes":5}`, good, 200}} {
		code, _ := ask("POST", "/mine", c.body, c.head)
		w.equal(code, c.want)
	}
	w.until("the page knows it", func() bool { _, b := ask("GET", "/data.json", "", nil); return !strings.Contains(b, `"mine":0,`) })
}

func TestRulesOfOnesOwn(t *testing.T) {
	w := newWorld(t)
	w.write("rules", "# mine\nmessage chat\\.py\\s\nheavy tour\\.mjs\nlight dist/\\S+\\.js\nprocess placeholder-tour\nrunner python3 \\S*/queue\\.py\n")
	w.start("node", "-e", "setTimeout(() => {}, 12e4)", "placeholder-tour", w.word)
	w.others(1)
	time.Sleep(time.Second)
	w.machine(`"avail":1`)
	for _, c := range []string{"chat.py say 'npm test'", "npx vitest run dist/a.js", "python3 /x/queue.py run -- npx vitest run"} {
		w.equal(w.hook("/usr", c), "")
	}
	for _, c := range []string{"node tour.mjs", "chat.py x; npm test"} {
		w.contains(w.hook("/usr", c), "held back") // the process counts too: two are on
	}
	os.Remove(w.path("watch.lock"))
	time.Sleep(3 * time.Second)
}

func TestARunTakesTheHooksPlaceAfterACd(t *testing.T) {
	w := newWorld(t)
	if err := os.Mkdir(w.path("app"), 0o700); err != nil {
		t.Fatal(err)
	}
	line := "cd app && " + program + " run -- node -e 0"
	w.equal(strings.Contains(w.hook(w.dir, line+" && npx vitest run"), "deny"), false)
	var st State
	json.Unmarshal([]byte(w.read("state.json")), &st)
	w.equal(len(st.Runs), 1)
	w.equal(st.Runs[0].Cwd, w.path("app"))
	os.Remove(w.path("watch.lock"))
	time.Sleep(3 * time.Second)
}

// The state cannot be written just when the turn comes: the run still waits, and starts at the next look.
func TestATurnThatIsNotWrittenDownIsNoTurn(t *testing.T) {
	w := newWorld(t)
	if err := os.Mkdir(w.path("state.json.tmp"), 0o700); err != nil {
		t.Fatal(err)
	}
	s := w.run("node", "-e", "0")
	time.Sleep(time.Second)
	os.Remove(w.path("state.json.tmp"))
	w.equal(w.code(s), 0)
}
