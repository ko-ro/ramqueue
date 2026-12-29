package main

// The dashboard: what is going on on this Mac, as a page. It reads the state of the queue and writes one thing to it, how long the person
// has the Mac. Local only: it listens on 127.0.0.1 and answers no other host name.

import (
	"bytes"
	"cmp"
	_ "embed"
	"encoding/json"
	"fmt"
	"io"
	"maps"
	"math"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
)

//go:embed dash.html
var page []byte

const (
	historyS = 3 * 3600.0
	minuteS  = 60.0
	gib      = 1e9 / (1 << 30) // the queue counts 1 GB = 10^9 bytes, macOS and people 2^30
	keepPts  = 120             // two minutes, one point a second
)

type dash struct {
	port   int
	meter  meter
	held   map[string]map[int]float64 // what the runs of this moment held, minute by minute
	spent  map[int]spent
	at     float64 // of the last look at the programs
	day    []Record
	dayOf  string
	mu     sync.Mutex // for what is below
	body   []byte
	bodyAt time.Time
	seen   time.Time // when somebody looked at the page
	left   []any
	pulse  pulse
}

type spent struct {
	born uint64
	cpu  float64
}

// pulse is what moves every second.
type pulse struct {
	Cores []float64  `json:"cores"`
	Load  []float64  `json:"load"` // busy cores
	Held  []float64  `json:"held"` // GB in use, as macOS counts them
	Full  *float64   `json:"full"` // the fastest a fan can turn
	Temp  []*float64 `json:"temp"` // degrees of the processor, the mean; null: the Mac has no such sensor
	Spot  []*float64 `json:"spot"` // the hottest spot
	Fan   []*float64 `json:"fan"`  // the fastest fan, turns a minute
	Swap  []float64  `json:"swap"`
}

func serve(port int) int {
	d := &dash{port: port, held: map[string]map[int]float64{}, left: []any{}, meter: meter{all: true}}
	listen := &http.Server{Addr: fmt.Sprintf("127.0.0.1:%d", port), Handler: d, ReadHeaderTimeout: 5 * time.Second}
	go d.beat()
	go d.keepLooking()
	go d.leftOver()
	fmt.Printf("http://127.0.0.1:%d\n", port)
	return fail(listen.ListenAndServe())
}

func push[T any](list []T, x T) []T {
	list = append(list, x)
	return list[max(0, len(list)-keepPts):]
}

func (d *dash) beat() {
	mac, err := newMac()
	if err != nil {
		fail(err)
		return
	}
	chip := openSMC()
	before := coreTicks()
	for n := 0; ; n++ {
		time.Sleep(time.Second)
		now := coreTicks()
		var busy []float64
		sum := 0.0
		for i := range min(len(now), len(before)) {
			b, idle := float64(now[i][0]-before[i][0]), float64(now[i][1]-before[i][1])
			busy = append(busy, round(b/max(b+idle, 1), 3))
			sum += b / max(b+idle, 1)
		}
		before = now
		var m Measure
		var temp, spot, fan, full *float64
		if n%2 == 0 {
			if m, err = mac.Read(); err != nil {
				fail(err)
				continue
			}
			temp, spot, fan, full = chip.feel()
		}
		d.mu.Lock()
		p := &d.pulse
		p.Cores, p.Load = busy, push(p.Load, round(sum, 2))
		if n%2 == 0 {
			p.Full = full
			p.Held = push(p.Held, round((float64(mac.size)/gb-m.Avail)*gib, 2))
			p.Swap = push(p.Swap, round(m.Swap*gib, 2))
			p.Temp, p.Spot, p.Fan = push(p.Temp, temp), push(p.Spot, spot), push(p.Fan, fan)
		} else if last := len(p.Held) - 1; last >= 0 {
			p.Held, p.Swap = push(p.Held, p.Held[last]), push(p.Swap, p.Swap[last])
			p.Temp, p.Spot, p.Fan = push(p.Temp, p.Temp[last]), push(p.Spot, p.Spot[last]), push(p.Fan, p.Fan[last])
		}
		d.mu.Unlock()
	}
}

// keepLooking: every 2 s while somebody has the page open, else every 15 s, so that it opens with fresh numbers.
func (d *dash) keepLooking() {
	for {
		if all, err := d.look(); err != nil {
			fail(err)
		} else if b, err := toJSON(all); err != nil {
			fail(err)
		} else {
			d.mu.Lock()
			d.body, d.bodyAt = b, time.Now()
			d.mu.Unlock()
		}
		for begun := time.Now(); ; time.Sleep(250 * time.Millisecond) {
			pause := 15 * time.Second
			if d.watched(30 * time.Second) {
				pause = pollS * time.Second
			}
			if time.Since(begun) >= pause {
				break
			}
		}
	}
}

