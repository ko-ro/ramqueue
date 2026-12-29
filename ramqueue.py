#!/usr/bin/env python3
"""ramqueue: a queue for the heavy commands (test suites, builds, type checks) of many Claude Code sessions on one Mac.

usage:
  ramqueue.py hook                  the PreToolUse(Bash) hook, put in place by install.py. rules.py says what is heavy and what is
                                    never allowed; its question "is there a place" is answered here
  ramqueue.py run -- <command…>     for the big runs, on purpose: waits for a place, runs the command, gives back its exit code; is
                                    stopped and started again by itself when the memory gets tight
  ramqueue.py run --alone -- <command…>  the same for a measurement: starts when nothing heavy is on, and nothing heavy starts
                                    beside it for its first 20 minutes; says at the end whether it was alone
  ramqueue.py mine <minutes>        the Mac is for the person: nothing heavy starts for so long (480 at most), what is on goes to
                                    its end; "mine 0" ends it
  ramqueue.py status                who runs, who waits and why, what is free, who holds memory for nothing
  ramqueue.py table [hours]         what each kind of run took (peak memory, cores, minutes), default 24 hours
  ramqueue.py forget <kind> [folder]  what such runs took in this folder of the repository until now does not count any more (a
                                    change has made them lighter)
  ramqueue.py watch [minutes]       the recorder: writes what the runs take; the hook starts it, it ends after 10 idle minutes
No daemon: whoever waits or runs does a share of the queue's work under one lock. State in ~/.claude/ramqueue (RAMQUEUE_DIR):
mode ("on"; anything else: the queue only watches), state.json, runs.jsonl (recorder), forgotten.jsonl, shadow.jsonl. When the
queue fails, the simple limit of 2 runs in rules.py answers. How it decides: README.md. Tests: python3 test_ramqueue.py
"""
import collections, contextlib, ctypes, fcntl, importlib.util, io, json, math, os, re, shlex, signal, stat, subprocess, sys, time, zlib

DIR = os.environ.get("RAMQUEUE_DIR") or os.path.expanduser("~/.claude/ramqueue")
RULES = os.environ.get("RAMQUEUE_RULES") or os.path.join(os.path.dirname(os.path.realpath(__file__)), "rules.py")
GB = 1e9

# The knobs. Memory in GB, time in seconds.
POLL_S = 2
CEILING = 6            # never more runs than this, whatever the measurements say
FLOOR = 2              # so many runs at once go whatever the estimates say, while the pressure is 1 and swap does not grow
STEP_S = 30            # one point of a learned memory curve
RESERVE = {True: (2.0, 1.0), False: (1.0, 0.0)}  # GB and cores left for the person: at the Mac / away
LEVEL_FLOOR = 0.42     # macOS may compress idle memory of others down to this share of uncompressed memory (sysctl
                       # kern.memorystatus_level); what is above it counts as available too, below it only free and caches
PERSON_S = 5 * 60      # a key or the mouse in this time = at the Mac
TIGHT_S = 10           # memory pressure 2 for this long with more runs than the floor = tight (4 = at once, for any number)
SWAP_GB, SWAP_S = 1.0, 30  # swap that grew by this much in this time = tight
CALM_S = 30            # after it was tight, nothing over the floor for this long, and beside others nobody who was stopped
GRANT_S = 30           # a place given by the hook is held this long for a run that ps does not show yet
STOP_GAP_S = 20        # between two stops: longer than GRACE_S, so the first one is over and has shown its effect
MAX_STOPS = 2          # then the run is not stopped again
HOLD_S = 10 * 60       # whoever is first in line and waited this long is not passed any more
ALONE_S = 20 * 60      # so long nothing starts beside a run that has the Mac alone, and so long the line stands still for those that
                       # wait for it; after each of the two the others go first for HOLD_S
BATTERY = ((10, 0), (30, 1))  # without a charger: below so many % only so many heavy runs at once. Almost empty, macOS may take
                       # the fast cores away
MINE_MAX = 8 * 60      # minutes the person can keep the Mac for in one go
FRESH_S = 60           # a waiting owner that did not look for this long is passed over (suspended, not dead)
GHOST_S = 15 * 60      # who asks again in this time after its wait was cut off has its old place
HUNG_S = 20 * 60       # a run whose whole tree used no processor for this long in a row hangs and is not counted
GRACE_S = 15           # from SIGTERM to SIGKILL, for a run to clean up (drop its test database)
LEFT_S = 5             # what a finished command left behind has this long to end by itself (a cleaner at work)
SHORT_MIN, LONG_MIN = 2, 15
ASK_S = 2              # for the folder of a run: lsof and git answer in 0.03 s, a dead network folder never
FILE_MAX = 5e6         # bytes of a file of the recorder, then it is put aside

RELEASE, SHORT, NORMAL, LONG = range(4)
CLASS = ("release", "short", "normal", "long")
# The line is one line by time. A class is only a start in it, in seconds: a short run stands as if it had asked half an
# hour earlier, a release ten minutes, so it passes nobody who has waited longer than that.
START = {RELEASE: -600, SHORT: -1800, NORMAL: 0, LONG: 0}
# First guess per kind until the recorder knows better: peak GB, cores, minutes (measured on an M3 Pro).
GUESS = {"browser": (2.5, 1.5, 3), "browser-all": (10.0, 5.0, 45), "int": (2.5, 3.0, 4), "unit": (2.0, 2.0, 2),
         "typecheck": (2.0, 1.5, 0.3), "build": (2.0, 2.0, 0.5), "install": (1.5, 2.0, 1), "check": (6.0, 5.0, 12), "other": (3.0, 3.0, 10)}


# ---------------------------------------------------------------- the decisions: no clock, no machine, no files in here

def waited(e, now):
    return now - e["asked"]


def order(e):
    return e["asked"] + START[e["cls"]]


def in_line(st, now):
    """Who waits, in the order of the turns: by time. The projects on this Mac share it: while one has nothing on, its first
    run stands before the runs of those that have, but passes nobody who has waited ten minutes."""
    line = sorted((e for e in st["runs"] if e["state"] == "waiting" and now - e["beat"] < FRESH_S), key=order)
    on = {e["project"] for e in running_now(st)}
    first = [next(e for e in line if e["project"] == p) for p in {e["project"] for e in line} - on]
    held = max((n + 1 for n, e in enumerate(line) if waited(e, now) >= HOLD_S), default=0)
    return line[:held] + sorted(line[held:], key=lambda e: e not in first)


def will_hold(r, minute):
    """GB a run holds at this minute of its life by its learned curve (a step to each side taken in, no two runs are equally
    fast); its peak all the time while no curve is known."""
    c = r.get("curve")
    if not c:
        return r["gb"]
    at = min(int(minute * 60 / STEP_S), len(c) - 1)
    return max(c[max(0, at - 1):at + 2])


def memory_gap(e, running, now):
    """(GB e needs, GB the running ones will have grown by) at the worst moment of e's life. Peaks that do not come
    together are not added up: what counts is what each holds now and where its curve still goes while e is on."""
    used = [(now - r["started"]) / 60 for r in running]
    steps = range(max(1, min(240, int(e["min"] * 60 / STEP_S) + 1)))
    pairs = ((will_hold(e, t), sum(max(0, will_hold(r, u + t) - r["mem"]) for r, u in zip(running, used))) for t in (i * STEP_S / 60 for i in steps))
    return max(pairs, key=sum)


def lacks(e, running, m, now):
    """Why e cannot start on top of the floor; "" when it can."""
    keep_gb, keep_cores = RESERVE[m["person"]]
    need, growth = memory_gap(e, running, now)
    gb = m["avail"] - keep_gb - growth
    # a run that is quiet for a moment keeps its claim on its usual cores: browser tests go red when they get too few
    cores = m["idle"] - keep_cores - sum(max(0, r["cores"] - r["cpu"]) for r in running)
    if need > gb:
        return f"needs {need:.1f} GB, {max(gb, 0):.1f} free"
    if e["cores"] > cores and e["cls"] != SHORT:
        return f"needs {e['cores']:.1f} cores, {max(cores, 0):.1f} idle"
    return ""


def alone_left(r, now):
    """Seconds for which a run still has the Mac alone; what it had before a stop for memory counts."""
    return ALONE_S - r.get("had", 0) - (now - r["started"]) if r.get("alone") else 0


