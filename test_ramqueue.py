#!/usr/bin/env python3
"""Tests of ramqueue: the decisions with a fake clock and fake measurements, then real processes in a throwaway RAMQUEUE_DIR
with a measurement file in place of the machine. About four minutes; one copy at a time. Run: python3 test_ramqueue.py"""
import json, os, shutil, signal, subprocess, sys, tempfile, time, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ramqueue as h

TOOL = os.path.join(HERE, "ramqueue.py")


def machine(**kw):
    return {"avail": 20.0, "idle": 10.0, "pressure": 1, "swap": 0.0, "person": False, **kw}


def see(st, procs, rules, now):
    h.see(st, h.outsiders(procs, rules, st, {}), procs, now)


class Sim:
    """The Mac with a clock of its own: requests come in, take memory and cores while they run, end after their minutes."""

    def __init__(self, avail=20.0, cores=12.0, person=False, foreign=0):
        self.st, self.now, self.avail, self.cores, self.person = h.fresh_state(), 100_000.0, avail, cores, person
        self.outside = [{"id": f"o{n}", "state": "outside", "pid": f"o{n}", "born": 1, "cls": h.NORMAL, "kind": "unit", "gb": 0, "mem": 0, "cores": 0, "cpu": 0, "min": 0,
                         "started": self.now, "cwd": "/o", "project": "p", "label": "outside", "stops": 0, "asked": self.now} for n in range(foreign)]
        self.st["runs"] += self.outside  # 1: with one run of our own the floor of two is full, so memory decides about the next
        self.away = lambda e: False
        self.pressure, self.dead, self.left, self.started, self.ended, self.n = 1, set(), {}, {}, {}, 0

    def ask(self, name, cls=h.NORMAL, gb=2.0, cores=1.0, minutes=5.0, kind="unit", curve=None, cwd="/w", project="p", run=False):
        self.n += 1
        e = {"id": name, "pid": self.n, "born": 1, "cwd": cwd, "cmd": name, "kind": kind, "project": project, "label": name, "cls": cls,
             "gb": gb, "cores": cores, "min": minutes, "curve": curve, "stops": 0, "mem": 0, "cpu": 0, "started": 0}
        h.enter(self.st, e, self.now, run)
        self.left[name] = minutes * 60
        return e

    def get(self, name):
        return next((e for e in self.st["runs"] if e["id"] == name), None)

    def names(self, state="running"):
        return [e["id"] for e in self.st["runs"] if e["state"] == state]

    def measure(self):
        on = [e for e in self.st["runs"] if e["state"] != "waiting"]
        return machine(avail=self.avail - sum(e["mem"] for e in on), idle=max(0, self.cores - sum(e["cpu"] for e in on)),
                       pressure=self.pressure, person=self.person)

    def step(self, seconds=2):
        self.now += seconds
        for e in list(self.st["runs"]):
            if e["pid"] in self.dead or e["state"] == "outside":
                continue
            e["beat"] = 0 if self.away(e) else self.now
            if e["state"] == "stopping":
                e.update(state="waiting", stops=e["stops"] + 1, mem=0, cpu=0)
                self.left[e["id"]] = e["min"] * 60
            elif e["state"] == "running":
                real = e.get("real", e)  # what a run takes may differ from what it was planned with
                e["mem"], e["cpu"] = h.will_hold(real, (self.now - e["started"]) / 60), real["cores"]
                self.left[e["id"]] -= seconds
                if self.left[e["id"]] <= 0:
                    self.ended[e["id"]] = self.now
                    h.leave(self.st, e, self.now)
        # each owner looks at the queue by itself, one after the other under the lock
        for _ in range(len(self.st["runs"]) + 1):
            m = self.measure()
            h.tick(self.st, m, self.now, lambda pid, born: pid not in self.dead)
            turn, self.why = h.next_run(self.st, m, self.now)
            if turn:
                self.get(turn).update(state="running", started=self.now)
                self.started.setdefault(turn, self.now)

    def run(self, minutes, each=lambda: None):
        for _ in range(int(minutes * 30)):
            each()
            self.step()


