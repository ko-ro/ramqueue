package main

import (
	"math"
	"os"
	"os/exec"
	"regexp"
	"strconv"
	"strings"
	"testing"
	"time"
)

func candidates(comm string) bool {
	return regexp.MustCompile("^(node|npm|npx|pnpm|go|[Pp]ython.*)").MatchString(comm)
}

func TestParseArgs(t *testing.T) {
	b := []byte("\x03\x00\x00\x00/bin/node\x00\x00\x00\x00node\x00\x00a b\x00SECRET=1\x00")
	if got := parseArgs(b); got != "node  a b" { // the empty argument stays, the environment is out
		t.Fatalf("%q", got)
	}
	for _, bad := range [][]byte{nil, {1}, {9, 0, 0, 0}, {255, 255, 255, 255, 'a', 0}, {2, 0, 0, 0, 'a', 0, 'b'}} {
		parseArgs(bad)
	}
}

// The same numbers as the tools of macOS give.
func TestLikeTheTools(t *testing.T) {
	m, err := newMac()
	if err != nil {
		t.Fatal(err)
	}
	run := func(name string, a ...string) string {
		c := exec.Command(name, a...)
		c.Env = append(os.Environ(), "LC_ALL=en_US.UTF-8")
		out, err := c.Output()
		if err != nil {
			t.Fatal(name, err)
		}
		return string(out)
	}
	if want := strings.TrimSpace(run("sysctl", "-n", "hw.memsize")); want != strconv.FormatUint(m.size, 10) {
		t.Fatalf("memory %d, sysctl %s", m.size, want)
	}
	near := false
	for try := 0; try < 5 && !near; try++ { // the Mac does not stand still between the two
		r, err := m.Read()
		if err != nil {
			t.Fatal(err)
		}
		vm, pages := run("vm_stat"), 0.0
		for _, k := range []string{"Pages free", "File-backed pages", "Pages purgeable"} {
			n, _ := strconv.ParseFloat(regexp.MustCompile(k + ": +([0-9]+)").FindStringSubmatch(vm)[1], 64)
			pages += n
		}
		swap, _ := strconv.ParseFloat(regexp.MustCompile("used = ([0-9.]+)M").FindStringSubmatch(run("sysctl", "-n", "vm.swapusage"))[1], 64)
		free := pages * float64(os.Getpagesize()) / gb
		t.Logf("free %.2f, vm_stat %.2f; swap %.2f, sysctl %.2f; %+v", r.Free, free, r.Swap, swap/1000, r)
		near = math.Abs(r.Free-free) < 0.3 && math.Abs(r.Swap-swap/1000) < 0.1
	}
	if !near {
		t.Fatal("not the numbers of vm_stat and sysctl")
	}
}

func TestProcesses(t *testing.T) {
	m, _ := newMac()
	c := exec.Command("sleep", "20")
	if err := c.Start(); err != nil {
		t.Fatal(err)
	}
	defer c.Wait()
	defer c.Process.Kill()
	var p *Proc
	for i := 0; i < 50 && (p == nil || p.Args != "sleep 20"); i++ {
		procs, err := m.Processes(func(s string) bool { return s == "sleep" })
		if err != nil {
			t.Fatal(err)
		}
		p = procs[c.Process.Pid]
		time.Sleep(20 * time.Millisecond)
	}
	if p == nil || p.Ppid != os.Getpid() || p.Args != "sleep 20" {
		t.Fatalf("%+v", p)
	}
	if _, mem, _, ok := usage(p.Pid); !ok || mem <= 0 {
		t.Fatal("no usage")
	}
}

// One whole look: the numbers, all processes, what the candidates hold.
func look(m *Mac) {
	m.Read()
	procs, _ := m.Processes(candidates)
	for pid, p := range procs {
		if p.Args != "" {
			usage(pid)
		}
	}
}

func BenchmarkLook(b *testing.B) {
	m, _ := newMac()
	look(m)
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		look(m)
	}
}

// The share of one core at the real pace: PACE=30 go test -run Pace -v (so many looks, one every two seconds).
func TestPace(t *testing.T) {
	n, _ := strconv.Atoi(os.Getenv("PACE"))
	if n == 0 {
		t.Skip("PACE is not set")
	}
	m, _ := newMac()
	look(m)
	_, _, before, _ := usage(os.Getpid())
	begun := time.Now()
	for range n {
		time.Sleep(pollS * time.Second)
		look(m)
	}
	_, mem, after, _ := usage(os.Getpid())
	t.Logf("%.1f ms a look, %.2f%% of a core, %.0f MB", 1000*(after-before)/float64(n), 100*(after-before)/time.Since(begun).Seconds(), mem*1000)
}