def share_with_alone(st, now):
    """Keep the line from standing still for runs that want the Mac alone, however many there are: st["open"] is the time until
    which the others go before all of them, st["still"] since when nobody could start for one that waits (not while the person has
    the Mac: that holds everybody and costs nobody a turn)."""
    if any(alone_left(r, now) > 0 for r in running_now(st)):
        st["open"], st["still"] = max(now, st["mine"]) + HOLD_S, 0  # ten minutes from its end on, or from the end of the person's time
    elif st["mine"] > now or now < st["open"] or not any(e.get("alone") and waited(e, now) >= HOLD_S for e in in_line(st, now)):
        st["still"] = 0
    else:
        st["still"] = st["still"] or now
        if now - st["still"] >= ALONE_S:
            st["open"], st["still"] = now + HOLD_S, 0


def keep(st, until, now):
    """The Mac is for the person until then. What is left of the ten minutes of the others (st["open"]) comes after it."""
    left = max(0, st["open"] - max(now, st["mine"]))
    st["mine"] = until
    if left:
        st["open"] = until + left


def next_run(st, m, now):
    """(id of the run that starts now or None, {id: why it waits}). The first in line starts; while it does not fit, others
    that fit may pass it for its first ten minutes. A place of the floor always goes to the first in line. A run that wants the
    Mac alone fits when nothing is on and it is not the turn of the others (share_with_alone); while it has it, nobody fits."""
    line = in_line(st, now)
    if st["mine"] > now:
        return None, {e["id"]: f"the person has the Mac for {math.ceil((st['mine'] - now) / 60)} min more" for e in line}
    running = running_now(st)
    alone = next((r for r in running if alone_left(r, now) > 0), None)
    busy, calm, why = len(running), now - st["tight"] >= CALM_S, {}
    charge = m.get("battery")
    most = next((n for below, n in BATTERY if charge is not None and charge < below), math.inf)
    others_first = now < st["open"] and not all(e.get("alone") for e in line)
    for e in line:
        if alone:
            text = f"{alone['label']} has the Mac alone, for {alone_left(alone, now) / 60:.0f} min more at most"
        elif e.get("alone") and (busy or others_first):
            text = f"wants the Mac alone, still on: {', '.join(r['label'] for r in running)}" if busy else "wants the Mac alone, the others go first now"
        elif busy >= most:
            text = f"on battery, {charge}%: " + ("one heavy run at a time" if most else "nothing heavy starts without a charger")
        elif not busy and m["pressure"] < 4:  # nothing to wait for
            text = ""
        elif m["pressure"] >= 2:
            text = f"memory pressure {m['pressure']}"
        elif st["swapping"]:
            text = "swap grows"
        elif not calm and (e["stops"] or busy >= FLOOR):
            text = "the memory was tight a moment ago"
        elif busy < FLOOR:
            text = ""
        elif busy >= CEILING:
            text = f"{busy} heavy runs, the ceiling is {CEILING}"
        else:
            text = lacks(e, running, m, now)
        why[e["id"]] = text
        if not text:
            return e["id"], why
        if waited(e, now) >= HOLD_S and not (e.get("alone") and others_first):
            behind = f"stands behind {e['label']}, which has waited {waited(e, now) / 60:.0f} min"
            return None, {**{x["id"]: behind for x in line}, **why}
    return None, why


def victim(st, now):
    """The run to stop, only of those that ramqueue.py run started: lowest class, then the one that loses least. Never an unknown command (it may not bear a second
    start), never one that reads from a pipe (the second start would find it empty: xargs then runs nothing and is green), never
    one that was stopped twice, never two at a time."""
    if now - st["stopped"] < STOP_GAP_S:
        return None
    can = [e for e in st["runs"] if e["state"] == "running" and e["kind"] != "other" and not e.get("once") and e["stops"] < MAX_STOPS]
    return max(can, key=lambda e: (e["cls"], e["started"]), default=None)


def tick(st, m, now, alive):
    """The shared part of every look at the queue: forget the dead, notice that it is tight, choose whom to stop."""
    st["runs"] = [e for e in st["runs"] if e["state"] != "granted" or now - e["started"] < GRANT_S]
    for e in [e for e in st["runs"] if e["state"] != "granted" and not alive(e["pid"], e["born"])]:
        leave(st, e, now)
        st["orphans"] += e.get("tree", [])  # what a killed owner left behind; whoever looks next ends it
    given_back = min(st["mine"], now)  # nobody could come back to a place while the person had the Mac
    st["ghosts"] = [g for g in st["ghosts"] if now - max(g["left"], given_back) < GHOST_S]
    st["swap"] = [s for s in st["swap"] if 0 <= now - s[0] <= SWAP_S] + [[now, m["swap"]]]
    st["since"] = (st["since"] or now) if m["pressure"] >= 2 else 0
    swapping = m["swap"] - min(s[1] for s in st["swap"]) >= SWAP_GB
    if m["pressure"] >= 2 or swapping:
        st["tight"] = now
    st["swapping"] = swapping
    share_with_alone(st, now)
    # At pressure 2 the floor's runs go on: a big run can stand there for minutes with no swap. What came in on top of them is
    # stopped; at 4 or with growing swap any run is.
    several = len(running_now(st)) > FLOOR
    if m["pressure"] >= 4 or swapping or several and st["since"] and now - st["since"] >= TIGHT_S:
        e = victim(st, now)
        if e:
            e["state"], st["stopped"] = "stopping", now


def leave(st, e, now):
    """Take a run out of the queue. One that was still waiting may come back to its place."""
    st["runs"] = [r for r in st["runs"] if r["id"] != e["id"]]
    if e["state"] == "waiting":
        st["ghosts"].append({k: e[k] for k in ("cwd", "kind", "asked", "stops")} | {"left": now})


def running_now(st):
    """Who has a place: all but those that wait and those whose owner has seen them hang."""
    return [e for e in st["runs"] if e["state"] != "waiting" and e.get("idle", 0) < HUNG_S]


def take_granted(st, mine):
    """The place the hook has given for a run, taken out of the state. mine(place) says whether it is this one's."""
    place = next((g for g in st["runs"] if g["state"] == "granted" and mine(g)), None)
    st["runs"] = [r for r in st["runs"] if r is not place]
    return place


def enter(st, e, now, run=False):
    """Put a new request into the queue, or back to the place it had. run: ramqueue.py run, whose line the hook may have let
    through just now; it goes on with that place, only of the same folder and the same line."""
    old = run and take_granted(st, lambda g: g["cwd"] == e["cwd"] and e["line"] in g["lines"]) or next((g for g in st["ghosts"] if (g["cwd"], g["kind"]) == (e["cwd"], e["kind"])), None)
    e.update(state="waiting", beat=now, asked=now)
    if old:
        st["ghosts"] = [g for g in st["ghosts"] if g is not old]
        e.update(asked=old["asked"], stops=old["stops"])
    st["runs"].append(e)


def fresh_state():
    return {"runs": [], "ghosts": [], "swap": [], "since": 0, "tight": 0, "stopped": 0, "swapping": False, "open": 0, "still": 0, "orphans": [], "databases": {}, "why": {}, "mine": 0}


# ---------------------------------------------------------------- what a command is and what it will take

# playwright with options only, no file and no -g: the whole browser suite.
WHOLE = re.compile(r"\bplaywright\s+test(?:\s+(?:-c|-j|--(?:config|project|reporter|workers|retries|repeat-each|shard|timeout|output))(?:=|\s+)\S+"
                   r"|\s+-(?!g\b|-grep\b)\S+|\s+\d?>+\s*\S+)*\s*(?:$|[|;&)\n])")


INSTALL = re.compile(r"\b(?:pnpm|npm|yarn)\s+(?:i|ci|install)\b[^;|&\n]*")