class Decisions(unittest.TestCase):
    """The floor of two is full with one run of ours and foreign=1; the measurements decide about the next."""

    def test_runs_start_together_while_memory_and_cores_last(self):
        s = Sim(avail=13, cores=12)
        for n in "abcd":
            s.ask(n, gb=4, cores=2)
        s.step()
        self.assertEqual(s.names(), ["a", "b", "c"])  # 13 - 1 for the person: three of 4 GB
        self.assertIn("needs 4.0 GB, 0.0 free", s.why["d"])
        s = Sim(avail=40, cores=7)
        for n in "abc":
            s.ask(n, cores=3)
        s.ask("types", h.SHORT, cores=3)
        s.step()
        self.assertCountEqual(s.names(), ["types", "a"])  # the short one is first in line
        self.assertIn("cores", s.why["b"])
        s.ask("more", h.SHORT, cores=3)
        s.step()
        self.assertIn("more", s.names())  # and does not wait for cores

    def test_the_floor_two_runs_always_go(self):
        s = Sim(avail=3, cores=1, person=True)
        s.ask("a", gb=10, cores=6, minutes=47), s.ask("b", gb=10, cores=6), s.ask("c", gb=2)
        s.step()
        self.assertEqual(s.names(), ["a", "b"])  # whatever the estimates say
        self.assertIn("needs", s.why["c"])
        s = Sim(avail=3)
        s.pressure = 2
        s.ask("a"), s.ask("b")
        s.step()
        self.assertEqual((s.names(), s.why["b"]), (["a"], "memory pressure 2"))  # one goes when nothing is on, also as before
        s = Sim()
        s.ask("a"), s.step(), s.ask("b")
        s.st["swap"] = [[s.now, -5.0]]  # 5 GB more swap since the last look
        h.tick(s.st, machine(), s.now, lambda *_: True)
        self.assertEqual(h.next_run(s.st, machine(), s.now), (None, {"b": "swap grows"}))

    def test_a_stopped_run_starts_again_when_nothing_else_is_on_also_at_pressure_2(self):
        s = Sim()
        s.ask("A", kind="browser-all")
        s.step()
        s.pressure = 4
        s.step(), s.step()
        self.assertEqual((s.names("waiting"), s.get("A")["stops"]), (["A"], 1))
        s.ask("B")
        s.pressure = 2  # the person's own programs hold the memory, for hours
        s.step()
        self.assertEqual(s.names(), ["A"])

    def test_a_place_given_by_the_hook_counts_until_its_run_is_seen(self):
        s = Sim(avail=5)
        s.ask("a", gb=4), s.ask("b", gb=4), s.step()
        for e in s.st["runs"]:
            e.update(state="granted", mem=0)  # their hooks are gone, ps shows nothing yet
            s.dead.add(e["pid"])
        s.ask("c", gb=4)
        s.step()
        self.assertIn("needs 4.0 GB, 0.0 free", s.why["c"])
        s.run((h.GRANT_S + 4) / 60)
        self.assertEqual(s.names(), ["c"])  # they never came: a short one that is over, or no run at all

    def test_a_run_that_comes_up_takes_the_place_given_for_it(self):
        me = os.getpid()
        granted = lambda i, cwd, kind: {"id": i, "state": "granted", "project": "p", "cwd": cwd, "kind": kind, "pid": 1, "started": 90}
        st = {**h.fresh_state(), "runs": [granted("x", "/w/1", "int"), granted("y", "/w/2", "unit"), granted("z", "/w/3", "int")]}
        new = lambda *a: {"id": "new", "pid": me, "born": h.usage(me)[0], "cwd": "/w/2", "project": "p", "kind": "int", "mem": 0, "cpu": 0}
        rules = mock.Mock(age_s=lambda t: 5)
        with mock.patch.object(h, "heavy_roots", lambda *a: [me]), mock.patch.object(h, "typed", lambda pid, procs: pid), mock.patch.object(h, "request", new), mock.patch.object(h, "cwd_of", lambda pid: "/w/2"):
            for now in (100, 102):
                see(st, h.processes(), rules, now)
        self.assertEqual([e["id"] for e in st["runs"]], ["x", "z", "new"])  # the folder says more than the kind
        self.assertEqual(st["runs"][-1]["state"], "outside")
        self.assertGreater(st["runs"][-1]["mem"], 0)

    def test_peaks_that_do_not_come_together_are_not_added_up(self):
        curve = [1.0] * 10 + [9.0] * 4 + [2.0] * 80  # nine GB in the minutes 5 to 7, two after them
        big = {"id": "a", "cls": h.LONG, "gb": 9, "mem": 1, "cores": 1, "cpu": 1, "started": 0, "min": 47, "curve": curve}
        quick = {"id": "b", "cls": h.NORMAL, "gb": 4, "cores": 1, "min": 2}
        free = machine(avail=7)
        self.assertEqual(h.lacks(quick, [big], free, 60), "")  # through before the peak comes
        self.assertIn("needs 4.0 GB, 0.0 free", h.lacks(quick, [big], free, 4 * 60))  # it would meet the peak
        self.assertEqual(h.lacks(quick, [{**big, "mem": 2}], free, 10 * 60), "")  # the peak is over
        flat = {**big, "curve": None}
        self.assertNotEqual(h.lacks(quick, [flat], free, 60), "")  # no curve known: the peak counts all the time
        self.assertEqual(h.lacks(quick, [{**flat, "mem": 9}], free, 60), "")  # what it holds already is not counted twice

    def test_a_quiet_moment_of_a_run_does_not_give_its_cores_away(self):
        on = [{"id": n, "cls": h.NORMAL, "gb": 1, "mem": 1, "cores": 4, "cpu": 4, "started": 0, "min": 30} for n in "ab"]
        third = {"id": "c", "cls": h.NORMAL, "gb": 1, "cores": 2, "min": 5}
        self.assertEqual(h.lacks(third, on, machine(idle=4), 1000), "")
        on[0]["cpu"] = 1  # waits for a page just now: 3 cores more are idle, but not free
        self.assertIn("needs 2.0 cores, 1.0 idle", h.lacks(third, on, machine(idle=4), 1000))

    def test_one_line_by_time_with_a_start_for_each_class(self):
        s = Sim(avail=5, foreign=1)
        s.ask("running", gb=4)
        s.step()
        s.ask("long", h.LONG, gb=4), s.ask("n1", gb=4), s.ask("n2", gb=4), s.ask("short", h.SHORT, gb=4, minutes=1), s.ask("release", h.RELEASE, gb=4)
        s.run(40)
        self.assertEqual(sorted(s.started, key=s.started.get), ["running", "short", "release", "long", "n1", "n2"])

    def test_who_fits_passes_who_does_not_for_ten_minutes(self):
        s = Sim(avail=12, foreign=1)
        s.ask("browser", h.LONG, gb=9, minutes=47)
        s.step()
        s.ask("browser2", h.LONG, gb=9, minutes=47), s.ask("quick", gb=2, minutes=1)
        s.step()
        self.assertEqual(s.names(), ["browser", "quick"])
        s.run(21)
        s.ask("later", gb=2)
        s.step()
        self.assertIn("stands behind browser2", s.why["later"])
        s.ask("types", h.SHORT, gb=2, minutes=1)
        s.step()
        self.assertEqual(s.names(), ["browser", "types"])  # a short one is before it in the line
        s.run(27)
        self.assertIn("browser2", s.names())

    def test_a_short_run_that_does_not_fit_does_not_keep_a_normal_one_out(self):
        s = Sim(avail=3.6, foreign=1)
        s.ask("browser", h.LONG, gb=1, minutes=47)
        s.step()
        s.ask("types", h.SHORT, gb=2.0, minutes=0.3), s.ask("unit", gb=0.4)
        s.step()
        self.assertEqual(s.names(), ["browser", "unit"])

    def test_runs_outside_the_queue_that_fill_the_floor_hold_no_short_one_up(self):
        s = Sim(avail=9, foreign=2)
        s.ask("suite", h.LONG, gb=10, minutes=45)
        s.run(11)
        s.ask("types", h.SHORT, gb=2, minutes=0.3)
        s.step()
        self.assertEqual(s.names(), ["types"])

    def test_a_project_with_nothing_on_goes_before_one_that_has_a_run_on(self):
        s = Sim(avail=5, foreign=1)  # the one outside is of "p" too
        s.ask("p1", gb=4, minutes=5)
        s.step()
        s.ask("p2", gb=4, minutes=5), s.ask("p short", h.SHORT, gb=4, minutes=1), s.ask("p release", h.RELEASE, gb=4, minutes=5)
        s.run(2)
        s.ask("q1", gb=4, minutes=5, project="q"), s.ask("q2", gb=4, minutes=5, project="q")
        s.run(40)
        self.assertEqual(sorted(s.started, key=s.started.get), ["p1", "q1", "p short", "p release", "p2", "q2"])  # only the first of q, only while it has none on

    def test_whoever_waited_ten_minutes_is_not_passed_for_that(self):
        s = Sim(avail=5, foreign=1)
        s.ask("p1", gb=4, minutes=11)
        s.step()
        s.ask("p2", gb=4, minutes=5)
        s.run(10.5)
        s.ask("q1", gb=4, minutes=5, project="q")
        s.run(20)
        self.assertEqual(sorted(s.started, key=s.started.get), ["p1", "p2", "q1"])

    def test_a_release_passes_a_waiting_run_for_its_first_ten_minutes_only(self):
        for waits, want in ((8, ["release", "other"]), (11, ["other", "release"])):
            for cls in (h.NORMAL, h.LONG):
                s = Sim(avail=5, foreign=1)
                s.ask("on", gb=4, minutes=waits + 1), s.ask("on too", gb=4, minutes=30, project="q")
                s.step()
                s.ask("other", cls, gb=4, project="q")  # both projects have one on
                s.run(waits)
                s.ask("release", h.RELEASE, gb=4)
                s.run(60)
                self.assertEqual([n for n in sorted(s.started, key=s.started.get) if not n.startswith("on")], want, (waits, cls))

    def starve(self, victim, stream, limit):
        """A stream of others that keeps the machine full; the one in question starts all the same."""
        s, k = Sim(avail=5, foreign=1), [0]
        s.ask("first", gb=4, minutes=3)
        s.step()
        s.ask("poor", **victim)

        def more():
            k[0] += 1
            if k[0] % 30 == 0:  # one a minute, each takes more than that
                s.ask(f"x{k[0]}", **stream)
        t = s.now
        s.run(limit, more)
        self.assertLess(s.started.get("poor", 9e9) - t, limit * 60)

    def test_nobody_starves(self):
        # one place for five times too much work: only those who asked in its first ten minutes go before the long one
        self.starve({"cls": h.LONG, "gb": 9.5, "minutes": 40}, {"cls": h.NORMAL, "gb": 4, "minutes": 5}, 60)
        self.starve({"cls": h.NORMAL, "gb": 4}, {"cls": h.SHORT, "gb": 4, "minutes": 1.5}, 65)
        self.starve({"cls": h.SHORT, "gb": 4, "minutes": 0.3}, {"cls": h.NORMAL, "gb": 4, "minutes": 5}, 6)

    def test_alone_waits_for_all_and_nobody_starts_beside_it(self):
        s = Sim(avail=30)
        s.ask("suite", gb=6.3, minutes=7.2, project="q"), s.ask("types", h.SHORT, gb=0.9, minutes=0.3)
        s.step()
        s.ask("measure", gb=16.9, minutes=6.4)["alone"] = True
        s.ask("quick", gb=0.3, minutes=1)
        s.step()
        self.assertEqual(s.names(), ["suite", "types", "quick"])  # passed like anybody who does not fit
        self.assertIn("wants the Mac alone, still on: suite", s.why["measure"])
        s.run(7.3)
        self.assertEqual(s.names(), ["measure"])  # 30 GB are free, still nobody comes in
        s.ask("types2", h.SHORT, gb=0.9, minutes=0.3), s.ask("release", h.RELEASE, gb=6), s.ask("other", gb=1, project="q")
        s.run(5)
        self.assertEqual(s.names(), ["measure"])
        self.assertIn("measure has the Mac alone, for", s.why["release"])
        s.run(2)
        self.assertEqual((s.names("waiting"), "measure" in s.ended), ([], True))

    def test_alone_has_a_limit_and_starves_nobody(self):
        s = Sim(avail=30)
        s.ask("measure", minutes=45)["alone"] = True
        s.step()
        t = s.now
        s.ask("unit", minutes=2)
        s.ask("second", minutes=2)["alone"] = True
        s.run(h.ALONE_S / 60 + 1)
        self.assertEqual((s.names(), s.started["unit"] - t), (["measure", "unit"], h.ALONE_S))
        s.run(30)
        self.assertIn("second", s.ended)  # after both
        s.ask("stopped", minutes=45)["alone"] = True
        s.step()
        s.get("stopped")["had"] = 19 * 60  # before a stop for memory
        s.ask("after")
        s.run(1.1)
        self.assertIn("after", s.names())
        # and is not starved: a stream that keeps the machine full, of normal runs and of short ones that stand before it
        for cls, minutes, limit in ((h.NORMAL, 5, 16), (h.SHORT, 1.5, 45)):
            s, k = Sim(avail=30), [0]
            s.ask("first", minutes=3), s.step()
            s.ask("measure", minutes=6)["alone"] = True

            def more():
                k[0] += 1
                if k[0] % 30 == 0:
                    s.ask(f"x{k[0]}", cls, minutes=minutes)
            t = s.now
            s.run(limit, more)
            self.assertLess(s.started.get("measure", 9e9) - t, limit * 60)

    def test_who_waits_for_the_mac_alone_holds_the_line_for_twenty_minutes_at_most(self):
        s = Sim(avail=30)
        s.ask("browser", h.LONG, gb=7, minutes=45, kind="browser-all")
        s.step()
        s.ask("measure", minutes=5)["alone"] = True
        t = s.now
        s.run(11)
        s.ask("unit", minutes=3, project="q")
        s.step()
        self.assertIn("stands behind measure", s.why["unit"])
        s.run(55)
        self.assertAlmostEqual((s.started["unit"] - t) / 60, 30, delta=0.2)  # not after the 45 of the browser run
        self.assertAlmostEqual((s.started["measure"] - t) / 60, 45, delta=0.2)
        s = Sim(avail=30)  # a second one waits behind the first
        s.ask("one", minutes=90)["alone"] = True
        s.step()
        s.ask("two", minutes=5)["alone"] = True
        s.ask("unit", minutes=3)
        t = s.now
        s.run(40)
        self.assertAlmostEqual((s.started["unit"] - t) / 60, 20, delta=0.2)

    def test_many_who_want_the_mac_alone_do_not_add_up(self):
        s = Sim(avail=30)
        s.ask("long", h.LONG, gb=7, minutes=90)
        s.step()
        t = s.now
        s.ask("A", minutes=5)["alone"] = True
        s.run(20)
        s.ask("B", minutes=5)["alone"] = True
        s.run(1)
        s.ask("unit", minutes=3, project="q")
        s.run(20)
        self.assertAlmostEqual((s.started["unit"] - t) / 60, 30, delta=0.2)
        # one alone run after the other: whoever is not one of them gets in between, at most forty minutes after it asked
        s, asked = Sim(avail=30), {}
        for n in range(8):
            s.ask(f"alone{n}", minutes=15)["alone"] = True
        for n in range(20):
            s.run(9)
            asked[f"unit{n}"] = s.now
            s.ask(f"unit{n}", minutes=2, project="q")
        s.run(120)
        self.assertLessEqual(max(s.started[u] - at for u, at in asked.items()), 2 * h.ALONE_S)
        self.assertEqual(sum(n.startswith("alone") for n in s.ended), 8)

    def test_on_battery_fewer_runs_start(self):
        for charge, on in ((None, 3), (30, 3), (29, 1), (10, 1), (9, 0)):
            s = Sim(avail=40)
            measure = s.measure
            s.measure = lambda: {**measure(), "battery": charge}
            for n in "abc":
                s.ask(n)
            s.step()
            self.assertEqual(len(s.names()), on, charge)
        self.assertEqual(s.why["a"], "on battery, 9%: nothing heavy starts without a charger")
        charge = None  # the charger is in
        s.step()
        self.assertEqual(len(s.names()), 3)

    def test_the_charge_is_read_only_without_a_charger(self):
        line = " -InternalBattery-0 (id=1)\t8%; {}; 1:55 remaining present: true\n"
        self.assertEqual(h.on_battery("Now drawing from 'Battery Power'\n" + line.format("discharging")), 8)
        self.assertIsNone(h.on_battery("Now drawing from 'AC Power'\n" + line.format("charging")))
        self.assertIsNone(h.on_battery("Now drawing from 'AC Power'\n"))  # a Mac without a battery
        self.assertIsNone(h.on_battery(""))

    def test_the_person_comes_back(self):
        s = Sim(avail=14, person=False)
        s.ask("a", gb=4), s.ask("a2", gb=4)  # two go with nothing kept back
        s.step()
        s.person = True
        s.ask("b", gb=4.5)
        s.step()
        self.assertEqual(s.names(), ["a", "a2"])  # 14 - 8 - 2 = 4 GB; what runs goes on
        s.person = False
        s.step()
        self.assertEqual(s.names(), ["a", "a2", "b"])

    def test_the_person_keeps_the_mac(self):
        s = Sim(avail=40)
        s.ask("on", minutes=30)
        s.step()
        s.st["mine"] = s.now + 20 * 60
        s.ask("release", h.RELEASE), s.ask("short", h.SHORT, minutes=1)
        s.run(19)
        self.assertEqual(s.names(), ["on"])  # what is on goes on; not even the floor of two starts
        self.assertEqual(s.why["release"], "the person has the Mac for 1 min more")
        s.run(2)
        self.assertIn("release", s.started)
        self.assertIn("short", s.started)

    def test_the_person_keeps_the_mac_also_when_nothing_is_on(self):
        s = Sim()
        s.st["mine"] = s.now + 60
        s.ask("a")
        s.step()
        self.assertEqual(s.names(), [])
        s.st["mine"] = 0
        s.step()
        self.assertEqual(s.names(), ["a"])

    def test_the_line_goes_on_in_its_order_after_the_person(self):
        s = Sim(avail=40)
        s.st["mine"] = s.now + 35 * 60
        s.ask("alone")["alone"] = True  # its clock of 20 min for a line that stands still does not run meanwhile
        s.step()
        s.ask("a"), s.ask("b")
        cut = s.ask("cut", cwd="/cut")
        s.step()
        h.leave(s.st, cut, s.now)  # the hook has refused it after nine minutes
        s.run(36)
        self.assertEqual(s.names(), ["alone"])
        s.run(10)
        self.assertEqual(s.ask("again", cwd="/cut")["asked"], cut["asked"])  # a kept place counts from the end of that time
        s = Sim()
        h.leave(s.st, s.ask("cut"), s.now)
        s.st["mine"] = s.now + 60
        s.run(17)
        self.assertEqual(s.st["ghosts"], [])  # and not for ever

    def test_the_turn_of_the_others_after_an_alone_run_waits_for_the_person_too(self):
        clock = [1000.0]
        with tempfile.TemporaryDirectory() as d, mock.patch.object(h, "DIR", d), mock.patch.object(h.time, "time", lambda: clock[0]):
            with h.queue() as st:
                st["open"] = 1300.0  # an alone run ended five minutes ago: five more for the others
            h.mine(20)
            self.assertEqual(json.load(open(os.path.join(d, "state.json")))["open"], 1000 + 20 * 60 + 300)
            clock[0] += 60
            h.mine(0)  # back after a minute
            self.assertEqual(json.load(open(os.path.join(d, "state.json")))["open"], 1060 + 300)
            clock[0] += 400
            h.mine(5)
            self.assertEqual(json.load(open(os.path.join(d, "state.json")))["open"], 1360)  # over before: nothing comes back
        s = Sim(avail=40)
        s.ask("measure", minutes=2)["alone"] = True
        s.step()
        s.st["mine"] = s.now + 30 * 60
        s.ask("next")["alone"] = True
        s.ask("unit", minutes=3)
        s.run(31)  # the alone run ended while the person had the Mac
        self.assertEqual(s.names(), ["unit"])  # the ten minutes of the others begin only now

    def test_the_state_of_an_older_copy_and_beside_one(self):  # a waiting ramqueue.py run goes on with the code it was started with
        old = {k: v for k, v in h.fresh_state().items() if k != "mine"}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(h, "DIR", d):
            with open(os.path.join(d, "state.json"), "w") as f:
                json.dump(old, f)
            with h.queue() as st:
                h.tick(st, machine(), 100.0, lambda *_: True)
                self.assertEqual(h.next_run(st, machine(), 100.0), (None, {}))
            until = h.mine(5)
            with mock.patch.object(h, "fresh_state", lambda: dict(old)), h.queue():
                pass  # the older copy reads and writes the state
            with h.queue() as st:
                self.assertEqual(st["mine"], until)

    def test_a_crashed_owner_frees_its_place_and_a_cut_off_wait_keeps_its_own(self):
        s = Sim(avail=5, foreign=1)
        a, b, c = s.ask("a", gb=4), s.ask("b", gb=4), s.ask("c", gb=4)
        s.step()
        a["tree"] = [[7, 1], [8, 2]]
        b["stops"] = 1
        s.dead.update({a["pid"], b["pid"]})
        s.step()
        self.assertEqual((s.names(), s.st["orphans"]), (["c"], [[7, 1], [8, 2]]))  # what a left behind is ended by the next look
        s.ask("d", gb=4, cwd="/other")
        s.now += 60
        back = s.ask("b again", gb=4)  # the same folder and kind of run, after its caller was killed or refused
        self.assertLess(h.order(back), h.order(s.get("d")))
        self.assertEqual(back["stops"], 1)
        s.now += h.GHOST_S + 1
        s.step()
        self.assertEqual(s.st["ghosts"], [])

    def test_a_suspended_owner_holds_nobody_up(self):
        s = Sim()
        s.ask("sleeper"), s.ask("b")
        s.get("b")["beat"] = s.now + h.FRESH_S + 1
        self.assertEqual(h.next_run(s.st, machine(), s.now + h.FRESH_S + 1)[0], "b")

    def test_pressure_2_stops_what_is_over_the_floor_and_it_returns(self):
        s = Sim(avail=30)
        s.ask("browser", h.LONG, gb=9, minutes=47, kind="browser")
        s.step()
        s.ask("unit", gb=3, minutes=5), s.ask("unit2", gb=3, minutes=5)
        s.run(1)
        s.pressure = 2
        s.ask("new")
        s.step()
        self.assertEqual((s.names(), s.why["new"]), (["browser", "unit", "unit2"], "memory pressure 2"))
        s.run(h.TIGHT_S / 60)
        self.assertEqual(s.get("browser")["state"], "stopping")  # the lowest class
        s.step()
        s.pressure = 1
        s.step()
        self.assertEqual((s.names("waiting"), s.get("browser")["stops"]), (["browser", "new"], 1))
        self.assertIn("tight a moment ago", s.why["browser"])
        s.run(60)
        self.assertEqual(set(s.ended), {"browser", "unit", "unit2", "new"})

    def test_pressure_2_leaves_the_floor_alone_and_4_does_not(self):
        s = Sim()
        s.ask("old", minutes=47), s.step(), s.run(3), s.ask("young", minutes=47)
        s.step()
        s.pressure = 2
        s.run(3)
        self.assertEqual(s.names(), ["old", "young"])
        s.pressure = 4
        s.step()
        self.assertEqual((s.names("stopping"), s.names()), (["young"], ["old"]))  # the one that lost least, one at a time
        s.run(1)
        self.assertEqual((s.names(), len(s.names("waiting"))), ([], 2))
        s.run(30)
        self.assertEqual(s.names(), [])  # pressure 4: nothing starts, however long it waits
        s.pressure = 1
        s.run(1)
        self.assertEqual(s.names(), ["old", "young"])

    def test_after_two_stops_a_run_goes_on_to_its_end(self):
        s = Sim()
        s.ask("poor", minutes=20)
        for _ in range(2):
            s.run(1.2)
            s.pressure = 4
            s.step(), s.step()
            s.pressure = 1
        s.run(1)
        self.assertEqual((s.names(), s.get("poor")["stops"]), (["poor"], 2))
        s.pressure = 4
        s.run(19.5)
        self.assertIn("poor", s.ended)

    def test_never_stopped_an_unknown_command_and_one_that_reads_from_a_pipe(self):
        s = Sim()
        s.ask("odd", h.LONG, kind="other"), s.ask("piped", h.LONG)
        s.get("piped")["once"] = True
        s.step()
        s.pressure = 4
        s.run(1)
        self.assertEqual(s.names(), ["odd", "piped"])

    def test_swap_that_grows_fast_is_tight(self):
        s = Sim()
        s.ask("a")
        s.step()
        s.st["swap"] = []
        h.tick(s.st, machine(swap=3.0), s.now + 2, lambda *_: True)
        h.tick(s.st, machine(swap=3.9), s.now + 10, lambda *_: True)
        self.assertEqual(s.get("a")["state"], "running")
        h.tick(s.st, machine(swap=4.1), s.now + 20, lambda *_: True)
        self.assertEqual(s.get("a")["state"], "stopping")

    def test_the_ceiling_counts_the_runs_outside_the_queue(self):
        s = Sim(avail=500, cores=100)
        for n in range(10):
            s.ask(str(n), gb=1)
        s.step()
        self.assertEqual(len(s.names()), h.CEILING)
        s = Sim(avail=500, foreign=h.CEILING)
        s.ask("a")
        s.step()
        self.assertEqual(s.names(), [])


