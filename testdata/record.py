#!/usr/bin/env python3
"""Writes testdata/decisions.json.gz: what ramqueue.py decides, for the Go version to decide the same.
The questions are those of its own tests (Decisions, Learning), at every change of an answer, and made-up states.
Run: python3 testdata/record.py"""
import copy, gzip, json, os, random, re, sys, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import ramqueue as h
import test_ramqueue as t

cases, last = [], {}
real = {n: getattr(h, n) for n in ("tick", "next_run", "enter", "estimate", "keep")}


def clean(x):
    """The state as the program itself writes it: the tests use words for some process numbers and leave fields out."""
    x = copy.deepcopy(x)
    for r in x.get("runs", []):
        r.pop("real", None), r.pop("last", None)
        if isinstance(r.get("pid"), str):
            r["pid"] = 10_000 + int(r["pid"][1:])
    return {k: v for k, v in x.items() if k not in ("why", "databases")}


def note(what, case, answer):
    key = what, re.sub(r"[\d.]+", "", json.dumps(answer, sort_keys=True))
    if last.get(what) != key or what == "estimate":  # an answer like the one before teaches nothing
        last[what] = key
        cases.append({"what": what, **case})


def tick(st, m, now, alive):
    before, dead = clean(st), []

    def asked(pid, born):
        ok = alive(pid, born)
        if not ok:
            dead.append(pid)
        return ok
    real["tick"](st, m, now, asked)
    after = clean(st)
    note("tick", {"st": before, "m": m, "now": now, "dead": dead, "after": after}, [[r["id"], r["state"]] for r in after["runs"]] + [bool(after[k]) for k in ("since", "swapping", "open", "still", "ghosts")])


def next_run(st, m, now):
    turn, why = real["next_run"](st, m, now)
    note("next", {"st": clean(st), "m": m, "now": now, "turn": turn or "", "why": why}, [turn, why])
    return turn, why


def enter(st, e, now, run=False):
    before, new = clean(st), clean({"runs": [e]})["runs"][0]
    real["enter"](st, e, now, run)
    note("enter", {"st": before, "e": new, "now": now, "run": run, "after": clean(st)}, [e["asked"] == now, e["stops"], random.random()])


def keep(st, until, now):
    before = clean(st)
    real["keep"](st, until, now)
    note("keep", {"st": before, "until": until, "now": now, "after": clean(st)}, random.random())


def estimate(kind, parts, project, records, folder=None):
    got = real["estimate"](kind, parts, project, records, folder)
    note("estimate", {"kind": kind, "sums": [h.text_sum(p) for p in parts], "texts": [h.shown(p) for p in parts], "project": project, "records": copy.deepcopy(records), "folder": folder,
                      "plan": {k: got[k] for k in ("gb", "cores", "min", "short", "known", "curve")}}, None)
    return got


def made_up(r):
    now, st = 100_000.0, h.fresh_state()
    curve = lambda: r.choice([None, None, [round(r.uniform(0, 9), 1) for _ in range(r.randint(1, 40))]])
    for n in range(r.randint(0, 9)):
        state = r.choice(["waiting"] * 4 + ["running"] * 2 + ["granted", "stopping", "outside"])
        st["runs"].append({"id": str(n), "state": state, "pid": n + 1, "born": 1, "cwd": f"/{r.randint(1, 3)}", "cmd": "", "kind": r.choice(["unit", "int", "other"]), "project": r.choice("pqr"),
                           "label": f"run {n}", "cls": r.randrange(4), "gb": round(r.uniform(.1, 9), 2), "cores": round(r.uniform(.1, 5), 2), "min": round(r.uniform(.1, 60), 1), "known": 0, "curve": curve(),
                           "stops": r.choice([0, 0, 0, 1, 2]), "mem": round(r.uniform(0, 6), 2), "cpu": round(r.uniform(0, 5), 2), "started": now - r.choice([5, 29, 31, 700, 1300]), "asked": now - r.uniform(0, 2400),
                           "beat": now - r.choice([1, 1, 1, 1, 61]), "alone": r.random() < .15, "had": r.choice([0, 0, 900]), "idle": r.choice([0, 0, 0, 0, 1300]), "once": r.random() < .1, "tree": [[n + 50, 1]]})
    near = lambda: r.choice([0, 0, now - r.uniform(0, 1500), now + r.uniform(0, 900)])
    past = lambda: r.choice([0, now - r.uniform(0, 60)])
    st.update(tight=past(), stopped=past(), since=past(), open=near(), still=r.choice([0, now - r.uniform(0, 1500)]), mine=r.choice([0, 0, 0, 0, near()]), swapping=r.random() < .1,
              swap=[[now - s, round(r.uniform(0, 2), 2)] for s in (40, 20, 5)][:r.randint(0, 3)],
              ghosts=[{"cwd": f"/{r.randint(1, 3)}", "kind": "unit", "asked": now - 900, "stops": 1, "left": now - r.uniform(0, 1800)} for _ in range(r.randint(0, 2))])
    m = {"avail": round(r.uniform(0, 30), 2), "idle": round(r.uniform(0, 12), 2), "swap": round(r.uniform(0, 3), 2), "pressure": r.choice([1, 1, 1, 1, 2, 4]), "person": r.random() < .5,
         "battery": r.choice([None, None, None, 5, 20, 80])}
    return st, m, now


random.seed(7)
h.tick, h.next_run, h.enter, h.estimate, h.keep = tick, next_run, enter, estimate, keep
suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(c) for c in (t.Decisions, t.Learning))
if not unittest.TextTestRunner(verbosity=0).run(suite).wasSuccessful():
    sys.exit("its own tests are red: nothing written")
r = random.Random(7)
for n in range(1500):
    st, m, now = made_up(r)
    last.clear()
    next_run(st, m, now)
    last.clear()
    tick(st, m, now, lambda pid, born: pid % 7 != 3)
    if n % 5:
        continue
    e = {**(st["runs"] or [{"id": "x", "pid": 1, "born": 1, "kind": "unit", "stops": 0}])[0], "id": "new", "cwd": f"/{r.randint(1, 3)}", "line": 1}
    for g in st["runs"]:
        g["lines"] = r.choice([[], [1], [2]])
    enter(st, e, now, r.random() < .5)
    keep(st, now + r.choice([0, 600]), now)
for _ in range(300):
    cmds = ["vitest run", "npm run test:one", "npm run test:two", "npx jest"]
    records = [{"at": 1, "kind": r.choice(["unit", "unit", "typecheck"]), "project": r.choice("ppq"), "folder": r.choice([None, "", "a", "b"]), "cwd": "/w", "cmd": h.shown(c), "sum": h.text_sum(c),
                "gb": round(r.uniform(.1, 9), 2), "cores": round(r.uniform(.1, 5), 2), "min": round(r.uniform(.01, 4), 2), "curve": [round(r.uniform(0, 9), 1) for _ in range(r.randint(0, 9))],
                "exit": r.choice([0, 0, 1, None]), "stopped": r.random() < .1} for c in r.choices(cmds, k=r.randint(0, 25))]
    estimate(r.choice(["unit", "typecheck"]), r.sample(cmds, r.randint(1, 2)), "p", records, r.choice([None, "", "a"]))
with open(os.path.join(HERE, "decisions.json.gz"), "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as f:
    f.write("\n".join(json.dumps(c) for c in cases).encode())
print({w: sum(c["what"] == w for c in cases) for w in ("tick", "next", "enter", "keep", "estimate")})