def kind_of(cmd):
    rest = INSTALL.sub("", cmd)
    if rest != cmd:  # an install is the small part of a line that also tests, checks types or builds
        kind = kind_of(rest)
        return "install" if kind == "other" else kind
    if re.search(r"\bcheck\.sh\b", cmd):
        return "check"
    if re.search(r"\bplaywright\b.*\btest\b", cmd):
        return "browser-all" if WHOLE.search(cmd) else "browser"
    if re.search(r"\b(?:vitest|jest|node\s+--test|go\s+test)\b|\b(?:pnpm|npm|yarn)\s+(?:(?:run|-\S+(?:\s+[^-\s]\S*)?)\s+)*[\w:-]*test(?![\w:-]*(?:build|compile))", cmd):
        return "int" if re.search(r"--project[= ]int\b|\.int\.|integration", cmd) else "unit"
    if re.search(r"\btsc\b|type-?check", cmd):
        return "typecheck"
    return "build" if re.search(r"\b(?:build|compile)\b", cmd) else "other"


VALUE = r"(?:\\.|'[^']*'|\"(?:\\.|[^\"\\])*\"|[^\s'\"\\])*"  # one shell word


def normal(cmd):
    """The same text for the same command, typed by a session or read from ps. In memory only: it may hold a secret."""
    cmd = re.sub(rf"(?<!\S)[A-Za-z_]\w*={VALUE}", "", cmd)
    words = re.sub(r"[;|&]+", r" \g<0> ", re.sub(r"\s*\d*>>?\s*\S+|\s*<\s*\S+", "", re.sub(r"['\"\\]", "", cmd))).split()
    words = [re.sub(r"^\S*/(?=(?:node|pnpm|npx|npm|tsc|next|cli\.js|[\w-]+\.mjs)$)", "", w) for w in words]
    text = " ".join(words[1:] if words[:1] == ["node"] and len(words) > 1 and words[1] != "--test" else words)
    return re.sub(r"\bnice (?:-n \d+ )?", "", re.sub(r"\bnpm exec (?!--)", "npx ", text))  # what ps shows of npx and nice


# What may be written down: names of tools, their plain options, paths of tests and packages. Everything else is a "…", so
# a secret does not have to be recognized to stay out.
SHOWN = re.compile(r"""(?:pnpm|npm|npx|yarn|node|exec|run|install|ci|test|build|typecheck|vitest|jest|playwright|next|tsc|go|sleep|sh
    |[;|&]{1,2}|--|-[pcgr]|--(?:project|filter|noEmit|config|grep|reporter|test|if-present|frozen-lockfile|maxWorkers|workers|shard|repeat-each)
    |(?:[a-z-]{2,20}/){0,3}tsconfig(?:\.[a-z]{2,12})*\.json
    |(?:[a-z]{2,12}:){0,3}(?:type-?check|test|build|compile|lint)(?::(?:unit|integration|local|fast|build|compile|all)){0,3}
    |unit|int|\d{1,3}|e2e|(?:apps|packages)/[a-z]{2,12}|@[a-z]{2,12}/[a-z]{2,12}
    |(?:[a-z][a-z-]{0,30}/){0,8}[a-z][a-z-]{0,40}(?:\.(?:int|e2e|spec|test))*\.(?:e2e|spec|test|ts|tsx|mjs|js|py))""", re.X)


def shown(text):
    words = [w if SHOWN.fullmatch(w) else "…" for w in text.split()]
    return " ".join(w for n, w in enumerate(words) if w != "…" or words[n - 1:n] != ["…"])[:400]


def shape(runs):
    """How these runs fill their memory over time, as parts of the peak: the highest of them at each step. None for fewer
    than three curves."""
    curves = [[gb / max(r["curve"]) for gb in r["curve"]] for r in runs if max(r.get("curve") or [0]) > 0]
    if len(curves) < 3:
        return None
    return [round(max(c[min(i, len(c) - 1)] for c in curves), 2) for i in range(max(map(len, curves)))]


def of_folder(r, folder):
    """Whether a recorded run was in this folder of its repository; None: the folder is not known."""
    return folder is not None and r.get("folder") == folder


def same_command(parts):
    """Tells whether a recorded run was one of these commands, by its sum."""
    known = {text_sum(p) for p in parts}
    return lambda r: r.get("sum") in known


def estimate(kind, parts, project, records, folder=None):
    """Peak GB, cores and minutes to plan with, and whether it is known to be short. The highest peak of the last runs of
    the same command (one of the parts of the line) in the same folder of the repository, in whatever worktree; else in any
    folder; else of the commands that look the same once masked; else what three of four runs of its kind in the project stay
    under. Until the command has three runs of its own, never less than the first guess."""
    good = [r for r in records if r["kind"] == kind and not r.get("stopped") and not (r.get("exit") and r["min"] < 0.1)]
    here = [r for r in good if r["project"] == project]
    guess = dict(zip(("gb", "cores", "min"), GUESS[kind]))
    is_same, texts = same_command(parts), {shown(p) for p in parts}
    same = [r for r in here if is_same(r)]
    few = lambda rs: len(rs) < 3 and max((r["gb"] for r in rs), default=0) < guess["gb"]  # none, or one or two so small that they may be broken ones
    own = [r for r in same if of_folder(r, folder)][-8:]
    if few(own):
        own = same[-8:]
    known = len(own)
    if few(own):
        own = own + [r for r in here if r["cmd"] in texts and not is_same(r)][-8:]
    pool = own or (here[-8:] if len(here) >= 3 else good[-8:] if len(good) >= 3 else [])
    if not pool:
        return {**guess, "short": False, "known": 0, "curve": None}
    at = lambda k, part: sorted(r[k] for r in pool)[int((len(pool) - 1) * part)]
    est = {"gb": at("gb", 1 if own else 0.75), "cores": at("cores", 0.5), "min": at("min", 0.5)}
    if known < 3:  # one that was broken off early must not make a whole suite look small
        est = {k: max(v, guess[k]) for k, v in est.items()}
    est["short"] = max(r["min"] for r in pool) < SHORT_MIN and (known >= 2 or not known and kind == "typecheck")
    part = shape(pool)
    return {**est, "known": known, "curve": part and [round(p * est["gb"], 1) for p in part]}


def class_of(est, release, repeated):
    if release:
        return RELEASE
    if est["short"]:
        return SHORT
    return LONG if est["min"] >= LONG_MIN or repeated and est["min"] >= SHORT_MIN else NORMAL


# ---------------------------------------------------------------- the machine

class _Usage(ctypes.Structure):  # struct rusage_info_v2, <sys/resource.h>
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [(n, ctypes.c_uint64) for n in (
        "user system pkg_wakeups intr_wakeups pageins wired resident footprint start exit child_user child_system "
        "child_pkg child_intr child_pageins child_elapsed read written").split()]


_libc = ctypes.CDLL(None)
_tb = (ctypes.c_uint32 * 2)()
_libc.mach_timebase_info(_tb)
TICK_S = _tb[0] / _tb[1] / 1e9


def usage(pid):
    """(start mark, memory footprint in GB, CPU seconds with its ended children), None when it is gone. The footprint counts
    compressed memory too: the resident size of a run shrinks just when the machine gets tight."""
    u = _Usage()
    if _libc.proc_pid_rusage(pid, 2, ctypes.byref(u)) or u.exit:  # exit: ended, its parent has not looked yet
        return None
    return u.start, u.footprint / GB, (u.user + u.system + u.child_user + u.child_system) * TICK_S


def alive(pid, born):
    u = usage(pid)
    return bool(u) and u[0] == born


def ask(*args, timeout=20):
    """(exit code, what it printed). Always with a decimal point and with folder names as they are, whatever the language of the
    Mac; a letter that ps cut in the middle is replaced. One that does not answer in time is killed and not waited for:
    stuck in a dead network folder it does not even end then."""
    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace", env={**os.environ, "LC_ALL": "en_US.UTF-8"})
    try:
        text = p.communicate(timeout=timeout)[0]
        return p.returncode, text
    finally:
        if p.returncode is None:
            p.kill()


def out(*args, timeout=20):
    return ask(*args, timeout=timeout)[1]


def cpu_ticks():
    a = (ctypes.c_uint * 4)()  # HOST_CPU_LOAD_INFO: user, system, idle, nice
    if _libc.host_statistics(_libc.mach_host_self(), 3, a, ctypes.byref(ctypes.c_uint(4))):
        raise OSError("host_statistics")
    return list(a)