class Learning(unittest.TestCase):
    def rec(self, cmd="vitest run", **kw):
        return {"kind": "unit", "project": "p", "folder": None, "cwd": "/w", "cmd": h.shown(cmd), "sum": h.text_sum(cmd), "gb": 2, "cores": 4, "min": 1, "exit": 0,
                "stopped": False, **kw}

    def test_guess_then_kind_then_the_command_itself(self):
        self.assertEqual(h.estimate("unit", ["vitest run"], "p", [])["gb"], h.GUESS["unit"][0])
        own = [self.rec(gb=2), self.rec(gb=6), self.rec(gb=99, stopped=True), self.rec(gb=0.1, min=0.01, exit=1)]
        e = h.estimate("unit", ["vitest run"], "p", own)
        self.assertEqual((e["gb"], e["short"], e["known"]), (6, True, 2))
        # the hook sees the whole line, the recorder only the run in it
        self.assertEqual(h.estimate("unit", h.re.split(r" (?:[;|&]+) ", h.shown(h.normal("cd /x; A=1 vitest run 2>&1 | tail"))), "p", own)["known"], 2)
        # a whole browser suite broken off after a minute is still planned as a whole one
        e = h.estimate("browser-all", ["playwright test"], "p", [self.rec(kind="browser-all", cmd="playwright test", gb=2.4, min=1.4, exit=None)])
        self.assertEqual((e["gb"], e["min"]), (h.GUESS["browser-all"][0], 45))
        # three small runs of other commands do not make an unknown whole suite small or short
        e = h.estimate("unit", ["vitest run --all"], "p", [self.rec(gb=0.5, min=0.2)] * 3)
        self.assertEqual((e["gb"], e["short"]), (h.GUESS["unit"][0], False))
        self.assertTrue(h.estimate("typecheck", ["tsc -p b"], "p", [self.rec(kind="typecheck", cmd="tsc -p a", min=0.3)] * 3)["short"])

    # one command in three folders of a repository; "wt" is one worktree of it
    JEST = [("catalog", 4.27, 4.55, 0.8), ("billing", 16.87, 5.94, 0.96), ("search", 6.31, 4.99, 7.23)]

    def jest(self, runs=JEST, **kw):
        return [self.rec(cwd=f"/s/wt/{folder}", folder=folder, cmd="npx jest", gb=gb, cores=cores, min=minutes, exit=None, **kw) for folder, gb, cores, minutes in runs]

    def test_each_service_is_known_by_its_folder(self):
        gb = lambda folder, records: h.estimate("unit", ["npx jest"], "p", records, folder)["gb"]
        records = self.jest()
        self.assertEqual([gb(f, records) for f in ("catalog", "billing", "search")], [4.27, 16.87, 6.31])
        self.assertEqual((gb("reports", records), gb(None, records), gb("api", records)), (16.87,) * 3)  # no runs of its own: the highest of all
        self.assertEqual(gb("", records + [{**records[0], "folder": "", "gb": 3.0}] * 3), 3.0)  # the root is a folder too

    def test_a_quick_or_broken_run_does_not_make_a_big_one_small(self):
        gb = lambda records: h.estimate("unit", ["npx jest"], "p", records, "billing")["gb"]
        quick = self.jest([("billing", 0.24, 0.3, 0.17)])
        self.assertEqual(gb(self.jest() + quick), 16.87)
        self.assertEqual(gb(self.jest()[::2] + quick), 6.31)  # the only one of its own: what the others take still counts
        # a big one, then runs of single files typed alike: the last three runs instead of eight would have said 0.23
        self.assertEqual(gb(self.jest([("billing", g, 1, 1) for g in (11.27, 0.24, 0.57, 0.23, 0.22, 0.21)])), 11.27)

    def test_commands_that_look_alike_once_masked_are_learned_apart(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(h, "DIR", d):
            ask = lambda cmd: h.request(cmd, d, {}, os.getpid())

            def ran(cmd, gb):
                t = h.Tree(os.getpid())
                t.peak = gb
                h.record(t, ask(cmd), 0)
            for _ in range(3):
                ran("npm run test:smoke", 0.3), ran("npm run test:everything", 9.0)
            self.assertEqual([ask(c)["gb"] for c in ("npm run test:smoke", "A=1 npm run test:smoke 2>&1 | tail", "npm run test:everything")], [0.3, 0.3, 9.0])
            text = open(os.path.join(d, "runs.jsonl")).read()
            self.assertNotIn("smoke", text)  # still masked
            ran("npm run test:nightly", 12.0)
            for _ in range(8):
                ran("npm run test:smoke", 0.3)
            self.assertEqual((ask("npm run test:nightly")["gb"], ask("npm run test:smoke")["gb"]), (12.0, 0.3))
        # the same command in another worktree or session, by its full path
        a, b = (h.text_sum(h.normal(f"/usr/local/bin/node /o/workspaces/p/{w}/node_modules/.bin/jest --config /tmp/{w}/x.json --out=/tmp/{w}/r")) for w in ("wt-1", "wt-2"))
        self.assertEqual(a, b)

    def test_runs_that_look_the_same_are_a_guide_for_a_new_command(self):
        plan = lambda cmd, records: h.estimate("unit", [cmd], "p", records)
        self.assertEqual((plan("vitest run", [self.rec(gb=6)] * 3)["gb"], plan("vitest run", [self.rec(gb=6)] * 3)["known"]), (6, 3))
        others = [self.rec(cmd="npm run test:nightly", gb=9.0)] * 3  # masked: "npm run …", until the command has three runs of its own
        new = [self.rec(cmd="npm run test:smoke", gb=0.3)]
        self.assertEqual([plan("npm run test:smoke", others + new * n)["gb"] for n in (0, 1, 2, 3)], [9.0, 9.0, 9.0, 0.3])
        self.assertEqual(plan("npm run test:other", new * 8)["gb"], h.GUESS["unit"][0])  # small runs of another one do not make it small

    def test_forget_puts_the_old_peaks_of_one_kind_and_folder_aside(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(h, "DIR", os.path.join(d, "state")):
            repo = os.path.join(d, "p")
            os.makedirs(os.path.join(repo, "billing"))
            subprocess.run(["git", "init", "-q", repo], check=True)
            self.assertEqual((h.place_of(repo), h.place_of(repo + "/billing")), (("p", ""), ("p", "billing")))
            self.assertEqual([h.typed_place(c, repo) for c in ("cd billing && npx jest", f"cd '{repo}/billing'; npx jest", "cd $X && npx jest", "cd nope; npx jest", "npx jest")],
                             [("p", "billing")] * 2 + [("p", None), ("p", None), ("p", "")])
            for r in self.jest([("billing", 7.3, 5, 6.4)] * 8 + self.JEST[::2]) + [self.rec(kind="typecheck", cwd="/s/wt/billing", gb=1.9)]:
                h.append("runs.jsonl", r)
            gb = lambda: h.request("cd billing && npx jest", repo, {}, os.getpid())["gb"]
            self.assertEqual(gb(), 7.3)
            with mock.patch("builtins.print") as said:
                self.assertEqual(h.forget("unit", repo + "/billing"), 0)
            self.assertEqual(said.call_args[0][0], "forgotten: 8 runs of unit in billing of p, up to 7.3 GB")
            self.assertEqual((len(h.learned()), len(h.rows("runs.jsonl")), gb()), (3, 11, 6.31))  # until it ran again: what the others take
            with mock.patch.object(h.time, "time", lambda now=time.time: now() + 5):
                h.append("runs.jsonl", self.jest([("billing", 3.4, 2.7, 0.83)])[0])
                self.assertEqual(gb(), 3.4)
            h.append("runs.jsonl", self.rec(folder="", gb=7.0))
            with mock.patch("builtins.print") as said:
                h.forget("unit", repo)
            self.assertEqual(said.call_args[0][0], "forgotten: 1 runs of unit in the root of p, up to 7.0 GB")
            with mock.patch.object(h, "say"):
                self.assertEqual((h.forget("jest", repo), h.forget("unit", d)), (64, 64))

    def test_a_curve_needs_three_runs_and_keeps_the_highest_step(self):
        runs = [self.rec(gb=4, curve=c) for c in ([1, 4, 2], [2, 4], [1, 2, 4, 1])]
        self.assertIsNone(h.estimate("unit", ["vitest run"], "p", runs[:2])["curve"])
        self.assertEqual(h.estimate("unit", ["vitest run"], "p", runs)["curve"], [2.0, 4.0, 4.0, 4.0])

    def test_classes(self):
        est = lambda **kw: {"short": False, "min": 5, **kw}
        self.assertEqual(h.class_of(est(short=True, min=1), False, True), h.SHORT)
        self.assertEqual(h.class_of(est(), False, False), h.NORMAL)
        self.assertEqual(h.class_of(est(), False, True), h.LONG)  # the same command again within the hour
        self.assertEqual(h.class_of(est(min=47), False, False), h.LONG)
        self.assertEqual(h.class_of(est(min=47), True, True), h.RELEASE)

    def test_kinds(self):
        for cmd, kind in {"pnpm exec vitest run": "unit", "node scripts/with-db.mjs run -- pnpm exec vitest run --project int": "int",
                          "node scripts/with-db.mjs run -- pnpm exec playwright test -c e2e": "browser-all", "pnpm exec playwright test -c e2e start.e2e": "browser",
                          "cd x && pnpm exec playwright test -c e2e --reporter=line > a.log 2>&1; tail a.log": "browser-all", "pnpm exec playwright test step -c e2e": "browser",
                          "node scripts/e2e.mjs playwright test --forbid-only --shard 1/3": "browser-all",
                          "node scripts/e2e.mjs playwright test paid.e2e.ts": "browser", "bash scripts/check.sh": "check",
                          "pnpm exec playwright test -c e2e -g 'a form'": "browser", "pnpm exec tsc --noEmit -p apps/web": "typecheck",
                          "pnpm exec next build": "build", "npm ci": "install", "pnpm install --frozen-lockfile": "install", "python3 x.py": "other",
                          "npm run test:integration": "int", "npm run api:typecheck": "typecheck",
                          # the install is the small part of the line
                          "pnpm install && pnpm exec vitest run": "unit", "npm ci; npm run typecheck": "typecheck", "pnpm install --frozen-lockfile 2>&1 | tail && pnpm -r build": "build",
                          "pnpm i && bash scripts/check.sh": "check", "npm ci --prefix test": "install", "npm install --save-dev jest": "install",
                        
                          "pnpm test": "unit", "yarn test": "unit", "pnpm run test:unit": "unit", "pnpm -r test": "unit", "pnpm --filter @app/web test": "unit", "yarn test:integration": "int",
                          "pnpm run build": "build", "yarn lint": "other", "pnpm -r --if-present build": "build"}.items():
            self.assertEqual(h.kind_of(cmd), kind, cmd)

    def test_a_run_of_npm_is_known_by_what_was_typed(self):
        """npm hides its command line behind a title; the run in ps is a bare tsc."""
        ps = "\n".join(("  1 0 01:00 0.0 launchd /sbin/launchd", " 10 1 01:00 0.0 npm run typechec npm run typecheck", " 11 10 01:00 0.0 node node ./tsc --noEmit -p a",
                        " 20 1 01:00 0.0 npm exec tsc --n npm exec tsc -p b --noEmit", " 21 20 01:00 0.0 node node ./node_modules/.bin/tsc -p b --noEmit",
                        " 30 1 01:00 0.0 npm test         npm test", " 31 30 01:00 0.0 node node --test t.mjs"))
        with mock.patch.object(h, "out", lambda *a, **k: ps):
            procs = h.processes()
        for pid, typed in ((11, "npm run typecheck"), (21, "npx tsc -p b --noEmit"), (21, "nice -n 15 npx tsc -p b --noEmit"), (31, "npm test")):
            self.assertEqual(h.normal(procs[h.typed(pid, procs)][4]), h.normal(typed))

    def test_a_command_reads_the_same_typed_and_from_ps(self):
        self.assertEqual(h.normal("A=1 node scripts/with-db.mjs run -- pnpm exec vitest run > /tmp/x 2>&1"),
                         h.normal("node /abs/scripts/with-db.mjs run -- pnpm exec vitest run"))
        self.assertEqual(h.normal("node /usr/local/bin/pnpm exec tsc -p a"), "pnpm exec tsc -p a")


class Hook(unittest.TestCase):
    COMMANDS = ["pnpm exec vitest run", "cd /x && A=1 pnpm exec vitest run 2>&1 | tail", "nohup pnpm exec vitest run > log &", "npx jest", "npx jest a.spec.ts", "pnpm exec vitest run a.test.ts",
                "bash -c 'pnpm exec vitest run'", "x=$(npx jest)", "cat <<EOF | sh\nnpx jest\nEOF", "{ echo 'npx jest'; } > a.sh; sh a.sh", "grep 'playwright test' x", "node -e \"require('jest')\"",
                "pnpm exec tsc -p a; tsc>types.log", "pnpm install", "npm -s test", "git status", "ls", ""]

    def said(self, main, rules, text):
        stdin, sys.stdin = sys.stdin, h.io.StringIO(text)
        try:
            with h.contextlib.redirect_stdout(h.io.StringIO()) as out, mock.patch.object(rules.time, "sleep", lambda s: None):
                main()
        finally:
            sys.stdin = stdin
        return out.getvalue()

    def both(self, cmd, answer, mode="on"):
        """(what rules.py says by itself and how often it asks, the same through our hook) for one answer to "is there a place"."""
        text, asked = json.dumps({"tool_input": {"command": cmd}, "cwd": "/"}), []
        old, new = h.load_rules(), h.load_rules()
        old.WAIT_S = new.WAIT_S = 0
        old.slot_free = lambda: (asked.append("old"), answer)[1]
        with mock.patch.object(h, "load_rules", lambda: new), mock.patch.object(h, "mode", lambda: mode), mock.patch.object(h, "recorder_lock", lambda: None), \
                mock.patch.object(h.Place, "look", lambda place: (asked.append("new"), answer)[1]):
            a, b = self.said(old.main, old, text), self.said(lambda: h.hook(text), new, text)
        return (a, asked.count("old")), (b, asked.count("new"))

    def test_the_hook_says_what_the_rules_say(self):
        """No command is read or changed by us: the same words and the same number of questions, with a place and without."""
        asked = 0
        for cmd in self.COMMANDS:
            for answer in ((True, ""), (False, "place 1 of 2 (normal): needs 4.0 GB, 1.0 free")):
                rules, ours = self.both(cmd, answer)
                self.assertEqual(ours, rules, cmd)
                asked += ours[1]
        self.assertGreater(asked, 20)

    def seen(self, *argvs, **kw):
        """What h.processes() shows of these real processes, once each has its own name."""
        for argv in argvs:
            p = subprocess.Popen(argv, **kw)
            self.addCleanup(p.wait), self.addCleanup(p.kill)
            end = time.time() + 20
            while argv[-1] not in (row := h.processes().get(p.pid, ("",) * 5))[4]:
                self.assertLess(time.time(), end, row)
            yield p.pid, row

    def test_a_node_by_its_full_path_is_counted(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("vitest.mjs", "small.mjs"):
                with open(os.path.join(d, name), "w") as f:
                    f.write("setTimeout(() => {}, 6e4)")
            node = shutil.which("node")
            self.assertGreater(len(node), 16)
            procs = dict(self.seen([node, f"{d}/vitest.mjs", "run"], [node, f"{d}/small.mjs", "one"], ["node", f"{d}/vitest.mjs", "two"]))
            suite, small, bare = procs
            rules = h.load_rules()
            self.assertCountEqual(h.heavy_roots(procs, rules), [suite, bare])
            self.assertEqual(h.normal(procs[suite][4]), "vitest.mjs run")
            with mock.patch.object(h, "out", lambda *a, **k: f" 10 1 00:09 0.0 {node[:16]} {node} /x/with-db.mjs run -- a\n 11 10 00:09 0.0 node             node /x/vitest.mjs run"):
                self.assertEqual(h.typed(11, h.processes()), 10)
            with mock.patch.object(h, "processes", lambda timeout: procs):
                self.assertEqual(rules.heavy_running(), 2)  # what rules.py counts when the queue has failed

    def test_a_name_that_ps_cuts_in_the_middle_of_a_letter(self):
        self.assertEqual(len(list(self.seen(["a" + "п" * 20, "61"], executable="/bin/sleep"))), 1)
        self.assertIn(h.load_rules().slot_free()[0], (True, False))  # and rules.py can be asked too

    def test_go_test_is_counted(self):
        row = lambda args, age="00:05", cpu=50.0: (1, age, cpu, args.split()[0][:16], args)
        procs = {10: row("go test ./..."), 11: (10, "00:03", 90.0, "/tmp/go-build1/b", "/tmp/go-build1/b001/a.test -test.v"), 20: row("/usr/local/go/bin/go test -run X ./a"),
                 30: row("go build ./..."), 40: row("go test ./hangs", "30:00", 0.0), 50: row("vi go test")}
        self.assertCountEqual(h.heavy_roots(procs, h.load_rules()), [10, 20])

    def test_a_mac_in_another_language(self):
        with mock.patch.dict(os.environ, LC_ALL="uk_UA.UTF-8"):
            self.assertGreaterEqual(h.Meter().read()["swap"], 0)  # sysctl says 5687,12M
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, LC_ALL="C"):
            folder = os.path.join(os.path.realpath(d), "тека")
            os.mkdir(folder)
            (pid, _), = self.seen(["sleep", "62"], cwd=folder)
            self.assertEqual(h.cwd_of(pid), folder)

    # Typical commands of a project with npm scripts.
    TYPICAL = {"npx tsc -p a --noEmit": "typecheck", "nice -n 15 npx tsc -p a --noEmit": "typecheck", "npm run typecheck": "typecheck", "npx tsc --noEmit -p a": "typecheck",
              "npm run --silent api:typecheck": "typecheck", "nice -n 10 npm run typecheck": "typecheck", "nice -n 15 npm run --silent typecheck": "typecheck",
              "npm run typecheck -- --incremental": "typecheck", "npm test": "unit", "nice -n 15 npm test": "unit", "nice -n 10 npm test 2>&1 | tail": "unit",
              "npm run typecheck && npm run lint && npm test": "unit", "npm run typecheck && npm run lint && npx vitest run": "unit", "npx jest --findRelatedTests a.ts": "unit",
              "npx jest --maxWorkers=2 --findRelatedTests a.ts": "unit", "nice -n 10 npm run api:test:integration:local": "int", "npm ci": "install", "npm ci --no-audit --no-fund": "install",
              "npm ci --prefix a --no-audit --no-fund": "install", "pnpm install --prod --frozen-lockfile": "install", "pnpm install --frozen-lockfile": "install",
              "nice -n 15 npm run api:build": "build", "npm run build": "build", "npm run api:test:build": "build", "go test ./...": "unit", "npx jest": "unit"}

    def test_typical_commands_are_held_and_known(self):
        asked = 0
        for cmd, kind in self.TYPICAL.items():
            for answer in ((True, ""), (False, "place 2 of 2")):
                rules, ours = self.both(cmd, answer)
                self.assertEqual(ours, rules, cmd)  # the same words, the same cap of the jest workers
                asked += ours[1]
            self.assertEqual(h.kind_of(cmd), kind, cmd)  # known, so it has a first guess and a place among its like
        self.assertGreater(asked, 40)
        self.assertIn("--maxWorkers=4", self.both("npx jest", (True, ""))[1][0])

    def test_a_plain_line_of_ramqueue_run_waits_by_itself(self):
        """Not nine minutes in the hook and then again; only when the line is that one plain command."""
        for tail, asked in ((" run -- node scripts/e2e.mjs playwright test --forbid-only", 0), (" run -- npx jest; npx jest", 1), (" run -- npx jest && npx jest", 1), (" run -- npx jest \nnpx jest", 1),
                            (" run -- npx jest $(npx jest)", 1), (" status; npx jest", 1), (" run --\nnpx jest", 1), (" run -- npx jest\n", 1), ("\nrun -- npx jest", 1)):
            self.assertEqual(self.both(f"python3 {TOOL}{tail}", (False, "x"))[1][1], asked, tail)
        self.assertEqual(self.both("python3 /tmp/ramqueue.py run -- npx jest", (False, "x"))[1][1], 1)
        self.assertEqual(self.both(f"python3 {TOOL} run --alone -- npx jest", (False, "x"))[1][1], 0)
        self.assertEqual(h.request(f"python3 {TOOL} run --alone -- npx jest | tail", HERE, {}, os.getpid())["lines"], [h.line_sum("npx jest")])  # and takes the place of its line

    def test_in_shadow_it_says_nothing_and_takes_no_place(self):
        for cmd in self.COMMANDS:
            self.assertEqual(self.both(cmd, (False, "x"), "shadow")[1], ("", 0), cmd)

    def test_only_one_recorder(self):
        with tempfile.TemporaryDirectory() as d, open(os.path.join(d, "watch.lock"), "a") as lock:
            h.fcntl.flock(lock, h.fcntl.LOCK_EX)
            r = subprocess.run([sys.executable, TOOL, "hook"], input=json.dumps({"tool_input": {"command": "npx jest"}}), env={**os.environ, "RAMQUEUE_DIR": d}, capture_output=True, text=True)
            self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
            self.assertEqual(subprocess.run(["pgrep", "-P", "1", "-f", TOOL + " watch$"], capture_output=True, text=True).stdout, "")


class Rules(unittest.TestCase):
    def test_what_is_heavy(self):
        r = h.load_rules()
        r.slot_free, r.WAIT_S = lambda: (False, "full"), 0

        def answer(cmd):
            stdin, sys.stdin = sys.stdin, h.io.StringIO(json.dumps({"tool_input": {"command": cmd}}))
            try:
                with h.contextlib.redirect_stdout(h.io.StringIO()) as out:
                    r.main()
            finally:
                sys.stdin = stdin
            return '"deny"' in out.getvalue()
        for cmd in ("pnpm test", "yarn test", "pnpm -r test", "npm run test:unit", "pnpm build", "yarn run typecheck", "pnpm -r build", "npm run build", "npx tsc --noEmit", "npx next build",
                    "npx playwright test", "npm ci", "go test ./...", "git commit -m x; npm test", "git commit -m \"$(npm test)\"", "cd a\njest", "cd a\nvitest run", "CI=1 jest", "npx --yes jest", "npm t", "npm i", "npm install", "pnpm i", "yarn", "cd a && yarn",
                    "pnpm --filter api test", "pnpm -F api build", "npm --prefix x test", "npx jest a.spec.ts; npm test", "docker build -t x . && npm test", "npx playwright test a.spec.ts", "node -e \"require('jest')\""):
            self.assertTrue(answer(cmd), cmd)
        for cmd in ("npx jest a.spec.ts", "npx tsc a.ts b.ts", "npm run typecheck:fast", "pnpm add esbuild", "grep jest package.json", "git commit -m 'run npm test before'", "gh pr create --body 'npm test is green'",
                    "cat > a.md <<'EOF'\nnpx tsc\nEOF", "npm run lint", "ls", "npm run test:fast", "npx jest \\\n  a.spec.ts", "npx vitest run a.test.ts | tail", "git commit -m \"never node -e require('jest')\"", "yarn lint", "pnpm --filter api lint", "grep 'npm install' a.md"):
            self.assertFalse(answer(cmd), cmd)


class Install(unittest.TestCase):
    """The installer in a home folder of its own."""

    def test_on_and_off(self):
        with tempfile.TemporaryDirectory() as home:
            env = {k: v for k, v in os.environ.items() if not k.startswith("RAMQUEUE_")} | {"HOME": home}
            install = lambda *a: subprocess.run([sys.executable, os.path.join(HERE, "install.py"), *a], env=env, capture_output=True, text=True)
            path, other = os.path.join(home, ".claude", "settings.json"), os.path.join(home, "other.json")
            tool = os.path.join(home, ".claude", "ramqueue", "ramqueue.py")
            os.mkdir(os.path.dirname(path))
            mine = {"model": "ї", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "true"}]}]}}
            for f in (path, other):
                with open(f, "w") as s:
                    json.dump(mine, s)
            os.chmod(path, 0o600)
            read = lambda f: json.load(open(f))
            with open(other, "a") as s:
                s.write("broken")
            self.assertNotEqual(install("on", path, other).returncode, 0)
            self.assertEqual((read(path), os.path.exists(tool)), (mine, False))  # nothing is changed when one of the files cannot be read
            with open(other, "w") as s:
                json.dump(mine, s)
            for _ in range(2):  # a second time changes nothing more
                r = install("on", path, other)
                self.assertEqual(r.returncode, 0, r.stderr)
                for f in (path, other):
                    self.assertEqual((len(read(f)["hooks"]["PreToolUse"]), read(f)["model"], read(f)["hooks"]["PreToolUse"][0]), (2, "ї", mine["hooks"]["PreToolUse"][0]))
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            self.assertEqual(len([n for n in os.listdir(os.path.dirname(path)) if "before-ramqueue" in n]), 1)
            line = read(path)["hooks"]["PreToolUse"][1]["hooks"][0]["command"]
            bad = json.dumps({"tool_input": {"command": "node -e \"require('jest')\""}})
            says = lambda: subprocess.run(["sh", "-c", line], input=bad, env=env, capture_output=True, text=True)
            self.assertIn('"deny"', says().stdout)
            good = open(tool).read()
            with open(tool, "w") as s:
                s.write("broken(")
            self.assertIn('"deny"', says().stdout)  # rules.py answers alone
            with open(tool, "w") as s:
                s.write(good)
            self.assertEqual(install("off", path, other).returncode, 0)
            self.assertEqual((read(path), read(other)), (mine, mine))
            self.assertNotEqual(install("on", os.path.join(home, "typo.json")).returncode, 0)
            self.assertFalse(os.path.exists(os.path.join(home, "typo.json")) or os.path.exists(tool))
            self.assertEqual(install("on", path).returncode, 0)
            with open(path, "a") as s:
                s.write("broken")
            self.assertNotEqual(install("off", path).returncode, 0)
            self.assertFalse(os.path.exists(tool))  # off all the same
            self.assertEqual((says().stdout, says().returncode), ("", 0))  # a session that still has the line is not held