func (d *dash) watched(lately time.Duration) bool {
	d.mu.Lock()
	defer d.mu.Unlock()
	return time.Since(d.seen) < lately
}

// leftOver: servers, browsers and databases nobody uses. Asks Docker and git, so once in two minutes and only while somebody looks.
func (d *dash) leftOver() {
	mac, err := newMac()
	for ; err == nil; time.Sleep(3 * time.Second) {
		if !d.watched(time.Minute) {
			continue
		}
		left := []any{}
		for _, h := range holders(mac) {
			left = append(left, map[string]any{"what": h.What, "whose": h.Whose, "gb": round(h.GB*gib, 2), "why": h.Why})
		}
		d.mu.Lock()
		d.left = left
		d.mu.Unlock()
		time.Sleep(2 * time.Minute)
	}
}

var decimals = regexp.MustCompile(`\d+\.\d+`)

func whereOf(cwd string) string { return cmp.Or(worktreeOf(cwd), filepath.Base(cwd)) }

func view(e *Run, now float64, why string) map[string]any {
	since := e.Started
	if e.State == "waiting" {
		since = e.Asked
	}
	if strings.Contains(why, "GB") {
		why = decimals.ReplaceAllStringFunc(why, func(x string) string {
			v, _ := strconv.ParseFloat(x, 64)
			return fmt.Sprintf("%.1f", v*gib)
		})
	}
	return map[string]any{"project": e.Project, "folder": e.Folder, "kind": e.Kind, "cmd": e.Cmd, "state": e.State, "mem": round(e.Mem*gib, 2), "gb": round(e.GB*gib, 2),
		"cpu": e.CPU, "cores": e.Cores, "min": e.Min, "known": e.Known, "stops": e.Stops, "id": fmt.Sprintf("%d-%d", e.Pid, e.Born), "where": whereOf(e.Cwd),
		"cls": class[e.Cls], "for": math.Round(now - since), "why": why, "alone": e.Alone}
}

func (d *dash) look() (map[string]any, error) {
	m, others, err := d.meter.look()
	if err != nil {
		return nil, err
	}
	now := clock()
	st, _ := readState() // our own copy: what is changed here nobody else sees
	st.see(others, d.meter.procs, now)
	st.tick(m, now, alive)
	_, why := st.next(m, now)
	on := st.running()
	slices.SortStableFunc(on, func(a, b *Run) int { return cmp.Compare(a.Started, b.Started) })
	running, waiting, ended := []any{}, []any{}, []any{}
	var roots []int
	for _, e := range on {
		running, roots = append(running, view(e, now, "")), append(roots, e.Pid)
	}
	for _, e := range st.inLine(now) {
		waiting = append(waiting, view(e, now, why[e.ID]))
	}
	day, count := d.lastDay(now), map[string]int{}
	for i, r := range day {
		count[r.Project]++
		if len(day)-i <= 60 {
			ended = append(ended, map[string]any{"at": r.At, "kind": r.Kind, "project": r.Project, "folder": r.Folder, "gb": round(r.GB*gib, 2), "min": r.Min, "exit": r.Exit,
				"stopped": r.Stopped, "src": r.Src, "where": whereOf(r.Cwd)})
		}
	}
	slices.Reverse(ended)
	projects := slices.SortedFunc(maps.Keys(count), func(a, b string) int { return cmp.Or(count[b]-count[a], cmp.Compare(a, b)) })
	keep := 1.0
	if m.Person {
		keep = 2
	}
	eff, _ := sysctlInt("hw.perflevel1.logicalcpu") // efficiency cores; on Apple chips they come first
	d.mu.Lock()
	left, load := d.left, slices.Clone(d.pulse.Load)
	d.mu.Unlock()
	return map[string]any{"at": now, "mode": mode(), "mine": st.Mine, "total": round(float64(d.meter.mac.size)/gb*gib, 2), "cpus": cores, "avail": round(m.Avail*gib, 2),
		"idle": round(m.Idle, 2), "keep": round(keep*gib, 2), "person": m.Person, "pressure": m.Pressure, "swap": round(m.Swap*gib, 2), "eff": eff, "heat": thermalLevel(),
		"running": running, "waiting": waiting, "programs": d.programs(roots, load), "left": left, "history": d.history(now, on, day), "projects": append([]string{}, projects...),
		"day": len(day), "ended": ended}, nil
}