def processes(timeout=20):
    """{pid: (ppid, etime, %cpu, comm, args)}, the columns that rules.py reads."""
    procs = {}
    for line in out("ps", "-Ao", "pid=,ppid=,etime=,%cpu=,comm=,args=", timeout=timeout).splitlines():
        f = line.split(None, 4)
        if len(f) == 5:
            comm, _, args = f[4].partition(" ")
            if comm == "npm":  # npm and npx write a title over their command line, ps shows it cut and then whole
                args = args[max(0, args.rfind("npm ")):]
            first, _, rest = args.strip().partition(" ")
            if first.endswith("/node"):  # by its full path; ps cuts that to 16 letters in comm. ponytail: not in a folder with a space in its name
                comm, first = "node", "node"
            procs[int(f[0])] = (int(f[1]), f[2], float(f[3].replace(",", ".")), comm, f"{first} {rest}".strip())
    return procs


def children(procs):
    kids = collections.defaultdict(list)
    for pid, p in procs.items():
        kids[p[0]].append(pid)
    return kids


def tree(roots, kids):
    pids, todo = set(), list(roots)
    while todo:
        pid = todo.pop()
        if pid not in pids:
            pids.add(pid)
            todo += kids.get(pid, [])
    return pids


def ancestors(pid, procs):
    seen = []
    while pid in procs and procs[pid][0] not in seen and procs[pid][0] in procs:
        pid = procs[pid][0]
        seen.append(pid)
    return seen


def load_rules():
    """rules.py as a library: which commands and processes are heavy is written there, once."""
    spec = importlib.util.spec_from_file_location("ramqueue_rules", RULES)
    rules = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rules)
    rules.heavy_running = lambda: len(heavy_roots(processes(timeout=None), rules, every=True))  # its count when the queue fails
    return rules


OURS = re.compile(r"\S*python[\d.]*\s+\S*ramqueue\.py run\b", re.I)  # the process itself, not a shell with these words in its line


def heavy_roots(procs, rules, every=False):
    """The heavy runs outside the queue, each once (its outermost process). every: also those of the queue."""
    kids = children(procs)
    found = {pid for pid, (_, etime, _, comm, args) in procs.items()
             if rules.holds_slot(comm, args, rules.age_s(etime), sum(procs[p][2] for p in tree([pid], kids)))}
    up = {pid: ancestors(pid, procs) for pid in found}
    return [p for p in found if not found.intersection(up[p]) and (every or not any(OURS.match(procs[a][4]) for a in up[p]))]


def on_battery(text):
    """The charge in % when the Mac runs on its battery, None at a charger and on a Mac without one."""
    charge = re.search(r"(\d+)%", text)
    return int(charge[1]) if charge and "'Battery Power'" in text else None


class Meter:
    def __init__(self):
        self.ticks, self.rules, self.procs, self.idle_at, self.idle_s, self.battery, self.asked = collections.deque(maxlen=10), None, None, 0, 0, None, {}

    def read(self):
        """What is free now. avail: memory that is free or holds only file caches, and what macOS can still compress of
        the programs nobody uses at the moment (LEVEL_FLOOR). idle: idle cores, the mean of the last looks (up to 20 s)."""
        self.rules = self.rules or load_rules()
        if not self.ticks:
            self.ticks.append(cpu_ticks())
            time.sleep(0.5)
        self.ticks.append(cpu_ticks())
        d = [(b - a) % 2**32 for a, b in zip(self.ticks[0], self.ticks[-1])]
        vm = dict(re.findall(r'^"?([\w -]+)"?:\s+(\d+)', out("vm_stat"), re.M))
        page = os.sysconf("SC_PAGE_SIZE")
        pressure, swap, level, size = out("sysctl", "-n", "kern.memorystatus_vm_pressure_level", "vm.swapusage", "kern.memorystatus_level", "hw.memsize").split("\n")[:4]
        free = sum(int(vm[k]) for k in ("Pages free", "File-backed pages", "Pages purgeable")) * page / GB
        if time.time() - self.idle_at > 20:
            hid = re.search(r'"HIDIdleTime" = (\d+)', out("ioreg", "-c", "IOHIDSystem", "-r", "-d", "1"))
            self.idle_at, self.idle_s = time.time(), int(hid[1]) / 1e9 if hid else 0
            self.battery = on_battery(out("pmset", "-g", "batt"))
        self.procs = processes()
        m = {"avail": free + max(0, int(level) / 100 - LEVEL_FLOOR) * int(size) / GB, "free": free, "level": int(level),
             "idle": os.cpu_count() * d[2] / max(sum(d), 1), "pressure": int(pressure),
             "swap": float(re.search(r"used = ([\d.]+)M", swap)[1]) / 1000, "person": self.idle_s < PERSON_S, "battery": self.battery}
        if os.environ.get("RAMQUEUE_MEASURE"):  # tests and the try-out: a JSON file with values to put in place of the measured
            with contextlib.suppress(FileNotFoundError):
                m.update(json.load(open(os.environ["RAMQUEUE_MEASURE"])))
        return m

    def look(self):
        """(what is free, the runs beside ramqueue.py run). To ask about a new one may take seconds, then the numbers are of
        before: they are read again, and what was answered is kept."""
        while True:
            m, asked = self.read(), len(self.asked)
            others = outsiders(self.procs, self.rules, peek(), self.asked)
            if len(self.asked) == asked:
                return m, others


class Tree:
    """A process tree and what it took. Only processes once seen under the root belong to it, by pid and start mark, so a
    server that detached itself is still ours and a reused pid is not."""

    def __init__(self, pid):
        u = usage(pid)  # the root is known before the first look: ps may hang just then
        self.pid, self.owned, self.t0 = pid, {pid: u[0]} if u else {}, time.time()
        self.peak = self.mem = self.cpu = self.total = 0.0
        self.last, self.curve = (self.t0, 0.0), []
        self.used, self.idle, self.looked = {}, 0.0, self.t0  # processor time of each process; seconds in a row without any

    def look(self, procs):
        for pid in tree([self.pid, *self.living()], children(procs)):
            u = usage(pid)
            if u:
                self.owned[pid] = u[0]
        # the dead go out of the list: it is also what is ended when the owner is killed, however many there were before
        now, seen = time.time(), {p: u for p, born in self.owned.items() if (u := usage(p)) and u[0] == born}
        self.owned, live = {p: u[0] for p, u in seen.items()}, list(seen.values())
        # A new process counts with all it used, and a time without looks (the Mac asleep) with one look at most.
        gap = max(now - self.looked, 0.001)
        busy = sum(max(0.0, u[2] - self.used.get(p, 0.0)) for p, u in seen.items()) / gap >= 0.01
        self.idle = 0.0 if busy else self.idle + min(gap, 5 * POLL_S)
        self.used, self.looked = {p: u[2] for p, u in seen.items()}, now
        self.mem = sum(u[1] for u in live)
        self.peak = max(self.peak, self.mem)
        step = min(int((now - self.t0) / STEP_S), 239)
        self.curve += [round(self.mem, 1)] * (step + 1 - len(self.curve))
        self.curve[step] = max(self.curve[step], round(self.mem, 1))
        self.total = max(self.total, sum(u[2] for u in live))
        if now - self.last[0] >= 1:
            self.cpu = max(0.0, self.total - self.last[1]) / (now - self.last[0])
            self.last = (now, self.total)

    def living(self):
        return [p for p, born in self.owned.items() if alive(p, born)]

    def kill(self, grace):
        """SIGTERM to all of it, SIGKILL to what is left after the grace. What the tree starts meanwhile to clean up after
        itself is not disturbed until then."""
        self.try_look()
        self.signal(signal.SIGTERM)
        end = time.time() + grace
        while time.time() < end and self.living():
            time.sleep(0.3)
            self.try_look()
        self.signal(signal.SIGKILL)

    def try_look(self):
        """ps can hang just when the machine is tight; then what is known already has to do."""
        with contextlib.suppress(Exception):
            self.look(processes(timeout=3))

    def signal(self, sig):
        for pid in self.living():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, sig)


# ---------------------------------------------------------------- the files

def private_dir():
    os.makedirs(DIR, mode=0o700, exist_ok=True)
    if os.stat(DIR).st_mode & 0o077:  # commands of all projects are in here
        os.chmod(DIR, 0o700)