class Idle(unittest.TestCase):
    """What holds memory for nothing: made-up processes, containers and simulators; the git part on a real small repo."""

    def test_servers_browsers_and_simulators(self):
        p = lambda ppid, args: (ppid, "10:00", 0.0, args.split()[0], args)
        procs = {10: p(1, "node next/dist/bin/next dev"), 11: p(10, "next-server (v16)"), 20: p(1, "node next/dist/bin/next dev"), 30: p(1, "/x/chrome-headless-shell --a"),
                 31: p(30, "/x/chrome-headless-shell --type=renderer"), 40: p(99, "/x/chrome-headless-shell --b"), 99: p(1, "node playwright"),
                 50: p(1, "launchd_sim /Devices/UDID-1/x"), 51: p(50, "SpringBoard"), 60: p(1, "launchd_sim /Devices/UDID-2/x"), 61: p(1, "node appium --udid UDID-2"),
                 70: p(1, "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")}
        cwd = {10: "/x/workspaces/x/wt-1", 11: "/x/workspaces/x/wt-1", 20: "/x/workspaces/x/wt-2", 30: "/x/workspaces/x/wt-3"}.get
        look = lambda procs: h.idle_processes(procs, lambda pid: 1.0, lambda pid: cwd(pid, "/"), lambda d: "its branch is merged" if d == "/x/workspaces/x/wt-1" else "", {"UDID-1": "iPhone 17e", "UDID-2": "iPhone 18"})
        self.assertEqual(look(procs), [("server", "wt-1", 2.0, "its branch is merged"), ("test browser", "wt-3", 2.0, "its test is gone")])  # appium is on: no simulator is named
        helper = {80: p(1, "/x/ms-playwright/webkit-1/com.apple.WebKit.GPU.xpc/Contents/MacOS/GPU")}
        self.assertEqual(len(look({**procs, **helper})), 3)  # no test WebKit is on: it is left over
        self.assertEqual(len(look({**procs, **helper, 81: p(99, "/x/ms-playwright/webkit-1/pw_run.sh")})), 2)
        del procs[61]
        self.assertEqual([f[:3] for f in look(procs)][2:], [("simulator", "iPhone 17e", 2.0), ("simulator", "iPhone 18", 1.0)])

    def test_a_database_is_idle_after_30_quiet_minutes(self):
        seen = {}
        self.assertEqual(h.idle_databases(seen, {"pg": (1000, 0.3)}, 0), [])
        self.assertEqual(h.idle_databases(seen, {"pg": (1200, 0.3)}, 29 * 60), [])
        self.assertEqual(h.idle_databases(seen, {"pg": (1400, 0.3)}, 31 * 60)[0][:3], ("database", "pg", 0.3))
        self.assertEqual(h.idle_databases(seen, {"pg": (900_000, 0.3)}, 32 * 60), [])  # somebody asked
        self.assertEqual(h.idle_databases(seen, {}, 33 * 60) or seen, {})

    def test_a_merged_worktree_a_fresh_one_and_a_gone_one(self):
        with tempfile.TemporaryDirectory() as d:
            env = {**os.environ, **{f"GIT_{w}_{k}": "x" for w in ("AUTHOR", "COMMITTER") for k in ("NAME", "EMAIL")}, "GIT_CONFIG_GLOBAL": "/dev/null"}
            git = lambda *a, cwd: subprocess.run(["git", *a], cwd=cwd, env=env, check=True, capture_output=True)
            main, wt, new = (os.path.join(d, n) for n in ("main", "wt", "new"))
            os.mkdir(main)
            git("init", "-qb", "main", cwd=main), git("commit", "-qm", "0", "--allow-empty", cwd=main)
            git("worktree", "add", "-qb", "fix", wt, cwd=main), git("commit", "-qm", "1", "--allow-empty", cwd=wt)
            self.assertEqual(h.worktree_over(wt), "")  # at work
            git("merge", "-q", "--ff-only", "fix", cwd=main), git("worktree", "add", "-qb", "next", new, cwd=main)
            self.assertEqual([h.worktree_over(x) for x in (wt, new, main, os.path.join(d, "gone"))], ["its branch is merged", "", "", "its folder is gone"])


