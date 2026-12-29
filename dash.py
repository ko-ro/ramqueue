#!/usr/bin/env python3
"""What is going on on this Mac, as a page: processor, memory, heat, and the runs of the queue. Reads the state of ramqueue.py;
writes one thing to it, how long the person has the Mac (ramqueue.py mine).

usage: dash.py [port]     then http://127.0.0.1:<port>  (default 4747; ?demo shows invented runs)
Local only: listens on 127.0.0.1 and answers no other host name."""
import collections, ctypes, http.server, json, os, re, sys, threading, time

os.environ["LC_ALL"] = "en_US.UTF-8"  # sysctl writes a decimal comma and lsof escapes the names of folders in other locales
HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 4747
HOURS, STEP = 3, 60

sys.path.insert(0, HERE)
import ramqueue as h

meter = h.Meter()
cache = {"at": 0, "seen": 0, "body": b"{}"}
slow = {"left": []}
GIB = 1e9 / 2**30  # the queue counts 1 GB = 10^9 bytes, macOS and people 2^30
live = collections.defaultdict(dict)  # what the runs of this moment held, minute by minute


load = collections.deque(maxlen=120)  # busy cores, one point a second
held = collections.deque(maxlen=120)  # GB in use, as macOS counts them, one point a second (measured every other one)
pulse = {"cores": []}
spent = {}  # processor seconds of each process at the last look


def core_ticks():
    """[(busy, idle)] of every core since the start of the Mac (host_processor_info, PROCESSOR_CPU_LOAD_INFO)."""
    n, info, size = ctypes.c_uint(), ctypes.POINTER(ctypes.c_uint)(), ctypes.c_uint()
    if h._libc.host_processor_info(HOST, 2, ctypes.byref(n), ctypes.byref(info), ctypes.byref(size)):
        raise OSError("host_processor_info")
    got = [(info[i * 4] + info[i * 4 + 1] + info[i * 4 + 3], info[i * 4 + 2]) for i in range(n.value)]
    h._libc.vm_deallocate(ctypes.c_uint.in_dll(h._libc, "mach_task_self_"), ctypes.c_size_t(ctypes.addressof(info.contents)), ctypes.c_size_t(size.value * 4))
    return got


HOST = h._libc.mach_host_self()
EFF = int(h.out("sysctl", "-n", "hw.perflevel1.logicalcpu").strip() or 0)  # efficiency cores; on Apple chips they come first (ioreg, cluster-type)


try:
    import smc
    chip = smc.SMC()
    HOT = [n for n in chip.names() if n[:2] in ("Tp", "Te")]  # the sensors on the cores
except (OSError, AttributeError) as err:
    print("sensors:", repr(err), file=sys.stderr)
    chip, HOT = None, []


def sensors():
    """Degrees of the processor (mean, hottest spot) and the fans in turns a minute; None where the Mac has no such sensor."""
    if not chip:
        return {"temp": None, "spot": None, "fans": []}
    t = [v for n in HOT if isinstance(v := chip.read(n), float) and 10 < v < 130]
    fans = [[chip.read(f"F{i}{k}") or 0 for k in ("Ac", "Mn", "Mx")] for i in range(chip.read("FNum") or 0)]
    return {"temp": round(sum(t) / len(t)) if t else None, "spot": round(max(t)) if t else None, "fans": [[round(x) for x in f] for f in fans]}


def in_use():
    """GB in use, by the same count of what is available as h.Meter.read()."""
    vm = dict(re.findall(r'^"?([\w -]+)"?:\s+(\d+)', h.out("vm_stat"), re.M))
    level, size = map(int, h.out("sysctl", "-n", "kern.memorystatus_level", "hw.memsize").split())
    free = sum(int(vm[k]) for k in ("Pages free", "File-backed pages", "Pages purgeable")) * os.sysconf("SC_PAGE_SIZE")
    return round((size - free - max(0, level / 100 - h.LEVEL_FLOOR) * size) / 2**30, 2)


trail = {k: collections.deque(maxlen=120) for k in ("temp", "spot", "fan", "swap")}  # the same two minutes