@contextlib.contextmanager
def queue():
    """The state, for one short change by one process at a time."""
    private_dir()
    path = os.path.join(DIR, "state.json")
    with open(os.path.join(DIR, "state.lock"), "a") as lock:
        end = time.time() + 20
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() > end:
                    raise TimeoutError("the queue's lock is held for 20 s")
                time.sleep(0.05)
        try:
            st = {**fresh_state(), **json.load(open(path))}
        except FileNotFoundError:
            st = fresh_state()
        except (ValueError, TypeError):  # broken file: a new one; every live owner puts its run in again at its next look
            os.replace(path, path + ".bad")
            st = fresh_state()
        yield st
        with open(path + ".tmp", "w") as f:
            json.dump(st, f)
        os.replace(path + ".tmp", path)


def peek():
    """The state as it is on the disk, without the lock."""
    try:
        return {**fresh_state(), **json.load(open(os.path.join(DIR, "state.json")))}
    except (OSError, ValueError, TypeError):
        return fresh_state()


def append(name, row):
    path = os.path.join(DIR, name)
    private_dir()
    with contextlib.suppress(FileNotFoundError, BlockingIOError):
        if os.path.getsize(path) > FILE_MAX:
            with open(os.path.join(DIR, "append.lock"), "a") as lock:  # one puts it aside, whoever comes meanwhile just writes
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if os.path.getsize(path) > FILE_MAX:  # still: a second one would put the new file over the old history
                    os.replace(path, path + ".1")
    with open(path, "a") as f:
        f.write(json.dumps({"at": round(time.time()), **row}, ensure_ascii=False) + "\n")


def rows(name, since=0):
    got = []
    for path in (os.path.join(DIR, name + ".1"), os.path.join(DIR, name)):  # .1: what append() put aside
        with contextlib.suppress(FileNotFoundError):
            for line in open(path):
                with contextlib.suppress(ValueError):
                    r = json.loads(line)
                    if r["at"] >= since:
                        got.append(r)
    return got


def record(t, e, code, stopped=False, src="queue"):
    """One line of the recorder. stopped: not the whole run, so nothing is learned from it."""
    took = time.time() - t.t0
    append("runs.jsonl", {"src": src, "kind": e["kind"], "project": e["project"], "cwd": e["cwd"], "cmd": e["cmd"], "sum": e.get("sum"),
                          "folder": e.get("folder"), "gb": round(t.peak, 2), "cores": round(t.total / max(took, 1), 2),
                          "min": round(took / 60, 2), "curve": t.curve, "exit": code, "stopped": stopped or e.get("partial", False)})


def place_of(cwd):
    """(project, folder below the root of its worktree: "" is the root, None when it is not known). Only git touches the folder,
    not we: a network folder that does not answer holds whoever does."""
    try:
        code, text = ask("git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir", "--show-prefix", timeout=ASK_S)
    except subprocess.TimeoutExpired:
        code = 1
    if code:  # also the folder of a worktree that is removed already
        return os.path.basename(cwd), None
    common, prefix = text.split("\n")[:2]
    return os.path.basename(os.path.dirname(common)), prefix.rstrip("/")


def project_of(cwd):
    return place_of(cwd)[0]


def typed_place(cmd, cwd):
    """place_of() the folder a typed line runs in: a `cd` at its start is followed. For the estimate alone."""
    cd = re.match(rf"\s*cd\s+({VALUE})\s*(?:&&|;|\n)", cmd)
    to = os.path.join(cwd, os.path.expanduser(re.sub(r"['\"\\]", "", cd[1]))) if cd else cwd
    place = place_of(to)
    with contextlib.suppress(subprocess.TimeoutExpired):
        if cd and place[1] is None and ask("test", "-d", to, timeout=ASK_S)[0]:  # not there: a variable in it, say
            return project_of(cwd), None
    return place


def learned():
    """The recorded runs, without those that `ramqueue.py forget` has put aside."""
    cut = {(f["kind"], f["project"], f["folder"]): f["at"] for f in rows("forgotten.jsonl")}
    return [r for r in rows("runs.jsonl") if not any((r["kind"], r["project"]) == (k, p) and r["at"] <= at and of_folder(r, folder) for (k, p, folder), at in cut.items())]


def forget(kind, path="."):
    """After a change that makes these runs lighter: the old peaks would count until eight newer runs are there."""
    project, folder = place_of(os.path.abspath(path))
    if kind not in GUESS or folder is None:
        say(f"forget <kind> [folder]: a kind is one of {', '.join(GUESS)}; the folder is one of a git repository")
        return 64
    old = [r["gb"] for r in learned() if (r["kind"], r["project"]) == (kind, project) and of_folder(r, folder)]
    append("forgotten.jsonl", {"kind": kind, "project": project, "folder": folder})
    print(f"forgotten: {len(old)} runs of {kind} in {folder or 'the root'} of {project}, up to {max(old, default=0):.1f} GB")
    return 0


RELEASING = re.compile(r"^\S*(?:python[\d.]*|sh|node) \S*(?:release|deploy|land|merge)[\w-]*\.(?:py|sh|m?js)(?:\s|$)", re.I)  # a script that starts the run


def line_sum(cmd):
    """The same number for the same command, so that it can be known again without being written down."""
    return zlib.crc32(normal(cmd).replace(" --maxWorkers=4", "").encode())  # what rules.py adds: the hook sees the line before it


def text_sum(text):
    """The same number for the same command in every worktree and session, from its normal() text: of a full path only the name
    counts. It stands beside the masked text in the recorder."""
    return zlib.crc32(re.sub(r"(?<![^\s=])/\S*/(?=[^\s/])", "", text).replace(" --maxWorkers=4", "").encode())


def request(cmd, cwd, procs, pid):
    """The queue entry of a command: its kind, class and what it is expected to take. None when its process is gone: it ended
    between ps and now."""
    seen = usage(pid)
    if not seen:
        return None
    kind, text, (project, folder) = kind_of(cmd), normal(cmd), typed_place(cmd, cwd)
    records = learned()
    # the hook sees a whole line, ps only the run in it. For the estimate alone: a wrong cut costs a wrong guess, no more
    parts = re.split(r" (?:[;|&]+) ", text)
    est = estimate(kind, parts, project, records, folder)
    release = any(RELEASING.search(procs[p][4]) for p in ancestors(pid, procs))
    is_same = same_command(parts)
    repeated = any(is_same(r) and r["cwd"] == cwd and time.time() - r["at"] < 3600 and not r.get("stopped") for r in records)
    return {"id": f"{pid}-{time.time():.3f}", "pid": pid, "born": seen[0], "cwd": cwd, "cmd": shown(text), "sum": text_sum(text), "kind": kind,
            "project": project, "folder": folder, "label": f"{kind} of {os.path.basename(cwd)}", "cls": class_of(est, release, repeated),
            "gb": round(est["gb"], 2), "cores": round(est["cores"], 2), "min": round(est["min"], 1), "known": est["known"], "curve": est["curve"],
            "line": line_sum(cmd), "lines": [line_sum(x) for x in re.findall(r"ramqueue\.py run (?:--alone )?-- ([^;|&\n]*?)\s*(?:\d*>+\s*)?(?:[;|&\n]|$)", cmd)],
            "stops": 0, "mem": 0, "cpu": 0, "started": 0}


def outsiders(procs, rules, st, asked):
    """{pid: entry} of the runs that ps shows beside ramqueue.py run: those that rules.py counts at this moment, so one that
    hangs is out as soon as it leaves it out. Before the lock is taken: a new one takes lsof, git and the whole history,
    and its folder may not answer. st: the state as it was a moment ago, for those that are known; asked: {(pid, start mark):
    entry}, what this process has asked already."""
    known, found = {e["pid"]: e for e in st["runs"] if e["state"] == "outside"}, {}
    for pid in {typed(p, procs) for p in heavy_roots(procs, rules)}:
        key = pid, (usage(pid) or [0])[0]
        e = known.get(pid) or asked.get(key)
        if not e:
            e = asked[key] = request(procs[pid][4], cwd_of(pid), procs, pid)  # None, when it has ended meanwhile, took its time too
            if e:
                e.update(state="outside", started=time.time() - rules.age_s(procs[pid][1]))
        if e:
            found[pid] = e
    return found