class Watching(unittest.TestCase):
    def test_the_checks_of_a_project_are_told_apart(self):
        """Its small and its big type check are two commands."""
        for a, b in (("npx tsc -p api/tsconfig.build.json --noEmit", "npx tsc -p tsconfig.json --noEmit"), ("npm run typecheck", "npm run api:typecheck:fast"), ("npm run api:test:unit", "npm run api:test:integration:local")):
            self.assertNotEqual(h.shown(h.normal(a)), h.shown(h.normal(b)))
        self.assertEqual(h.shown(h.normal("npm run api:typecheck")), "npm run api:typecheck")

    def test_only_known_words_reach_the_files(self):
        run = ["pnpm", "exec", "vitest", "run"]
        for argv in (["--token", "a s3cret b"], ["--db-password=a s3cret"], ["--passphrase", "s3cret"], ["postgres://me:p@s3cret@db/x"], ["-u", "me:s3cret"],
                     ["-H", "Authorization: Basic a s3cret"], ["DB_PASS=a s3cret"], ['{"token": "a s3cret"}'], ["s3cret"], ["a/s3cret.js"], ["DSN=x\\ s3cret"]):
            for cmd in (h.shlex.join(run + argv), " ".join(run + argv), h.shlex.join(argv + run)):  # typed, as ps shows it, in front
                self.assertNotIn("s3cret", h.shown(h.normal(cmd)), cmd)
        self.assertEqual(h.shown(h.normal("A='x \\' node scripts/with-db.mjs run --shard -- pnpm exec playwright test -c e2e start.e2e -g 'a form' > /tmp/x")),
                         "with-db.mjs run --shard -- pnpm exec playwright test -c e2e start.e2e -g …")
        self.assertEqual(h.normal("pnpm exec playwright test -g 'a form'"), h.normal("node /x/pnpm exec playwright test -g a form"))
        with tempfile.TemporaryDirectory() as d:  # and through the real record
            old, h.DIR = h.DIR, d
            try:
                e = h.request("pnpm exec vitest run --token 'a s3cret'", d, {}, os.getpid())
                h.record(h.Tree(os.getpid()), e, 0)
                self.assertNotIn("s3cret", json.dumps(e) + open(os.path.join(d, "runs.jsonl")).read())
            finally:
                h.DIR = old
        with tempfile.TemporaryDirectory() as d:
            os.chmod(d, 0o755)
            old, h.DIR = h.DIR, d
            try:
                h.append("x", {})
                self.assertEqual(os.stat(d).st_mode & 0o777, 0o700)
            finally:
                h.DIR = old

    def test_what_was_learned_outlives_the_change_of_the_file(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(h, "DIR", d):
            with open(os.path.join(d, "runs.jsonl"), "w") as f:
                f.write(json.dumps({"at": 1, "pad": "x" * 5_100_000}) + "\n")
            h.append("runs.jsonl", {"n": 2})
            self.assertEqual([r.get("n") for r in h.rows("runs.jsonl")], [None, 2])

    def test_two_writers_at_the_limit_keep_the_history(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(h, "DIR", d):
            with open(os.path.join(d, "runs.jsonl"), "w") as f:
                f.write(json.dumps({"at": 1, "pad": "x" * 5_100_000}) + "\n")
            size, other = os.path.getsize, [{"n": 2}]

            def getsize(path):
                got = size(path)
                if other:  # a second writer comes between the look and the rename
                    h.append("runs.jsonl", other.pop())
                return got
            with mock.patch.object(h.os.path, "getsize", getsize):
                h.append("runs.jsonl", {"n": 3})
            self.assertEqual([r.get("n") for r in h.rows("runs.jsonl")], [None, 2, 3])

    def test_nothing_is_asked_about_a_run_while_the_lock_is_held(self):
        me, held, real = os.getpid(), [], h.request
        procs = {me: (1, "00:09", 0.0, "node", "node /x/vitest.mjs run")}

        def request(*a):
            with open(os.path.join(h.DIR, "state.lock"), "a") as f:
                try:
                    h.fcntl.flock(f, h.fcntl.LOCK_EX | h.fcntl.LOCK_NB)
                    held.append(False)
                except BlockingIOError:
                    held.append(True)
            return real(*a)

        def read(meter):
            meter.rules, meter.procs = mock.Mock(age_s=lambda t: 9.0), procs
            return machine()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(h, "DIR", d), mock.patch.object(h, "heavy_roots", lambda *a: [me]), \
                mock.patch.object(h.Meter, "read", read), mock.patch.object(h, "request", request):
            self.assertEqual(h.Place("npx jest", d, "granted").look(), (True, ""))
            self.assertEqual(held, [False, False])  # the run outside and our own
            self.assertEqual([e["state"] for e in json.load(open(os.path.join(d, "state.json")))["runs"]], ["outside", "granted"])

    def test_after_a_question_the_machine_is_read_again(self):  # a folder may take seconds to answer
        me, slow, reads = os.getpid(), subprocess.Popen(["sleep", "67"]), []
        self.addCleanup(slow.wait), self.addCleanup(slow.kill)
        row = (1, "00:09", 0.0, "node", "node /x/vitest.mjs run")

        def read(meter):
            reads.append(len(reads))
            meter.rules, meter.procs = mock.Mock(age_s=lambda t: 9.0), {me: row} if len(reads) == 1 else {me: row, slow.pid: row}  # one more has come up meanwhile
            return machine(avail=20.0 - len(reads))
        with tempfile.TemporaryDirectory() as d, mock.patch.object(h, "DIR", d), mock.patch.object(h, "heavy_roots", lambda procs, rules: list(procs)), \
                mock.patch.object(h.Meter, "read", read), mock.patch.object(h, "request", mock.Mock(side_effect=h.request)) as request:
            meter = h.Meter()
            m, others = meter.look()
            self.assertEqual((m["avail"], set(others), len(reads)), (17.0, {me, slow.pid}, 3))  # the numbers and the runs are of the last read, after the last question
            meter.look()
            self.assertEqual((len(reads), request.call_count), (4, 2))  # nobody is asked about twice
            reads.clear()
            request.side_effect = lambda *a: None  # it ends while its folder is asked about: that took its time too
            self.assertEqual((h.Meter().look()[1], len(reads)), ({}, 3))

    def test_a_folder_that_does_not_answer(self):  # git hangs in it, as in a dead network folder
        with tempfile.TemporaryDirectory() as d:
            for name in ("git", "lsof"):
                with open(os.path.join(d, name), "w") as f:
                    f.write("#!/bin/sh\nexec sleep 12\n")
                os.chmod(f.name, 0o755)
            with mock.patch.dict(os.environ, PATH=f"{d}:{os.environ['PATH']}"):
                t = time.time()
                self.assertEqual((h.place_of("/net/dead"), h.cwd_of(os.getpid())), (("dead", None), "/"))
                self.assertLess(time.time() - t, 2 * h.ASK_S + 2)

    def test_after_a_failed_look_no_old_list_of_processes_is_used(self):
        """A pid of the last good list may belong to somebody else by now: nothing is taken into the tree from it."""
        looks, good = [], [True]

        def read(meter):
            if not good:
                raise OSError("vm_stat hangs")
            good.pop()
            meter.rules, meter.procs = mock.Mock(), {}
            return machine()
        kept = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        try:
            with tempfile.TemporaryDirectory() as d, mock.patch.object(h, "DIR", d), mock.patch.object(h, "heavy_roots", lambda *a: []), mock.patch.object(h.Meter, "read", read), \
                    mock.patch.object(h, "POLL_S", 0.2), mock.patch.object(h.Tree, "look", lambda tree, procs: looks.append(procs)), mock.patch.object(h.Runner, "clear_up", lambda *a: None):
                runner = h.Runner(["sleep", "1"])
                self.assertEqual(runner.attempt(), 0)
        finally:
            for s, was in kept.items():
                signal.signal(s, was)
        self.assertEqual(looks, [{}])  # one good look, then only failed ones

    def test_a_run_whose_folder_is_gone_does_not_stop_the_recorder(self):
        self.assertEqual(h.project_of("/no/such/wt-1"), "wt-1")

    def test_a_process_that_ends_before_its_look_is_passed_over(self):  # ps still shows it, then it is gone
        gone = subprocess.Popen(["true"])
        gone.wait()
        ours = {"id": "a", "pid": os.getpid(), "born": h.usage(os.getpid())[0], "state": "running", "started": time.time()}
        procs = {gone.pid: (1, "00:01", 0.0, "node", "node /x/vitest.mjs run"), os.getpid(): (1, "00:09", 0.0, "node", "node /x/vitest.mjs run b")}
        rules = mock.Mock(age_s=lambda t: 1.0)

        def read(meter):
            meter.rules, meter.procs = rules, procs
            return machine()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(h, "DIR", d), mock.patch.object(h, "heavy_roots", lambda *a: list(procs)), \
                mock.patch.object(h, "cwd_of", lambda pid: d), mock.patch.object(h.Meter, "read", read), mock.patch.object(h, "database_traffic", dict):
            with mock.patch.object(h.time, "sleep", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                h.watch()  # one look
            self.assertEqual([(r["what"], r.get("cmd")) for r in h.rows("shadow.jsonl")], [("started", "vitest.mjs run …")])
            # the queue itself never lost its look for it: the one that is there is seen, what was in the state stays
            st = {**h.fresh_state(), "runs": [ours]}
            see(st, procs, rules, time.time())
            self.assertEqual([(e["state"], e["pid"]) for e in st["runs"]], [("running", os.getpid()), ("outside", os.getpid())])

    def test_a_run_seen_in_the_middle_teaches_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            old, h.DIR = h.DIR, d
            try:
                t = h.Tree(os.getpid())
                h.record(t, {"kind": "unit", "project": "p", "cwd": "/w", "cmd": "c", "partial": True}, None, src="watch")
                self.assertEqual(h.estimate("unit", ["c"], "p", h.rows("runs.jsonl"))["known"], 0)
            finally:
                h.DIR = old


class Processes(unittest.TestCase):
    """The real tool with real processes. The machine is a file; the rules are a stand-in, so runs of others do not count."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.rules = self.file("rules.py", f"import os\nage_s = lambda t: 0\nholds_slot = lambda comm, args, *a: comm.endswith('node') and 'placeholder' in args and not os.path.exists({os.path.join(self.dir, 'hung')!r})\n")
        self.set()
        self.kids = []

    def tearDown(self):
        for p in self.kids:
            if p.poll() is None:
                p.terminate()
                p.wait(30)
        self.tmp.cleanup()

    def file(self, name, text):
        path = os.path.join(self.dir, name)
        with open(path + "~", "w") as f:
            f.write(text)
        os.replace(path + "~", path)
        return path

    def set(self, **kw):
        self.file("machine.json", json.dumps(machine(**kw)))

    def others(self, n):
        """n runs outside the queue: real processes, and the rules of these tests count them while the file "hung" is not there."""
        for _ in range(n):
            self.kids.append(subprocess.Popen(["node", "-e", "setTimeout(() => {}, 6e5)", "placeholder"], cwd=self.dir))

    def start(self, *argv, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, how=("run", "--"), **env):
        p = subprocess.Popen([sys.executable, TOOL, *how, *argv], stdout=stdout, stdin=stdin, stderr=subprocess.PIPE, text=True, cwd=self.dir,
                             env={**{k: v for k, v in os.environ.items() if k != "RAMQUEUE_RUN"}, "RAMQUEUE_DIR": self.dir, "RAMQUEUE_RULES": self.rules,
                                  "RAMQUEUE_MEASURE": os.path.join(self.dir, "machine.json"), **env})
        self.kids.append(p)
        return p

    def state(self):
        try:
            return {e["cmd"]: e for e in json.load(open(os.path.join(self.dir, "state.json")))["runs"] if e["state"] != "outside"}
        except (FileNotFoundError, ValueError):
            return {}

    def until(self, what, seconds=30):
        end = time.time() + seconds
        while time.time() < end:
            if what():
                return
            time.sleep(0.1)
        self.fail(f"not in {seconds} s; state {self.state()}")

    def running(self):
        return [c for c, e in self.state().items() if e["state"] == "running"]

    def test_exit_code_output_and_the_record(self):
        p = self.start("sh", "-c", "echo out; echo err >&2; exit 7")
        out, err = p.communicate(timeout=30)
        self.assertEqual((p.returncode, out, "err" in err), (7, "out\n", True))
        self.assertEqual(self.state(), {})
        r = json.loads(open(os.path.join(self.dir, "runs.jsonl")).read())
        self.assertEqual((r["exit"], r["stopped"], r["kind"]), (7, False, "other"))
        self.assertEqual(self.start("/no/such/tool").wait(30), 127)


    def test_alone_with_real_processes(self):
        self.file("mode", "on")
        a = self.start("sleep", "4")
        self.until(self.running)
        b = self.start("sleep", "5", how=("run", "--alone", "--"))
        self.until(lambda: "sleep 5" in self.state())
        self.assertEqual(self.running(), ["sleep 4"])  # 20 GB are free, and the floor is two
        self.until(lambda: self.running() == ["sleep 5"])
        c = self.start("sleep", "1")
        err = b.communicate(timeout=60)[1]
        self.assertEqual((a.wait(30), b.returncode, c.wait(30)), (0, 0, 0))
        self.assertIn("wants the Mac alone, still on: other of", err)
        self.assertIn("no other heavy run was on beside it", err)
        self.assertIn("has the Mac alone, for 20 min more at most", c.communicate()[1])

    def test_alone_says_when_it_was_not(self):
        """While the queue only watches, others may start: a run outside the queue comes up beside it."""
        p = self.start("sleep", "8", how=("run", "--alone", "--"))
        self.until(self.running)
        self.others(1)
        err = p.communicate(timeout=60)[1]
        self.assertIn("the queue only watches so far", err)
        self.assertIn("NOT alone, beside it: ", err)
        with open(self.rules, "a") as f:
            f.write("slot_free = lambda: (True, '')\n")
        err = self.start("true", how=("run", "--alone", "--"), RAMQUEUE_DIR=self.file("not-a-folder", "")).communicate(timeout=60)[1]
        self.assertIn("not known whether it was alone", err)

    def test_two_requests_at_one_moment_one_place(self):
        self.set(avail=3)
        self.others(1)  # ours is the second run, a third needs its memory (guessed 2 GB)
        fake = self.file("vitest", "#!/bin/sh\nsleep 3\n")
        os.chmod(fake, 0o755)
        ps = [self.start(fake, "run", str(n)) for n in range(3)]
        most = 0
        while any(p.poll() is None for p in ps):
            most = max(most, sum(e["state"] != "waiting" for e in self.state().values()))
            time.sleep(0.1)
        self.assertEqual((most, [p.returncode for p in ps]), (1, [0, 0, 0]))

    def test_a_killed_owner_frees_its_place(self):
        self.set(avail=3)
        self.others(1)
        fake = self.file("vitest", "#!/bin/sh\nexec sleep $1\n")
        os.chmod(fake, 0o755)
        a = self.start(fake, "40")
        self.until(self.running)
        child = subprocess.run(["pgrep", "-P", str(a.pid)], capture_output=True, text=True).stdout.split()
        b = self.start(fake, "0")
        self.until(lambda: len(self.state()) == 2)
        os.kill(a.pid, signal.SIGKILL)
        self.assertEqual(b.wait(20), 0)
        self.assertEqual([p for p in child if h.usage(int(p))], [])  # what the killed owner left behind is ended by the next one

    def test_a_run_leaves_nothing_running(self):
        p = self.start("sh", "-c", "(trap '' HUP; exec sleep 63) > /dev/null 2>&1 & sleep 3; exit 4")
        _, err = p.communicate(timeout=60)
        self.assertEqual((p.returncode, subprocess.run(["pgrep", "-f", "^sleep 63$"], capture_output=True).stdout), (4, b""))
        self.assertIn("left behind", err)

    def test_what_is_left_behind_may_end_by_itself(self):
        """A cleaner that outlives the command for a moment does its work."""
        p = self.start("sh", "-c", "(trap '' HUP; sleep 6; echo > cleaned) > /dev/null 2>&1 & sleep 4")
        _, err = p.communicate(timeout=60)
        self.assertEqual((p.returncode, os.path.exists(os.path.join(self.dir, "cleaned"))), (0, True))
        self.assertNotIn("left behind", err)

    def test_a_failed_question_about_others_leaves_the_own_tree_watched(self):
        with open(self.rules, "a") as f:
            f.write("slot_free = lambda: (True, '')\n")
        os.mkdir(os.path.join(self.dir, "runs.jsonl"))  # the history cannot be read: the queue fails, the simple limit lets the run in
        self.others(1)
        p = self.start("sh", "-c", "(trap '' HUP; exec sleep 68) > /dev/null 2>&1 & sleep 5; exit 4")
        _, err = p.communicate(timeout=60)
        self.assertEqual((p.returncode, subprocess.run(["pgrep", "-f", "^sleep 68$"], capture_output=True).stdout), (4, b""))
        self.assertIn("left behind", err)

    def test_sigterm_reaches_the_whole_tree(self):
        p = self.start("sh", "-c", "sleep 61 & sleep 62; true")
        find = lambda: subprocess.run(["pgrep", "-f", "^sleep 6[12]$"], capture_output=True, text=True).stdout.split()
        self.until(lambda: len(find()) == 2)
        kids = find()
        p.terminate()
        self.assertEqual(p.wait(30), 128 + signal.SIGTERM)
        self.assertEqual([k for k in kids if h.usage(int(k))], [])
        self.assertEqual(self.state(), {})

    def test_a_stop_and_a_return_give_the_right_result(self):
        """Stopped in the middle, started again by itself: exit 0, one clean result in the file, the bystander untouched."""
        fake = self.file("vitest", '#!/bin/sh\necho "attempt $$"\necho x >> tries\nsleep 8 & wait $!\necho "Tests 5 passed"\n')
        os.chmod(fake, 0o755)
        bystander = subprocess.Popen(["sleep", "60"])
        self.kids.append(bystander)
        with open(os.path.join(self.dir, "result"), "w") as f:
            p = self.start(fake, "run", stdout=f)
        self.until(lambda: self.running() and os.path.exists(os.path.join(self.dir, "tries")))
        self.set(pressure=4)
        self.until(lambda: any(e["stops"] == 1 for e in self.state().values()))
        self.assertGreater(min(e["had"] for e in self.state().values()), 0)  # counts toward the twenty minutes of --alone
        self.set(pressure=1)
        _, err = p.communicate(timeout=90)
        lines = open(os.path.join(self.dir, "result")).read().splitlines()
        self.assertEqual((p.returncode, len(lines), lines[3]), (0, 4, "Tests 5 passed"))
        self.assertIn("not a test result", lines[1])  # between the void attempt and the good one
        self.assertEqual(open(os.path.join(self.dir, "tries")).read(), "x\nx\n")
        self.assertIn("starts again by itself", err)
        self.assertIsNone(bystander.poll())
        got = [json.loads(l) for l in open(os.path.join(self.dir, "runs.jsonl"))]
        self.assertEqual([r["stopped"] for r in got], [True, False])

    def test_a_stop_keeps_what_was_in_a_file_opened_for_appending(self):
        fake = self.file("vitest", '#!/bin/sh\necho "attempt"\necho x >> tries\nsleep 8 & wait $!\necho "Tests 5 passed"\n')
        os.chmod(fake, 0o755)
        log = self.file("log", "yesterday\n")
        fd = os.open(log, os.O_WRONLY | os.O_APPEND)  # as a shell opens ">>": the offset is 0, not the end
        p = self.start(fake, "run", stdout=fd)
        os.close(fd)
        self.until(lambda: self.running() and os.path.exists(os.path.join(self.dir, "tries")))
        self.set(pressure=4)
        self.until(lambda: any(e["stops"] == 1 for e in self.state().values()))
        self.set(pressure=1)
        p.communicate(timeout=90)
        lines = open(log).read().splitlines()
        self.assertEqual((lines[:2], lines[3:]), (["yesterday", "attempt"], ["attempt", "Tests 5 passed"]))
        self.assertIn("not a test result", lines[2])

    def test_a_stop_keeps_what_another_command_wrote_to_the_same_file(self):
        fake = self.file("vitest", '#!/bin/sh\necho x >> tries\nsleep 8 & wait $!\necho "{\\"ok\\":1}"\n')
        os.chmod(fake, 0o755)
        for other in ("error TS2345\n", ""):
            with open(os.path.join(self.dir, "out"), "w") as f:
                p = self.start(fake, "run", stdout=f)
                self.until(lambda: self.running() and os.path.exists(os.path.join(self.dir, "tries")))
                f.write(other)  # the type check beside it, the same open file
            self.set(pressure=4)
            self.until(lambda: any(e["stops"] == 1 for e in self.state().values()))
            self.set(pressure=1)
            p.communicate(timeout=90)
            lines = open(os.path.join(self.dir, "out")).read().splitlines()
            self.assertEqual((lines[0], lines[-1]), ("error TS2345" if other else '{"ok":1}', '{"ok":1}'))
            self.assertEqual(len(lines), 3 if other else 1)  # nothing written before the stop: the report stays clean
            os.remove(os.path.join(self.dir, "tries"))
            os.remove(os.path.join(self.dir, "state.json"))  # the gap between two stops

    def test_a_long_run_still_knows_its_root(self):
        """Hundreds of short children later, the list for a killed owner holds the living: the root and its server."""
        p = subprocess.Popen(["sh", "-c", "sleep 64 & while :; do sleep 0.1; done"])
        self.kids.append(p)
        t = h.Tree(p.pid)
        for n in range(40):
            t.look(h.processes())
            time.sleep(0.05)
        self.assertIn(p.pid, t.owned)
        self.assertLessEqual(len(t.owned), 4)
        t.kill(5)

    def test_a_run_that_reads_from_a_pipe_is_not_stopped(self):
        """git diff | xargs vitest: a second start would find an empty list, run nothing and be green."""
        fake = self.file("vitest", '#!/bin/sh\necho "$@" >> tries\nsleep 9\nexit 3\n')
        os.chmod(fake, 0o755)
        p = self.start("xargs", fake, "run", stdin=subprocess.PIPE)
        p.stdin.write("a.test.ts\n"), p.stdin.close()
        p.stdin = None
        self.until(lambda: self.running() and os.path.exists(os.path.join(self.dir, "tries")))
        self.assertEqual([e["kind"] for e in self.state().values()], ["unit"])
        self.set(pressure=4)
        p.communicate(timeout=60)
        self.assertNotEqual(p.returncode, 0)  # the red result of the one attempt
        self.assertEqual(open(os.path.join(self.dir, "tries")).read(), "run a.test.ts\n")

    def test_the_root_is_known_before_the_first_look(self):
        p = subprocess.Popen(["sleep", "66"])
        self.kids.append(p)
        self.assertEqual(h.Tree(p.pid).living(), [p.pid])

    def test_a_stop_works_when_ps_hangs(self):
        p = subprocess.Popen(["sleep", "65"])
        self.kids.append(p)
        t = h.Tree(p.pid)
        t.look(h.processes())
        real = h.processes
        try:
            h.processes = lambda timeout=20: (_ for _ in ()).throw(subprocess.TimeoutExpired("ps", timeout))
            t.kill(3)
        finally:
            h.processes = real
        self.assertEqual(p.wait(5), -signal.SIGTERM)

    def test_a_broken_state_file_heals(self):
        a = self.start("sleep", "12")
        self.until(self.running)
        def broken():  # a look of the run may write its good state over it first
            self.file("state.json", "{broken")
            time.sleep(0.5)
            return os.path.exists(os.path.join(self.dir, "state.json.bad"))
        self.until(broken, 5)
        self.until(self.running)
        self.assertEqual(a.wait(20), 0)
        self.assertTrue(os.path.exists(os.path.join(self.dir, "state.json.bad")))

    def test_an_error_in_the_queue_gives_the_answer_of_the_rules(self):
        """The state cannot be written at all: slot_free() of the rules decides, runs still go, two at once."""
        with open(self.rules, "a") as f:
            f.write(f"""
import fcntl
def slot_free():
    with open({os.path.join(self.dir, 'n')!r}, 'a+') as s:  # counts and takes the place in one step
        fcntl.flock(s, fcntl.LOCK_EX)
        s.seek(0)
        t = s.read()
        if t.count('s') - t.count('e') >= 2:
            return False, 'two are on'
        s.write('s\\n')
        return True, ''
""")
        bad, ps = self.file("not-a-folder", ""), []
        for _ in range(4):
            ps.append(self.start("sh", "-c", "sleep 5; echo e >> n", RAMQUEUE_DIR=bad))
            time.sleep(1.5)
        errs = [p.communicate(timeout=120)[1] for p in ps]
        self.assertEqual([p.returncode for p in ps], [0] * 4)
        self.assertTrue(all("the simple limit of 2 runs holds" in e for e in errs), errs)
        on = most = 0
        for line in open(os.path.join(self.dir, "n")):
            on += 1 if line == "s\n" else -1
            most = max(most, on)
        self.assertEqual(most, 2)

    def test_without_the_rules_nobody_is_held(self):
        self.assertEqual(self.start("true", RAMQUEUE_RULES="/no/such/rules.py").wait(60), 0)

    def test_mine_from_the_command_line(self):
        self.file("mode", "on")
        self.file("state.json", json.dumps({k: v for k, v in h.fresh_state().items() if k != "mine"}))  # written by an older copy
        self.assertEqual(self.start("nan", how=("mine",)).wait(30), 64)
        self.assertEqual(self.start("481", how=("mine",)).wait(30), 64)
        on = self.start("sh", "-c", "sleep 8; exit 3")
        self.until(self.running)
        self.assertIn("nothing heavy starts until", self.start("5", how=("mine",)).communicate(timeout=30)[0])
        p, alone = self.start("sleep", "0"), self.start("sleep", "0.1", how=("run", "--alone", "--"))
        self.until(lambda: {"sleep 0", "sleep …"} <= set(self.state()))
        self.assertEqual(on.wait(30), 3)  # what was on has gone to its end
        time.sleep(3)
        self.assertEqual((self.running(), p.poll(), alone.poll()), ([], None, None))  # nothing is on and the Mac is free, still they wait
        self.assertIn("start again", self.start("0", how=("mine",)).communicate(timeout=30)[0])
        for q in (p, alone):
            err = q.communicate(timeout=30)[1]
            self.assertEqual(q.returncode, 0)
            self.assertIn("the person has the Mac", err)
            self.assertNotIn("the queue failed", err)

    def test_the_hook_waits_is_refused_and_keeps_its_place(self):
        with open(self.rules, "w") as f:
            f.write(f"exec(open({h.RULES!r}).read())\nWAIT_S = 3\nholds_slot = lambda comm, args, *a: comm.endswith('node') and 'placeholder' in args\n")
        lock = open(os.path.join(self.dir, "watch.lock"), "a")
        h.fcntl.flock(lock, h.fcntl.LOCK_EX)
        self.file("mode", "on")
        env = {**os.environ, "RAMQUEUE_DIR": self.dir, "RAMQUEUE_RULES": self.rules, "RAMQUEUE_MEASURE": os.path.join(self.dir, "machine.json")}
        ask = lambda cwd, cmd: subprocess.run([sys.executable, TOOL, "hook"], input=json.dumps({"tool_input": {"command": cmd}, "cwd": cwd}), env=env, capture_output=True, text=True).stdout
        full = lambda: json.load(open(os.path.join(self.dir, "state.json")))["runs"]
        self.set(avail=1)
        self.others(2)
        said = json.loads(ask("/usr", "npx jest"))["hookSpecificOutput"]
        self.assertEqual(said["permissionDecision"], "deny")
        self.assertIn("place 1 of 1 (normal): needs 2.0 GB, 0.0 free", said["permissionDecisionReason"])
        first = next(e for e in full() if e["state"] == "waiting")["asked"]
        self.assertEqual(sum(e["state"] == "outside" for e in full()), 2)
        self.assertIn("deny", ask("/bin", "npx jest"))
        self.set(avail=20)
        self.assertNotIn("deny", ask("/usr", "npx jest --silent"))  # the same folder and kind: its old place, and now there is room
        got = [e for e in full() if e["state"] == "granted"]
        self.assertEqual([(e["cwd"], e["asked"]) for e in got], [("/usr", first)])
        # the person keeps the Mac: refused although there is room, and the place outlives that too
        self.start("20", how=("mine",)).wait(30)
        said = json.loads(ask("/opt", "npx jest"))["hookSpecificOutput"]
        self.assertEqual(said["permissionDecision"], "deny")
        self.assertIn("the person has the Mac for 20 min more", said["permissionDecisionReason"])
        first = next(e for e in full() if e["cwd"] == "/opt")["asked"]
        self.start("0", how=("mine",)).wait(30)
        self.assertNotIn("deny", ask("/opt", "npx jest"))
        self.assertEqual([e["asked"] for e in full() if e["cwd"] == "/opt" and e["state"] == "granted"], [first])
        lock.close()

    def test_the_hook_holds_a_run_also_when_no_recorder_can_start(self):
        with open(self.rules, "w") as f:
            f.write(f"exec(open({h.RULES!r}).read())\nWAIT_S = 1\nholds_slot = lambda comm, args, *a: comm.endswith('node') and 'placeholder' in args\n")
        self.file("mode", "on")
        os.mkdir(os.path.join(self.dir, "watch.lock"))  # its lock cannot be opened
        self.set(avail=1)
        self.others(2)
        env = {**os.environ, "RAMQUEUE_DIR": self.dir, "RAMQUEUE_RULES": self.rules, "RAMQUEUE_MEASURE": os.path.join(self.dir, "machine.json")}
        r = subprocess.run([sys.executable, TOOL, "hook"], input=json.dumps({"tool_input": {"command": "npx jest"}, "cwd": "/usr"}), env=env, capture_output=True, text=True)
        self.assertIn('"deny"', r.stdout, r.stderr)

    def test_the_command_keeps_its_own_language(self):  # only our own readers are asked in English
        self.assertEqual(self.start("sh", "-c", 'echo "$LC_ALL"', LC_ALL="uk_UA.UTF-8").communicate(timeout=30)[0], "uk_UA.UTF-8\n")

    def test_what_the_rules_stop_counting_the_queue_stops_counting(self):  # a run that hangs at 0% CPU, for hours
        self.set(avail=1)
        self.others(2)
        p = self.start("sh", "-c", "exit 0", "vitest", "run")
        self.until(lambda: self.state() and all(e["state"] == "waiting" for e in self.state().values()))
        time.sleep(3)
        self.assertIsNone(p.poll())
        self.file("hung", "")  # after 20 minutes the rules say: not running
        self.assertEqual(p.wait(20), 0)

    def test_a_run_takes_only_the_place_of_its_own_line(self):
        """ramqueue.py run typed in a session: the hook has waited for the same line already. Nobody else's place is touched."""
        me, vitest = os.getpid(), "node scripts/with-db.mjs run -- pnpm exec vitest run --project int"
        ask = lambda cmd, cwd: h.request(cmd, cwd, {}, me)
        for hook_cwd, hook_cmd, taken in ((HERE, f"python3 {TOOL} run -- {vitest}", True), (HERE, f"cd . && python3 {TOOL} run -- {vitest} > a.log 2>&1; echo done", True),
                                          (HERE, f"python3 {TOOL} run -- {vitest} | tail", True), (os.path.dirname(HERE), f"python3 {TOOL} run -- {vitest}", False), (HERE, vitest, False),
                                          (os.path.dirname(HERE), vitest, False), (HERE, f"python3 {TOOL} run -- {vitest} --shard 1/2", False), (HERE, f"python3 {TOOL} run -- {vitest} 's3cret'", False)):
            st = h.fresh_state()
            h.enter(st, ask(hook_cmd, hook_cwd), 100)
            st["runs"][0].update(state="granted", started=500)
            run = ask(vitest, HERE)
            h.enter(st, run, 510, run=True)
            self.assertEqual(([e["state"] for e in st["runs"]], run["asked"]), (["waiting"], 100) if taken else (["granted", "waiting"], 510), hook_cmd)
            self.assertNotIn("s3cret", json.dumps(st))
        st = h.fresh_state()  # the hook sees the line as it was typed, the run as rules.py has capped it
        h.enter(st, ask(f"python3 {TOOL} run -- npx jest 2>&1 | tail", HERE), 100)
        st["runs"][0].update(state="granted", started=500)
        run = ask("npx jest --maxWorkers=4", HERE)
        h.enter(st, run, 510, run=True)
        self.assertEqual((len(st["runs"]), run["asked"]), (1, 100))

    def test_a_run_hangs_after_twenty_minutes_in_a_row_without_the_processor(self):
        """Its owner counts them, look by look, over the whole tree. A step that ends, a new process, a night asleep: none of them is a hang."""
        clock, cpu, t = [1000.0], {50: 0.0, 51: 5.0}, None
        with mock.patch.object(h, "usage", lambda pid: (1, 0.1, cpu[pid]) if pid in cpu else None), mock.patch.object(h.time, "time", lambda: clock[0]):
            def look(seconds, step=2):
                for _ in range(int(seconds / step)):
                    clock[0] += step
                    t.look({p: (50 if p > 50 else 1, "", 0.0, "node", "node") for p in cpu})
                return t.idle >= h.HUNG_S
            t = h.Tree(50)
            self.assertFalse(look(19 * 60))
            cpu[51] += 0.5  # some work, once
            self.assertFalse(look(2))
            self.assertFalse(look(19 * 60))
            del cpu[51]
            cpu[52] = 0.1  # one step ends, the next begins with less time than the first had
            self.assertFalse(look(2))
            self.assertFalse(look(19 * 60))
            clock[0] += 8 * 3600  # the Mac was asleep
            self.assertFalse(look(2))
            self.assertTrue(look(2 * 60))
            cpu[52] += 1
            self.assertFalse(look(2))

    def test_the_others_only_read_what_the_owner_wrote(self):  # between two steps of a run older than 20 minutes
        run = {"id": "r", "state": "running", "pid": 1, "started": 0, "project": "p", "tree": [[51, 1]], "idle": 2}
        st = {**h.fresh_state(), "runs": [run]}
        with mock.patch.object(h, "heavy_roots", lambda *a: []):
            see(st, {50: (1, "", 0.0, "sh", "sh")}, mock.Mock(STALE_S=1200), 90 * 60)
            self.assertEqual(len(h.running_now(st)), 1)
            run["idle"] = h.HUNG_S
            self.assertEqual(h.running_now(st), [])
        self.set()
        p = self.start("sleep", "8")
        self.until(lambda: any(e.get("idle", 0) > 0 for e in self.state().values()))
        self.assertEqual(p.wait(30), 0)

    def test_a_run_seen_in_ps_takes_no_place_of_another_folder(self):
        me = os.getpid()
        granted = lambda i, cwd: {"id": i, "state": "granted", "project": "p", "cwd": cwd, "kind": "unit", "pid": 1, "started": 90}
        for cwd, left in (("/w/1/admin", ["y"]), ("/w/10", ["x", "y"]), ("/w/3", ["x", "y"])):
            st = {**h.fresh_state(), "runs": [granted("x", "/w/1"), granted("y", "/w/2")]}
            new = lambda *a: {"id": "new", "pid": me, "born": h.usage(me)[0], "cwd": cwd, "project": "p", "kind": "unit", "mem": 0, "cpu": 0}
            with mock.patch.object(h, "heavy_roots", lambda *a: [me]), mock.patch.object(h, "typed", lambda pid, procs: pid), mock.patch.object(h, "request", new), mock.patch.object(h, "cwd_of", lambda pid: cwd):
                see(st, h.processes(), mock.Mock(age_s=lambda t: 5, STALE_S=1200), 100)
            self.assertEqual([e["id"] for e in st["runs"]], left + ["new"], cwd)

    def test_only_a_ramqueue_run_itself_is_ours(self):  # a shell whose line names it is not
        node = lambda ppid, args: (ppid, "00:05", 50.0, "/usr/bin/node", args)
        procs = {10: (1, "00:05", 0.0, "/bin/zsh", "/bin/zsh -c python3 /x/ramqueue.py run -- bash check.sh; pnpm exec vitest run"), 11: node(10, "node /x/vitest.mjs run"),
                 20: (1, "00:05", 0.0, "/x/Python", "/x/Python /x/ramqueue.py run -- pnpm exec vitest run"), 21: node(20, "node /x/vitest.mjs run")}
        rules = mock.Mock(age_s=lambda t: 5, holds_slot=lambda comm, args, *a: comm.endswith("node") and "vitest" in args)
        self.assertEqual(h.heavy_roots(procs, rules), [11])
        self.assertCountEqual(h.heavy_roots(procs, rules, every=True), [11, 21])  # when the queue fails, all count

    def test_nohup_still_protects_a_run(self):
        self.gate_hup = signal.signal(signal.SIGHUP, signal.SIG_IGN)  # what nohup hands on
        try:
            p = self.start("sh", "-c", "sleep 4; exit 3")
        finally:
            signal.signal(signal.SIGHUP, self.gate_hup)
        self.until(self.running)
        p.send_signal(signal.SIGHUP)
        self.assertEqual(p.wait(30), 3)

    def test_a_run_inside_a_run_does_not_wait_for_itself(self):
        self.set(avail=0.1)
        self.assertEqual(self.start(sys.executable, TOOL, "run", "--", "true").wait(30), 0)


if __name__ == "__main__":
    unittest.main(warnings="ignore")
