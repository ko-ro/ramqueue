package main

// Who holds memory for nothing: only listed, never ended.

import (
	"cmp"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
)

const idleDatabaseS = 30 * 60.0

var (
	server      = regexp.MustCompile(`next-server|next/dist/bin/next (?:dev|start)|\bnext (?:dev|start)\b|nest(?:\.js)? start|dist/(?:src/)?main(?:\.js)?\b|vite(?:\.js)?(?: |$)`)
	testBrowser = regexp.MustCompile(`chrome-headless-shell|ms-playwright/`)
	driver      = regexp.MustCompile(`xcodebuild|appium|WebDriverAgent`)
	worktree    = regexp.MustCompile(`/(?:workspaces/[^/]+|\.?worktrees)/([^/]+)`)
	database    = regexp.MustCompile(`postgres|postgis|mysql|maria|mongo|redis|valkey|clickhouse`)
	received    = regexp.MustCompile(`(?m)^\s*eth\d+:\s*(\d+)`)
	memUse      = regexp.MustCompile(`(?m)^(\S+) ([\d.]+)([KMG])iB`)
)

type holder struct {
	What, Whose string
	GB          float64
	Why         string
}

// worktreeOf is the name of the worktree a folder belongs to, by the usual places of worktrees; "" when it is in none.
func worktreeOf(cwd string) string {
	if m := worktree.FindStringSubmatch(cwd); m != nil {
		return m[1]
	}
	return ""
}

func ownerOf(cwd string) string {
	if w := worktreeOf(cwd); w != "" {
		return w
	}
	parts := strings.Split(cwd, "/")
	return strings.Join(parts[max(0, len(parts)-3):], "/")
}