def see(st, others, procs, now):
    """Bring the runs of outsiders() into the state, with what each holds now."""
    st["runs"] = [e for e in st["runs"] if e["state"] != "outside" or e["pid"] in others]
    for pid in others.keys() - {e["pid"] for e in st["runs"] if e["state"] == "outside"}:
        e = others[pid]
        take_granted(st, lambda g: f"{e['cwd']}/".startswith(f"{g['cwd']}/"))  # its folder, or one below it
        st["runs"].append(e)
    kids = children(procs)
    for e in (e for e in st["runs"] if e["state"] == "outside"):
        used = [u for u in map(usage, tree([e["pid"]], kids)) if u]
        total, last = sum(u[2] for u in used), e.get("last", [now, 0])
        if now - last[0] >= 1:
            e["cpu"] = round(max(0.0, total - last[1]) / (now - last[0]), 2)
        if now - last[0] >= 1 or "last" not in e:
            e["last"] = [now, total]
        e["mem"] = round(sum(u[1] for u in used), 2)


# ---------------------------------------------------------------- who holds memory for nothing: listed, never ended

SERVER = re.compile(r"next-server|next/dist/bin/next (?:dev|start)|\bnext (?:dev|start)\b|nest(?:\.js)? start|dist/(?:src/)?main(?:\.js)?\b|vite(?:\.js)?(?: |$)")
TEST_BROWSER = re.compile(r"chrome-headless-shell|ms-playwright/")
IDLE_DB_S = 30 * 60


def worktree_over(cwd):
    """Why a server in this folder serves nobody: "" when its worktree is still in use. A fresh worktree, whose branch has no
    commit of its own yet, is in use."""
    if not os.path.isdir(cwd):
        return "its folder is gone"
    git = lambda *a: subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True, timeout=10)
    dirs = git("rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir").stdout.split("\n")
    branch = git("symbolic-ref", "--short", "-q", "HEAD").stdout.strip()
    if len(dirs) < 2 or dirs[0] == dirs[1] or not branch:
        return ""  # not a linked worktree on a branch
    log = git("reflog", "show", "--format=%H", branch).stdout.split()
    if not log or git("rev-parse", "HEAD").stdout.strip() == log[-1]:
        return ""
    main = next((b for b in ("origin/main", "main") if git("rev-parse", "-q", "--verify", b).returncode == 0), None)
    return "its branch is merged" if main and git("merge-base", "--is-ancestor", "HEAD", main).returncode == 0 else ""


def worktree_of(cwd):
    """The name of the worktree a folder belongs to, by the usual places of worktrees; "" when it is in none."""
    wt = re.search(r"/(?:workspaces/[^/]+|\.?worktrees)/([^/]+)", cwd)
    return wt[1] if wt else ""


def owner_of(cwd):
    """The worktree a folder belongs to, else the end of its path."""
    return worktree_of(cwd) or "/".join(cwd.split("/")[-3:]) or "?"


def idle_processes(procs, gb, cwd, over, booted):
    """[(what, whose, GB, why)] for servers, test browsers and simulators. gb(pid), cwd(pid), over(folder) and booted
    ({udid: name}) are given, so that the rules can be tried without a machine."""
    kids, found = children(procs), []
    # WebKit's helpers (.xpc) are children of launchd by design: they are left over only when no test WebKit is on
    webkit = any("ms-playwright/webkit" in v[4] and ".xpc/" not in v[4] for v in procs.values())
    weight = lambda pids: sum(gb(p) for p in pids)
    is_top = lambda pid, rule: procs[pid][0] not in procs or not any(rule.search(procs[a][4]) for a in [procs[pid][0]])
    for pid, (ppid, _, _, _, args) in procs.items():
        if TEST_BROWSER.search(args) and ppid <= 1 and not (webkit and ".xpc/" in args):
            found.append(("test browser", owner_of(cwd(pid)), weight(tree([pid], kids)), "its test is gone"))
        elif SERVER.search(args) and is_top(pid, SERVER):
            why = over(cwd(pid))
            if why:
                found.append(("server", owner_of(cwd(pid)), weight(tree([pid], kids)), why))
    for udid, name in booted.items():
        inside = tree([p for p, v in procs.items() if "launchd_sim" in v[4] and udid in v[4]], kids)
        driven = any(p not in inside and re.search(rf"{udid}|xcodebuild|appium|WebDriverAgent", v[4]) for p, v in procs.items())
        if inside and not driven:
            found.append(("simulator", name, weight(inside), "booted, no run uses it"))
    return found


def idle_databases(seen, traffic, now):
    """[(what, whose, GB, why)] for databases without network traffic for 30 minutes. seen is what earlier looks wrote:
    {container: [bytes received, since when]}; it is brought up to date. A few packets of the network itself do not count."""
    found = []
    for name, (got, gb) in traffic.items():
        last = seen.get(name)
        if not last or abs(got - last[0]) > 20_000:
            seen[name] = [got, now]
        elif now - last[1] >= IDLE_DB_S:
            found.append(("database", name, gb, f"nobody asked for {(now - last[1]) / 60:.0f} min (Docker's memory)"))
    for gone in set(seen) - set(traffic):
        del seen[gone]
    return found


def database_traffic():
    """{container: (bytes received so far, GB)} of the running database containers. Reads counters only, asks no database."""
    images = [line.split("\t") for line in out("docker", "ps", "--format", "{{.Names}}\t{{.Image}}").splitlines()]
    names = [n for n, image in images if re.search(r"postgres|postgis|mysql|maria|mongo|redis|valkey|clickhouse", image)]
    sizes = dict(re.findall(r"^(\S+) ([\d.]+[KMG]iB)", out("docker", "stats", "--no-stream", "--format", "{{.Name}} {{.MemUsage}}", *names), re.M)) if names else {}
    unit = {"KiB": 2**10, "MiB": 2**20, "GiB": 2**30}
    got = {}
    for n in names:
        net = out("docker", "exec", n, "cat", "/proc/net/dev")
        size = re.fullmatch(r"([\d.]+)([KMG]iB)", sizes.get(n, "0KiB"))
        got[n] = (sum(int(b) for b in re.findall(r"^\s*eth\d+:\s*(\d+)", net, re.M)), float(size[1]) * unit[size[2]] / GB)
    return got


def idle_holders(procs):
    """Everything above on this machine, biggest first. Each part may fail (no Docker, no Xcode) without the others."""
    found, now = [], time.time()

    def cwd(pid, known={}):
        known[pid] = known.get(pid) or cwd_of(pid)
        return known[pid]
    booted = {}
    with contextlib.suppress(Exception):
        if any("launchd_sim" in p[4] for p in procs.values()):
            devices = json.loads(out("xcrun", "simctl", "list", "devices", "booted", "-j"))["devices"]
            booted = {d["udid"]: d["name"] for ds in devices.values() for d in ds if d.get("state") == "Booted"}
    with contextlib.suppress(Exception):
        found += idle_processes(procs, lambda p: (usage(p) or (0, 0, 0))[1], cwd, worktree_over, booted)
    with contextlib.suppress(Exception):
        traffic = database_traffic()
        with queue() as st:
            found += idle_databases(st["databases"], traffic, now)
    return sorted(found, key=lambda f: -f[2])


# ---------------------------------------------------------------- run

def say(text):
    with contextlib.suppress(OSError):
        print(f"[ramqueue] {text}", file=sys.stderr, flush=True)


def end_left_behind(marks):
    """End the processes of a run whose owner was killed, each only if it is still the same one (pid and start mark)."""
    for sig in (signal.SIGTERM, signal.SIGKILL) if marks else ():
        for pid, born in marks:
            if alive(pid, born):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, sig)
        time.sleep(2 if sig == signal.SIGTERM else 0)


def reads_input():
    """True when stdin is a pipe, a socket or a file: what the first attempt reads is gone for a second one."""
    try:
        kind = os.fstat(0).st_mode
    except OSError:  # closed
        return False
    return stat.S_ISFIFO(kind) or stat.S_ISSOCK(kind) or stat.S_ISREG(kind)