// lastDay is the recorder's last 24 hours; the files are read again only when they have changed.
func (d *dash) lastDay(now float64) []Record {
	of := ""
	for _, name := range []string{"runs.jsonl.1", "runs.jsonl"} {
		if i, err := os.Stat(filepath.Join(dir, name)); err == nil {
			of += fmt.Sprint(i.Size(), i.ModTime())
		}
	}
	if of != d.dayOf {
		d.day, d.dayOf = records(now-86400), of
	}
	d.day = slices.DeleteFunc(d.day, func(r Record) bool { return r.At < now-86400 })
	return d.day
}

// history: GB per project and minute, from the recorded curve of each run.
func (d *dash) history(now float64, running []*Run, day []Record) map[string]any {
	n, from := int(historyS/minuteS), now-historyS
	out := map[string][]float64{}
	add := func(project string, at int, gb float64) {
		if out[project] == nil {
			out[project] = make([]float64, n)
		}
		out[project][min(at, n-1)] += gb
	}
	for _, r := range day {
		curve, bins := r.Curve, map[int]float64{}
		if len(curve) == 0 {
			curve = []float64{r.GB}
		}
		for i, gb := range curve {
			if t := r.At - r.Min*60 + float64(i)*stepS; from <= t && t <= r.At {
				b := int((t - from) / minuteS)
				bins[b] = max(bins[b], gb)
			}
		}
		for b, gb := range bins {
			add(r.Project, b, gb)
		}
	}
	held := map[string]map[int]float64{}
	for _, e := range running {
		id := fmt.Sprintf("%d-%d", e.Pid, e.Born)
		seen, minute := d.held[id], int(now/minuteS)
		if seen == nil {
			seen = map[int]float64{}
		}
		held[id], seen[minute] = seen, max(seen[minute], e.Mem)
		for b := max(0, int((e.Started-from)/minuteS)); b < n; b++ {
			gb, known := seen[int((from+float64(b)*minuteS)/minuteS)]
			if !known {
				gb = e.Mem
			}
			add(e.Project, b, gb)
		}
	}
	d.held = held // what has ended goes out
	for _, v := range out {
		for i := range v {
			v[i] = round(v[i]*gib, 1)
		}
	}
	return map[string]any{"from": from, "step": minuteS, "projects": out}
}

var (
	dockerLine = regexp.MustCompile(`Virtualization\.VirtualMachine|com\.docker|Docker\.app`)
	claudeLine = regexp.MustCompile(`(?:^|/)claude(?:\s|$)|/claude/versions/`)
	appLine    = regexp.MustCompile(`/([^/]+)\.app/Contents`)
	brewLine   = regexp.MustCompile(`^/opt/homebrew/Cellar/([\w.+-]+?)(?:@[\d.]+)?/`)
)

const small = "Everything small"

func appOf(p *Proc, isRun bool) string {
	name, _, _ := strings.Cut(p.Args, " ")
	name = name[strings.LastIndexByte(name, '/')+1:]
	switch line := p.Comm + " " + p.Args; {
	case isRun:
		return "Test runs and builds"
	case dockerLine.MatchString(line):
		return "Docker"
	case claudeLine.MatchString(line):
		return "Claude Code"
	case strings.Contains(line, "CoreSimulator") || strings.Contains(line, "launchd_sim"):
		return "iPhone simulator"
	case strings.Contains(line, "ms-playwright") || strings.Contains(line, "chrome-headless-shell"):
		return "Test browsers"
	}
	if m := appLine.FindStringSubmatch(p.Args); m != nil {
		return m[1]
	}
	brew := brewLine.FindStringSubmatch(p.Args)
	if brew != nil {
		name = brew[1]
	}
	switch {
	case name == "node" || name == "npm" || name == "next-server":
		return "Node programs"
	case strings.HasPrefix(strings.ToLower(name), "python"):
		return "Python"
	case strings.HasPrefix(p.Args, "/System/") || strings.HasPrefix(p.Args, "/usr/libexec/"):
		return "macOS itself"
	case brew != nil:
		return strings.ToUpper(name[:1]) + name[1:]
	}
	return small
}