// worktreeOver: why a server in this folder serves nobody; "" when its worktree is still in use. A fresh worktree, whose branch has no
// commit of its own yet, is in use.
func worktreeOver(cwd string) string {
	if _, err := os.Stat(cwd); os.IsNotExist(err) {
		return "its folder is gone"
	}
	git := func(a ...string) (string, bool) {
		out, err := ask(10*time.Second, append([]string{"git", "-C", cwd}, a...)...)
		return strings.TrimSpace(out), err == nil
	}
	dirs, _ := git("rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
	own, common, two := strings.Cut(dirs, "\n")
	branch, _ := git("symbolic-ref", "--short", "-q", "HEAD")
	if !two || own == common || branch == "" {
		return "" // not a linked worktree on a branch
	}
	log, _ := git("reflog", "show", "--format=%H", branch)
	commits := strings.Fields(log)
	if head, _ := git("rev-parse", "HEAD"); len(commits) == 0 || head == commits[len(commits)-1] {
		return ""
	}
	for _, main := range []string{"origin/main", "main"} {
		if _, ok := git("rev-parse", "-q", "--verify", main); ok {
			if _, merged := git("merge-base", "--is-ancestor", "HEAD", main); merged {
				return "its branch is merged"
			}
			break
		}
	}
	return ""
}

// idleProcesses: servers, test browsers and simulators. What it asks the machine is given, so that the rules can be tried without one.
func idleProcesses(procs map[int]*Proc, gb func(int) float64, cwd func(int) string, over func(string) string, booted map[string]string) []holder {
	kids, webkit := children(procs), false
	var found []holder
	weigh := func(pids map[int]bool) (sum float64) {
		for p := range pids {
			sum += gb(p)
		}
		return
	}
	for _, p := range procs { // WebKit's helpers (.xpc) are children of launchd by design: left over only when no test WebKit is on
		webkit = webkit || strings.Contains(p.Args, "ms-playwright/webkit") && !strings.Contains(p.Args, ".xpc/")
	}
	for pid, p := range procs {
		if testBrowser.MatchString(p.Args) && p.Ppid <= 1 && !(webkit && strings.Contains(p.Args, ".xpc/")) {
			found = append(found, holder{"test browser", ownerOf(cwd(pid)), weigh(family(kids, pid)), "its test is gone"})
		} else if up := procs[p.Ppid]; server.MatchString(p.Args) && (up == nil || !server.MatchString(up.Args)) {
			if why := over(cwd(pid)); why != "" {
				found = append(found, holder{"server", ownerOf(cwd(pid)), weigh(family(kids, pid)), why})
			}
		}
	}
	for udid, name := range booted {
		var roots []int
		for pid, p := range procs {
			if strings.Contains(p.Args, "launchd_sim") && strings.Contains(p.Args, udid) {
				roots = append(roots, pid)
			}
		}
		inside, driven := family(kids, roots...), false
		for pid, p := range procs {
			driven = driven || !inside[pid] && (strings.Contains(p.Args, udid) || driver.MatchString(p.Args))
		}
		if len(inside) > 0 && !driven {
			found = append(found, holder{"simulator", name, weigh(inside), "booted, no run uses it"})
		}
	}
	return found
}

// idleDatabases: databases without network traffic for 30 minutes. seen is what earlier looks wrote; it is brought up to date. A few
// packets of the network itself do not count.
func idleDatabases(seen, traffic map[string][2]float64, now float64) []holder {
	var found []holder
	for name, t := range traffic {
		last, known := seen[name]
		if !known || math.Abs(t[0]-last[0]) > 20_000 {
			seen[name] = [2]float64{t[0], now}
		} else if now-last[1] >= idleDatabaseS {
			found = append(found, holder{"database", name, t[1], fmt.Sprintf("nobody asked for %.0f min (Docker's memory)", (now-last[1])/60)})
		}
	}
	for name := range seen {
		if _, on := traffic[name]; !on {
			delete(seen, name)
		}
	}
	return found
}

// databaseTraffic: bytes received so far and GB of the running database containers. Reads counters only, asks no database.
func databaseTraffic() map[string][2]float64 {
	got, names := map[string][2]float64{}, []string{}
	list, _ := ask(20*time.Second, "docker", "ps", "--format", "{{.Names}}\t{{.Image}}")
	for _, line := range strings.Split(list, "\n") {
		if name, image, _ := strings.Cut(line, "\t"); database.MatchString(image) {
			names = append(names, name)
		}
	}
	if len(names) == 0 {
		return got
	}
	stats, _ := ask(20*time.Second, append([]string{"docker", "stats", "--no-stream", "--format", "{{.Name}} {{.MemUsage}}"}, names...)...)
	size := map[string]float64{}
	for _, m := range memUse.FindAllStringSubmatch(stats, -1) {
		n, _ := strconv.ParseFloat(m[2], 64)
		size[m[1]] = n * map[string]float64{"K": 1 << 10, "M": 1 << 20, "G": 1 << 30}[m[3]] / gb
	}
	for _, name := range names {
		net, _ := ask(20*time.Second, "docker", "exec", name, "cat", "/proc/net/dev")
		bytes := 0.0
		for _, m := range received.FindAllStringSubmatch(net, -1) {
			n, _ := strconv.ParseFloat(m[1], 64)
			bytes += n
		}
		got[name] = [2]float64{bytes, size[name]}
	}
	return got
}

// holders is everything above on this Mac, the biggest first. No Docker or no Xcode: that part is empty.
func holders(mac *Mac) []holder {
	procs, err := mac.Processes(func(string) bool { return true })
	if err != nil {
		return nil
	}
	booted, folders := map[string]string{}, map[int]string{}
	for _, p := range procs {
		if strings.Contains(p.Args, "launchd_sim") {
			out, _ := ask(20*time.Second, "xcrun", "simctl", "list", "devices", "booted", "-j")
			var list struct {
				Devices map[string][]struct{ Udid, Name, State string }
			}
			json.Unmarshal([]byte(out), &list)
			for _, ds := range list.Devices {
				for _, d := range ds {
					if d.State == "Booted" {
						booted[d.Udid] = d.Name
					}
				}
			}
			break
		}
	}
	found := idleProcesses(procs, func(pid int) float64 { _, m, _, _ := usage(pid); return m }, func(pid int) string {
		if folders[pid] == "" {
			folders[pid] = cwdOf(pid)
		}
		return folders[pid]
	}, worktreeOver, booted)
	found = append(found, lookAtDatabases()...)
	slices.SortFunc(found, func(a, b holder) int { return cmp.Compare(b.GB, a.GB) })
	return found
}

// lookAtDatabases remembers their traffic in the state and says which are idle.
func lookAtDatabases() (idle []holder) {
	if traffic := databaseTraffic(); len(traffic) > 0 {
		queue(func(st *State) error {
			if st.Databases == nil {
				st.Databases = map[string][2]float64{}
			}
			idle = idleDatabases(st.Databases, traffic, clock())
			return nil
		})
	}
	return idle
}