class Place:
    """One request in the line, for the hook and for ramqueue.py run."""

    def __init__(self, cmd, cwd, to, fallback=None, alone=False):
        self.cmd, self.cwd, self.to, self.fallback, self.alone = cmd, cwd, to, fallback, alone  # to: the state a place turns it into
        self.meter, self.e, self.errors = Meter(), None, 0

    def mine(self, st):
        """Our entry in the state; put in again when the state was lost."""
        e = next((r for r in st["runs"] if r["id"] == self.e["id"]), None)
        if e is None:
            e = self.e
            st["runs"].append(e)
        self.e = e
        return e

    def look(self):
        """(True, "") when it is our turn, else (False, why). After three errors in a row rules.py answers, with its
        limit of 2; without that file nobody is held."""
        try:
            new = None if self.e else request(self.cmd, self.cwd, processes(), os.getpid())  # first: its folder may take seconds too
            m, others = self.meter.look()
            if new and self.alone:  # no start in the line: everybody waits for it, however short it is
                new.update(alone=True, cls=max(new["cls"], NORMAL))
            with queue() as st:
                now = time.time()
                see(st, others, self.meter.procs, now)
                tick(st, m, now, alive)
                if new:
                    enter(st, new, now, run=self.to == "running")
                    self.e = new
                e = self.mine(st)
                e["beat"] = now
                left, st["orphans"] = st["orphans"], []
                turn, st["why"] = next_run(st, m, now)
                if turn == e["id"]:
                    e.update(state=self.to, started=now)
                line = [r["id"] for r in in_line(st, now)]
                why = st["why"].get(e["id"]) or "its turn is next"
            end_left_behind(left)
            self.errors = 0
            return (True, "") if turn == e["id"] else (False, f"place {line.index(e['id']) + 1} of {len(line)} ({CLASS[e['cls']]}): {why}")
        except Exception as err:
            self.errors += 1
            if self.errors < 3:
                return False, f"{type(err).__name__}: {err}"
            if self.errors == 3:
                say(f"the queue failed ({type(err).__name__}: {err}); the simple limit of 2 runs holds")
            try:
                return (self.fallback or load_rules().slot_free)()
            except FileNotFoundError:
                return True, ""


class Runner:
    def __init__(self, argv, alone=False):
        self.argv, self.place, self.sig, self.told = argv, Place(shlex.join(argv), os.getcwd(), "running", alone=alone), None, (0, None)
        self.beside = set()  # the heavy runs seen beside one that wants to be alone
        self.meter = self.place.meter
        self.once = reads_input()
        self.tree = None  # the processes of the attempt that is on
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            if signal.getsignal(s) != signal.SIG_IGN:  # nohup, or a job of a script: it stays ignored
                signal.signal(s, lambda n, _: setattr(self, "sig", n))

    def pause(self, done=lambda: False):
        end = time.time() + POLL_S
        while time.time() < end and not self.sig and not done():
            time.sleep(0.1)

    def wait(self):
        while not self.sig:
            ok, why = self.place.look()
            if ok:
                return
            place = why.split(":")[0]
            if self.told[1] != place or time.time() - self.told[0] > 300:
                self.told = (time.time(), place)
                say(f"waits, {why}" + ("; ramqueue.py status shows what holds memory for nothing" if "GB" in why else ""))
            self.pause()

    def attempt(self):
        """Run the command once; its exit code, or None when it was stopped and waits again."""
        before = os.fstat(1)
        # the same process group: whoever kills the caller's group reaches the command too
        try:
            child = subprocess.Popen(self.argv, env={**os.environ, "RAMQUEUE_RUN": "1"})  # a ramqueue.py run inside it does not wait again
        except OSError as err:
            say(f"{self.argv[0]}: {err.strerror}")
            return 127
        t, stop, blind = Tree(child.pid), False, not self.place.e or self.place.errors > 0
        self.tree, self.beside = t, set()
        while child.poll() is None and not self.sig and not stop:
            try:  # nothing in here may end a running test
                before_look = self.meter.procs
                try:
                    m, others = self.meter.look() if self.place.e else (self.meter.read(), {})
                finally:  # also when a question about another run failed; never with an old list: a pid in it may be somebody else's by now
                    if self.meter.procs is not before_look:
                        t.look(self.meter.procs)
                if self.place.e:
                    with queue() as st:
                        now, e = time.time(), self.place.mine(st)
                        if e["state"] == "waiting":  # the simple limit let it in
                            e.update(state="running", started=t.t0)
                        e.update(beat=now, once=self.once, mem=round(t.mem, 2), cpu=round(t.cpu, 2), idle=round(t.idle), tree=[[p, b] for p, b in t.owned.items()])
                        see(st, others, self.meter.procs, now)
                        self.beside |= {r["label"] for r in running_now(st) if r["id"] != e["id"]}
                        tick(st, m, now, alive)
                        stop = e["state"] == "stopping"
                        hard = m["pressure"] >= 4
            except Exception:
                blind = True
            if not stop:
                self.pause(lambda: child.poll() is not None)
        if self.sig:
            t.kill(GRACE_S)
            return 128 + self.sig
        ended = child.poll()
        if stop and ended is None:
            t.kill(5 if hard else GRACE_S)
            child.wait()
            text = (f"stopped for memory after {(time.time() - t.t0) / 60:.1f} min (stop {self.place.e['stops'] + 1} of {MAX_STOPS}), "
                    "starts again by itself: what it printed until here is not a test result")
            # A file is never cut: another command may write to it too. A line there says where the void attempt ends, unless
            # nothing was written yet (a JSON report comes at the very end and stays clean) or stderr goes there anyway.
            after, err = os.fstat(1), os.fstat(2)
            if stat.S_ISREG(after.st_mode) and after.st_size > before.st_size and (after.st_dev, after.st_ino) != (err.st_dev, err.st_ino):
                with contextlib.suppress(OSError):
                    os.write(1, f"[ramqueue] {text}\n".encode())
            say(text)
            self.done(t, None, stopped=True)
            return None
        if self.place.alone:
            say(f"NOT alone, beside it: {', '.join(sorted(self.beside))}" if self.beside else
                "not known whether it was alone: a look at the queue failed" if blind else "no other heavy run was on beside it")
        self.clear_up(t)
        self.done(t, ended)
        return ended if ended >= 0 else 128 - ended

    def clear_up(self, t):
        """A run that is over leaves nothing running: a server or a browser it started and did not end is ended here."""
        with contextlib.suppress(Exception):
            t.look(processes())
            end = time.time() + LEFT_S
            while (left := t.living()) and time.time() < end:
                time.sleep(0.2)
            if left:
                say(f"ends {len(left)} process(es) the command left behind, {t.mem:.1f} GB")
                t.kill(5)

    def done(self, t, code, stopped=False):
        if not self.place.e:
            return
        with contextlib.suppress(Exception):
            record(t, self.place.e, code, stopped)
        with contextlib.suppress(Exception), queue() as st:
            e = self.place.mine(st)
            if stopped:
                e.update(state="waiting", stops=e["stops"] + 1, had=e.get("had", 0) + time.time() - e["started"], mem=0, cpu=0, idle=0, tree=[], beat=time.time())  # its place is kept
            else:
                leave(st, e, time.time())

    def main(self):
        try:
            while True:
                self.wait()
                if self.sig:
                    break
                code = self.attempt()
                if code is not None:
                    return code
            return 128 + self.sig
        finally:
            with contextlib.suppress(Exception):
                if self.place.e:
                    with queue() as st:
                        if any(r["id"] == self.place.e["id"] for r in st["runs"]):
                            leave(st, self.place.mine(st), time.time())
                        if self.tree:  # normally nothing is left; after an error of ours the next one ends it
                            st["orphans"] += [[p, self.tree.owned[p]] for p in self.tree.living()]


def run(argv, alone=False):
    if os.environ.get("RAMQUEUE_RUN"):  # inside a run that has its place already
        if alone:
            say("inside a run that has its place already: --alone changes nothing here")
        os.execvp(argv[0], argv)
    if alone and mode() != "on":
        say("the queue only watches so far: others may start beside this run; the end says whether any did")
    return Runner(argv, alone).main()


# ---------------------------------------------------------------- status, table, watch, hook

def mine(minutes):
    """Nothing heavy starts for so many minutes from now; 0 ends it. Counts from the next look of whoever waits."""
    minutes = float(minutes)
    if not 0 <= minutes <= MINE_MAX:  # also false for nan
        raise ValueError(f"minutes from 0 to {MINE_MAX}")
    with queue() as st:
        now = time.time()
        keep(st, now + minutes * 60, now)  # 0: until now, so kept places count from here (tick)
        return st["mine"]