// programs: memory and cores by program. macOS tells us nothing about the processes of other users (its own services), so what they use of
// the processor stands together with the kernel.
func (d *dash) programs(roots []int, load []float64) []any {
	type row struct {
		Name  string  `json:"name"`
		GB    float64 `json:"gb"`
		Cores float64 `json:"cores"`
		Count int     `json:"count"`
	}
	now, runs, rows, last := clock(), family(children(d.meter.procs), roots...), map[string]*row{small: {Name: small}}, map[int]spent{}
	known := 0.0
	for pid, p := range d.meter.procs {
		born, mem, cpu, ok := usageAlone(pid)
		if !ok {
			continue
		}
		last[pid] = spent{born, cpu}
		name := appOf(p, runs[pid])
		r := rows[name]
		if r == nil {
			r = &row{Name: name}
			rows[name] = r
		}
		r.GB, r.Count = r.GB+mem*gib, r.Count+1
		if old, seen := d.spent[pid]; seen && old.born == born {
			used := max(0, cpu-old.cpu) / max(now-d.at, .1)
			r.Cores, known = r.Cores+used, known+used
		}
	}
	first := d.spent == nil
	d.spent, d.at = last, now
	list := slices.SortedFunc(maps.Values(rows), func(a, b *row) int { return cmp.Compare(b.GB/3+b.Cores, a.GB/3+a.Cores) })
	out, rest := []any{}, rows[small]
	if n := min(2, len(load)); n > 0 && !first {
		sum := 0.0
		for _, x := range load[len(load)-n:] {
			sum += x
		}
		if hidden := sum/float64(n) - known; hidden > .1 {
			out = append(out, row{Name: "Kernel and system services", Cores: round(hidden, 2)})
		}
	}
	shown := 0
	for _, r := range list {
		if r == rest {
			continue
		}
		if shown < 12 && (r.GB >= .3 || r.Cores >= .1) {
			shown++
			out = append(out, row{r.Name, round(r.GB, 2), round(r.Cores, 2), r.Count})
		} else {
			rest.GB, rest.Cores = rest.GB+r.GB, rest.Cores+r.Cores
		}
	}
	return append(out, row{Name: small, GB: round(rest.GB, 2), Cores: round(rest.Cores, 2)})
}

func (d *dash) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	host, _, _ := strings.Cut(r.Host, ":")
	if host != "127.0.0.1" && host != "localhost" {
		http.Error(w, "only from this Mac", http.StatusForbidden)
		return
	}
	if r.Method == http.MethodPost {
		d.keepForPerson(w, r)
		return
	}
	d.mu.Lock()
	if r.URL.Path != "/pulse.json" {
		d.seen = time.Now()
	}
	body, fresh := d.body, time.Since(d.bodyAt) < time.Minute
	beats, _ := toJSON(d.pulse)
	beating := d.pulse.Cores != nil
	d.mu.Unlock()
	switch r.URL.Path {
	case "/":
		first := []byte("null")
		if fresh && beating { // the page is drawn at once, with the numbers in it
			first = slices.Concat([]byte(`{"data":`), body, []byte(`,"pulse":`), beats, []byte("}"))
		}
		first = bytes.ReplaceAll(first, []byte("<"), []byte(`\x3c`)) // a script tag in a name stays text
		answer(w, bytes.Replace(page, []byte("/*first*/null"), first, 1), "text/html; charset=utf-8")
	case "/pulse.json":
		answer(w, beats, "application/json")
	case "/data.json":
		if !fresh { // looking fails or has not begun: the page says so
			http.Error(w, "no numbers", http.StatusServiceUnavailable)
			return
		}
		answer(w, body, "application/json")
	default:
		http.NotFound(w, r)
	}
}

// keepForPerson is /mine with {"minutes": n}. Only from this page: another site cannot send this content type here without asking first.
func (d *dash) keepForPerson(w http.ResponseWriter, r *http.Request) {
	own := r.Host == fmt.Sprintf("127.0.0.1:%d", d.port) || r.Host == fmt.Sprintf("localhost:%d", d.port)
	if !own || r.Header.Get("Origin") != "http://"+r.Host || r.Header.Get("Content-Type") != "application/json" || r.URL.Path != "/mine" {
		http.Error(w, "only from the page itself", http.StatusForbidden)
		return
	}
	var ask struct{ Minutes *float64 }
	if err := json.NewDecoder(io.LimitReader(r.Body, 200)).Decode(&ask); err != nil || ask.Minutes == nil || !(*ask.Minutes >= 0 && *ask.Minutes <= mineMax) {
		http.Error(w, "minutes from 0 to 480", http.StatusBadRequest)
		return
	}
	until, err := keepFor(fmt.Sprint(*ask.Minutes))
	if err != nil {
		fail(err)
		http.Error(w, "the queue does not answer", http.StatusServiceUnavailable)
		return
	}
	b, _ := toJSON(map[string]float64{"mine": until})
	answer(w, b, "application/json")
}

func answer(w http.ResponseWriter, body []byte, kind string) {
	w.Header().Set("Content-Type", kind)
	w.Header().Set("Cache-Control", "no-store")
	w.Write(body)
}