def feel():
    """Adds one point of temperature (mean, hottest spot), of the faster fan in rpm and of swap in GB."""
    s = sensors()
    trail["temp"].append(s["temp"])
    trail["spot"].append(s["spot"])
    trail["fan"].append(max((f[0] for f in s["fans"]), default=None))
    pulse["full"] = max((f[2] for f in s["fans"]), default=None)
    trail["swap"].append(round(float(re.search(r"used = ([\d.]+)M", h.out("sysctl", "-n", "vm.swapusage"))[1]) / 1024, 2))


def beat():
    before, n = core_ticks(), 0
    while True:
        time.sleep(1)
        n += 1
        try:
            now = core_ticks()
            cores = []
            for (b0, i0), (b1, i1) in zip(before, now):
                b, i = (b1 - b0) % 2**32, (i1 - i0) % 2**32
                cores.append(round(b / max(b + i, 1), 3))
            before, pulse["cores"] = now, cores
            load.append(round(sum(cores), 2))
            if n % 2 and held:
                for d in (held, *trail.values()):
                    d.append(d[-1])
            else:
                held.append(in_use())
                feel()
        except (OSError, ValueError, KeyError, IndexError, TypeError, h.subprocess.SubprocessError) as err:
            print("cores:", repr(err), file=sys.stderr)


def cores_of(procs):
    """{pid: cores in use}, from the processor time since the last look; ps answers for the processes of other users."""
    now, out, seen = time.time(), {}, {}
    for pid, p in procs.items():
        u = h._Usage()
        if h._libc.proc_pid_rusage(pid, 2, ctypes.byref(u)) or u.exit:
            out[pid] = p[2] / 100
            continue
        seen[pid] = (u.start, (u.user + u.system) * h.TICK_S)
        old = spent.get("by", {}).get(pid)
        fresh = old and old[0] == u.start and now - spent["at"] < 10
        out[pid] = max(0, seen[pid][1] - old[1]) / max(now - spent["at"], .1) if fresh else p[2] / 100
    spent.update(at=now, by=seen)
    return out


def app_of(pid, p, runs):
    line = p[3] + " " + p[4]
    if pid in runs:
        return "Test runs and builds"
    if re.search(r"Virtualization\.VirtualMachine|com\.docker|Docker\.app", line):
        return "Docker"
    if re.search(r"(?:^|/)claude(?:\s|$)|/claude/versions/", line):
        return "Claude Code"
    if "CoreSimulator" in line or "launchd_sim" in line:
        return "iPhone simulator"
    if "ms-playwright" in line or "chrome-headless-shell" in line:
        return "Test browsers"
    got = re.search(r"/([^/]+)\.app/Contents", line)
    if got:
        return got[1]
    brew = re.match(r"/opt/homebrew/Cellar/([\w.+-]+?)(?:@[\d.]+)?/", p[4])
    name = brew[1] if brew else os.path.basename(p[4].split(" ")[0])  # ps cuts its comm column at 16 letters, so the command line is read
    if name == "node" or name in ("npm", "next-server"):
        return "Node programs"
    if name.lower().startswith("python"):
        return "Python"
    return "macOS itself" if p[4].startswith(("/System/", "/usr/libexec/")) else name.capitalize() if brew else "Everything small"


def programs(procs, roots):
    runs, sums, count = h.tree(roots, h.children(procs)), collections.Counter(), collections.Counter()
    busy, by = collections.Counter(), cores_of(procs)
    for pid, p in procs.items():
        u, name = h.usage(pid), app_of(pid, p, runs)
        busy[name] += by[pid]
        if u:
            sums[name] += u[1]
            count[name] += 1
    names = sorted(set(sums) | set(busy), key=lambda n: -(sums[n] / 3 + busy[n]))
    top = [n for n in names if (sums[n] >= 0.3 or busy[n] >= 0.1) and n != "Everything small"][:12]
    rest, small = (sum(v for n, v in c.items() if n not in top) for c in (sums, busy))
    hidden = sum(list(load)[-2:]) / max(len(list(load)[-2:]), 1) - sum(busy.values())  # the kernel, and what ended between two looks
    more = [{"name": "Kernel and short jobs", "gb": 0, "cores": round(hidden, 2), "count": 0}] if hidden > 0.1 else []
    return more + [{"name": n, "gb": round(sums[n], 2), "cores": round(busy[n], 2), "count": count[n]} for n in top] + [{"name": "Everything small", "gb": round(rest, 2), "cores": round(small, 2), "count": 0}]