def status():
    meter = Meter()
    m, others = meter.look()
    now = time.time()
    with queue() as st:
        see(st, others, meter.procs, now)
        tick(st, m, now, alive)
        _, st["why"] = next_run(st, m, now)
        st = json.loads(json.dumps(st))
    gb, cores = RESERVE[m["person"]]
    print(f"free: {m['avail']:.1f} GB, {m['idle']:.1f} of {os.cpu_count()} cores; pressure {m['pressure']}, swap {m['swap']:.1f} GB; "
          f"kept for the person ({'at the Mac' if m['person'] else 'away'}): {gb:.0f} GB, {cores:.0f} cores; mode {mode()}")
    if st["mine"] > now:
        print(f"the person has the Mac for {math.ceil((st['mine'] - now) / 60)} min more, nothing heavy starts (ramqueue.py mine 0 ends it)")
    for e in sorted((e for e in st["runs"] if e["state"] != "waiting"), key=lambda e: e["started"]):
        print(f"{e['state']:8} {CLASS[e['cls']]:7} {(now - e['started']) / 60:5.1f} min  {e['mem']:.1f} of {e['gb']:.1f} GB  "
              f"{e['cpu']:.1f} cores  {e['label']}: {e['cmd'][:80]}")
    for e in in_line(st, now):
        print(f"waiting  {CLASS[e['cls']]:7} {waited(e, now) / 60:5.1f} min  {e['label']}: {st['why'].get(e['id']) or 'next'}")
    found = idle_holders(meter.procs)
    print(f"held for nothing: {sum(f[2] for f in found):.1f} GB (only listed; end it yourself if it is yours)" if found else "held for nothing: nothing found")
    for what, whose, gb, why in found:
        print(f"  {gb:5.1f} GB  {what:12} {whose}: {why}")
    return 0


def table(hours=24.0):
    groups = collections.defaultdict(list)
    for r in rows("runs.jsonl", time.time() - hours * 3600):
        if not r.get("stopped"):
            groups[r["kind"], r["project"]].append(r)
    print("| kind | project | runs | peak GB, middle / highest | cores | minutes, middle / longest |\n|---|---|---|---|---|---|")
    for (kind, project), rs in sorted(groups.items()):
        mid = lambda k: sorted(r[k] for r in rs)[len(rs) // 2]
        top = lambda k: max(r[k] for r in rs)
        print(f"| {kind} | {project} | {len(rs)} | {mid('gb'):.1f} / {top('gb'):.1f} | {mid('cores'):.1f} | {mid('min'):.1f} / {top('min'):.1f} |")
    return 0


def cwd_of(pid):
    with contextlib.suppress(subprocess.TimeoutExpired):
        got = re.search(r"^n(/.*)", out("lsof", "-bwa", "-p", str(pid), "-d", "cwd", "-Fn", timeout=ASK_S), re.M)  # b: touch no folder that may block
        if got:
            return got[1]
    return "/"


def typed(pid, procs):
    """The outermost node process of a run (pnpm, or a script that is given the command behind a "--"): the command as it was typed."""
    for up in ancestors(pid, procs):
        if procs[up][3] != "npm" and not (procs[up][3].endswith("node") and re.search(r"^node \S+\.m?js\b.* -- |/(?:pnpm|npm|npx)\b", procs[up][4])):
            break
        pid = up
    return pid


def recorder_lock():
    """The lock of the one recorder, None while one is on."""
    private_dir()
    lock = open(os.path.join(DIR, "watch.lock"), "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock
    except BlockingIOError:
        lock.close()


def watch(minutes=None):
    """Record the heavy runs that go past the queue, and write what the queue would have said when each one started."""
    lock = recorder_lock()
    if not lock:
        return 0
    meter, seen, busy, asked, end = Meter(), {}, time.time(), 0, time.time() + (minutes or 1e9) * 60
    while time.time() < end and (minutes or time.time() - busy < 600) and os.path.exists(lock.name):
        try:
            m = meter.read()
            procs, now = meter.procs, time.time()
            roots = {typed(p, procs) for p in heavy_roots(procs, meter.rules)}
            for pid in roots - set(seen):
                e = request(procs[pid][4], cwd_of(pid), procs, pid)
                if not e:
                    continue
                others = [{**o, "mem": t.mem, "cpu": t.cpu} for o, t in seen.values()]
                e["started"] = now
                why = lacks(e, others, m, now) if len(others) >= FLOOR else ""
                append("shadow.jsonl", {"what": "started", "label": e["label"], "cls": CLASS[e["cls"]], "cmd": e["cmd"], "beside": len(others),
                                        "would": "wait: " + why if why else "start", "avail": round(m["avail"], 1), "idle": round(m["idle"], 1)})
                t, age = Tree(pid), meter.rules.age_s(procs[pid][1])
                t.t0 = now - age
                e["partial"] = age > 60  # the watcher came late: the peak may be missed
                seen[pid] = (e, t)
            for pid, (e, t) in list(seen.items()):
                if not alive(pid, e["born"]):
                    record(t, e, None, src="watch")
                    del seen[pid]
                    continue
                t.look(procs)
            if seen:
                busy = now
            if now - asked >= 300:  # the idle time of a database is known only from looks before
                asked = now
                with contextlib.suppress(Exception):
                    traffic = database_traffic()
                    with queue() as st:
                        idle_databases(st["databases"], traffic, now)
        except Exception as err:
            append("shadow.jsonl", {"what": "error", "error": repr(err)})
        time.sleep(POLL_S)
    return 0


def mode():
    try:
        return open(os.path.join(DIR, "mode")).read().strip()
    except OSError:
        return "shadow"


def hook(text):
    """rules.py from its first line to its last, with one answer of ours: slot_free(), asked only for what it calls heavy. It asks
    again and again for nine minutes, then refuses; the place in the line is kept for another 15."""
    rules, data = load_rules(), json.loads(text)
    place = Place((data.get("tool_input") or {}).get("command", ""), data.get("cwd") or os.getcwd(), "granted", rules.slot_free)
    on = mode() == "on"

    # one plain command that is ramqueue.py run and nothing else: it stands in the line by itself, without the nine minutes
    plain = re.fullmatch(r"[ \t]*python3?[ \t]+([\w./~-]*ramqueue\.py)[ \t]+run(?:[ \t]+--alone)?[ \t]+--[ \t][\w./:=@%+,~ \t-]+", place.cmd)
    itself = bool(plain) and os.path.realpath(os.path.expanduser(plain[1])) == os.path.realpath(__file__)

    def slot_free():
        with contextlib.suppress(OSError):  # without a recorder nothing is learned, but the run is held all the same
            lock = None if place.e else recorder_lock()
            if lock:  # no recorder is on: start one, it ends by itself
                lock.close()
                subprocess.Popen([sys.executable, os.path.abspath(__file__), "watch"], start_new_session=True, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return place.look() if on else (True, "")
    rules.slot_free = (lambda: (True, "")) if itself else slot_free
    rules.POLL_S, sys.stdin = POLL_S, io.StringIO(text)
    with contextlib.nullcontext() if on else contextlib.redirect_stdout(io.StringIO()):
        rules.main()
    return 0


def main(a):
    if a[:2] == ["run", "--"] and len(a) > 2:
        return run(a[2:])
    if a[:3] == ["run", "--alone", "--"] and len(a) > 3:
        return run(a[3:], alone=True)
    if a[:1] == ["forget"] and len(a) in (2, 3):
        return forget(*a[1:])
    if a[:1] == ["mine"] and len(a) == 2:
        try:
            until = mine(a[1])
        except ValueError as err:
            print(err, file=sys.stderr)
            return 64
        print(f"nothing heavy starts until {time.strftime('%H:%M', time.localtime(until))}" if float(a[1]) else "heavy runs start again")
        if mode() != "on":
            print("the queue only watches so far: this holds back ramqueue.py run alone")
        return 0
    if a == ["status"]:
        return status()
    if a[:1] == ["table"] and len(a) <= 2:
        return table(*map(float, a[1:]))
    if a[:1] == ["watch"] and len(a) <= 2:
        return watch(*map(float, a[1:]))
    if a == ["hook"]:
        return hook(sys.stdin.read())
    print(__doc__, file=sys.stderr)
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