def history(now, running):
    """GB per project and minute, from the recorded curve of each run."""
    n, start = HOURS * 3600 // STEP, now - HOURS * 3600
    out = collections.defaultdict(lambda: [0.0] * n)
    for r in h.rows("runs.jsonl", start):
        began, bins = r["at"] - r["min"] * 60, {}
        for i, gb in enumerate(r.get("curve") or [r["gb"]]):
            t = began + i * h.STEP_S
            if start <= t <= r["at"]:
                b = int((t - start) / STEP)
                bins[b] = max(bins.get(b, 0), gb)
        for b, gb in bins.items():
            out[r["project"]][min(b, n - 1)] += gb
    for e in running:
        seen = live[f"{e['pid']}-{e['born']}"]
        seen[int(now // STEP)] = max(seen.get(int(now // STEP), 0), e["mem"])
        for b in range(max(0, int((e["started"] - start) / STEP)), n):
            out[e["project"]][b] += seen.get(int((start + b * STEP) // STEP), e["mem"])
    for gone in set(live) - {f"{e['pid']}-{e['born']}" for e in running}:
        del live[gone]
    return {"from": start, "step": STEP, "projects": {p: [round(x * GIB, 1) for x in v] for p, v in out.items()}}


def human(x):
    """Every size in the gigabytes that macOS shows."""
    if isinstance(x, list):
        return [human(v) for v in x]
    return {k: round(v * GIB, 2) if k in SIZES and isinstance(v, (int, float)) else re.sub(r"\d+\.\d+", lambda g: f"{float(g[0]) * GIB:.1f}", v)
            if k == "why" and "GB" in v else human(v) if isinstance(v, (dict, list)) else v for k, v in x.items()} if isinstance(x, dict) else x


SIZES = {"total", "avail", "keep", "swap", "mem", "gb"}


def view(e, now, why=""):
    keep = ("project", "folder", "kind", "cmd", "state", "mem", "gb", "cpu", "cores", "min", "known", "stops")
    return {**{k: e.get(k) for k in keep}, "id": f"{e['pid']}-{e['born']}", "where": h.worktree_of(e["cwd"]) or os.path.basename(e["cwd"]),
            "cls": h.CLASS[e["cls"]], "for": round(now - (e["asked"] if e["state"] == "waiting" else e["started"])), "why": why, "alone": bool(e.get("alone"))}


def look():
    (m, others), now, st = meter.look(), time.time(), h.peek()  # st is our own copy: see() and tick() change it, nobody else sees that
    h.see(st, others, meter.procs, now)
    h.tick(st, m, now, h.alive)
    _, why = h.next_run(st, m, now)
    running = sorted(h.running_now(st), key=lambda e: e["started"])
    keep = h.RESERVE[m["person"]]
    day = [r for r in h.rows("runs.jsonl", now - 86400)]
    return {
        "at": now, "mode": h.mode(), "mine": st["mine"], "total": round(int(h.out("sysctl", "-n", "hw.memsize")) / h.GB, 1), "cpus": os.cpu_count(),
        "avail": round(m["avail"], 2), "idle": round(m["idle"], 2), "keep": keep[0], "person": m["person"], "pressure": m["pressure"],
        "swap": round(m["swap"], 1), "eff": EFF, "heat": int((h.out("notifyutil", "-g", "com.apple.system.thermalpressurelevel").split() or ["0"])[-1]), "running": [view(e, now) for e in running],
        "waiting": [view(e, now, why.get(e["id"], "")) for e in h.in_line(st, now)],
        "programs": programs(meter.procs, [e["pid"] for e in running]), "left": slow["left"], "history": history(now, running),
        "projects": [p for p, _ in collections.Counter(r["project"] for r in day).most_common()], "day": len(day),
        "ended": [{**{k: r.get(k) for k in ("at", "kind", "project", "folder", "gb", "min", "exit", "stopped", "src")},
                   "where": h.worktree_of(r["cwd"]) or os.path.basename(r["cwd"])} for r in day[-60:][::-1]],
    }


def left_over():
    """Servers, browsers and databases nobody uses; asks Docker and git, so once in two minutes and beside the page."""
    while True:
        try:
            if time.time() - cache["seen"] < 60:  # only while somebody looks at the page
                procs, found, known = h.processes(), [], {}
                cwd = lambda p: known.setdefault(p, None) or known.__setitem__(p, h.cwd_of(p)) or known[p]
                found += h.idle_processes(procs, lambda p: (h.usage(p) or (0, 0, 0))[1], cwd, h.worktree_over, {})
                try:
                    found += h.idle_databases(h.peek()["databases"], h.database_traffic(), time.time())
                except Exception:
                    pass  # no Docker
                slow["left"] = [{"what": a, "whose": b, "gb": round(c, 2), "why": d} for a, b, c, d in sorted(found, key=lambda f: -f[2])]
                time.sleep(120)
        except Exception as err:
            print("left over:", repr(err), file=sys.stderr)
        time.sleep(3)


def beats():
    return json.dumps({"cores": pulse["cores"], "load": list(load), "held": list(held), "full": pulse.get("full"), **{k: list(v) for k, v in trail.items()}}).encode()


def keep_looking():
    """Every 2 s while somebody has the page open, else every 15 s, so that it opens with fresh numbers."""
    while True:
        try:
            body = json.dumps(human(look()), ensure_ascii=False).encode()
            cache.update(body=body, at=time.time())
        except Exception as err:
            print("look:", repr(err), file=sys.stderr)
        begun = time.time()
        while time.time() - begun < (2 if time.time() - cache["seen"] < 30 else 15):
            time.sleep(0.25)


class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.headers.get("Host", "").split(":")[0] not in ("127.0.0.1", "localhost"):
            return self.send_error(403)
        path = self.path.split("?")[0]
        if path == "/":
            cache["seen"] = time.time()
            first = b'{"data":%s,"pulse":%s}' % (cache["body"], beats()) if time.time() - cache["at"] < 60 else b"null"  # the page is drawn at once, with the numbers in it
            page = open(os.path.join(HERE, "dash.html"), "rb").read()
            return self.answer(page.replace(b"/*first*/null", first.replace(b"<", b"\\x3c")), "text/html; charset=utf-8")  # a script tag in a name stays text
        if path == "/pulse.json":
            return self.answer(beats(), "application/json")
        if path != "/data.json":
            return self.send_error(404)
        cache["seen"] = time.time()
        if time.time() - cache["at"] > 60:  # looking fails or has not begun: the page says so
            return self.send_error(503)
        self.answer(cache["body"], "application/json")

    def do_POST(self):
        """/mine with {"minutes": n}. Only from this page: another site cannot send this content type here without asking first."""
        here = self.headers.get("Host", "")
        if here not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}") or self.headers.get("Origin") != "http://" + here \
                or self.headers.get("Content-Type") != "application/json" or self.path != "/mine":
            return self.send_error(403)
        try:
            until = h.mine(json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 200)))["minutes"])
        except (ValueError, KeyError, TypeError):
            return self.send_error(400)
        except (OSError, TimeoutError) as err:
            print("mine:", repr(err), file=sys.stderr)
            return self.send_error(503)
        self.answer(json.dumps({"mine": until}).encode(), "application/json")

    def answer(self, body, kind):
        self.send_response(200)
        for k, v in (("Content-Type", kind), ("Content-Length", str(len(body))), ("Cache-Control", "no-store")):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    threading.Thread(target=left_over, daemon=True).start()
    threading.Thread(target=beat, daemon=True).start()
    threading.Thread(target=keep_looking, daemon=True).start()
    print(f"http://127.0.0.1:{PORT}", flush=True)
    http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Page).serve_forever()
