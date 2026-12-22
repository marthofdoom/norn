"""The live tuner's user side (src/norn_tune.py): the statistics on simulated games with a known truth, the choice of
candidates, the thread sampler, and whole sessions in a fake world (fake clock, sysfs, cgroup and root helper). No
process is started that looks like a game, and nothing of this PC's Steam, settings or cgroups is read."""
import builtins
import json
import math
import os
import random
import tempfile
import threading
import unittest

import _path
import norn_common as gp
import norn_layout as nl
import norn_tune as nt
import tune_sim
from test_watcher import watch

GOOD = {"d": {"fps": 60, "low1": 40, "jitter": .1, "stutters": 3, "load": 3},
        "c": {"fps": 60, "low1": 48, "jitter": .1, "stutters": 1, "load": 3}, "s": 1}
SAME = {"d": GOOD["d"], "c": GOOD["d"], "s": 1}


def pair(low=1.0, s=1):
    return {"d": GOOD["d"], "c": dict(GOOD["d"], low1=40 * low), "s": s}


LAUNCH = [(90, 555, "python3", True)]


def stat_line(pid, comm, start):
    return "%d (%s) S %s %d\n" % (pid, comm, " ".join(["1"] * 18), start)


def put(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def fake_sys(root, cores=4, smt=2, groups=1):
    base = root + "/devices/system/cpu"
    n = cores * smt
    put(base + "/online", "0-%d\n" % (n - 1))
    per = cores // groups
    for c in range(n):
        core = c % cores
        put("%s/cpu%d/topology/thread_siblings_list" % (base, c), ",".join(str(core + i * cores) for i in range(smt)))
        g = core // per
        members = [x + i * cores for i in range(smt) for x in range(g * per, (g + 1) * per)]
        put("%s/cpu%d/cache/index0/level" % (base, c), "3")
        put("%s/cpu%d/cache/index0/size" % (base, c), "32768K")
        put("%s/cpu%d/cache/index0/shared_cpu_list" % (base, c), ",".join(map(str, sorted(members))))


# (name, verdict for a candidate with better lows, (default, candidate) stutters of pair i)
STUTTERS = (
    ("the same 1 per block", "kept", lambda i: (1, 1)),
    ("20, and one more in half the blocks", "kept", lambda i: (20, 20 + i % 2)),
    ("0, but 10 in every 5th candidate block", "rejected", lambda i: (0, 10 if i % 5 == 4 else 0)),
    ("1, but 30 more in every 6th", "rejected", lambda i: (1, 31 if i % 6 == 5 else 1)),
    ("bursts alike in both arms", "kept", lambda i: (31 if i % 6 == 2 else 1, 31 if i % 6 == 5 else 1)),
)


class Statistics(unittest.TestCase):
    def test_the_signed_rank_test_is_exact(self):
        self.assertEqual(nt.signed_rank_p([1, 2, 3, 4, 5]), 1 / 32)
        self.assertEqual(nt.signed_rank_p([-1, -2, -3]), 1.0)
        self.assertEqual(nt.signed_rank_p([0, 0]), 1.0)
        self.assertEqual(nt.signed_rank_p([1, 1, -1]), 0.5)                  # ties share a rank
        # enumerated by hand: ranks 1..4 with the smallest negative: sum 9 reached by {234}{1234}
        self.assertEqual(nt.signed_rank_p([-1, 2, 3, 4]), 2 / 16)

    def test_nothing_is_kept_before_the_fixed_number_of_pairs(self):
        for n in range(nt.PAIRS):
            self.assertIsNone(nt.judge([GOOD] * n)[0], n)
        self.assertEqual(nt.judge([GOOD] * nt.PAIRS)[0], "kept")
        slower = dict(GOOD, c=dict(GOOD["c"], fps=55))
        self.assertEqual(nt.judge([slower] * nt.PAIRS), ("rejected", "average frame rate -8 %"))
        self.assertEqual(nt.judge([SAME] * nt.PAIRS), ("rejected", "no clear improvement"))
        worse = dict(GOOD, d=GOOD["c"], c=GOOD["d"])
        self.assertEqual(nt.judge([worse] * 6)[0], "rejected")               # early rejection is allowed
        self.assertEqual(nt.judge([GOOD] * 2, nt.STRIKES)[0], "rejected")

    def test_clearly_more_stutters_hold_a_better_layout_back_but_chance_does_not(self):
        def rows(extra):
            return [dict(GOOD, c=dict(GOOD["c"], stutters=3 + e)) for e in extra]
        self.assertEqual(nt.judge(rows([3] * 12 + [0] * 6)), ("rejected", "better in one measure, worse in another"))
        self.assertEqual(nt.judge(rows([2, -1, 1, -2, 1, -1] * 3 ))[0], "kept")
        self.assertEqual(nt.judge(rows([3] * 7 + [-2] * 11))[0], "kept")

    def test_the_reviewers_stutter_patterns(self):
        def verdict(pattern, n):
            rows = []
            for i in range(n):
                a, b = pattern(i)
                rows.append(dict(GOOD, d=dict(GOOD["d"], stutters=a), c=dict(GOOD["c"], stutters=b)))
            return nt.judge(rows)[0]
        for name, want, pattern in STUTTERS:
            for n in (nt.PAIRS, nt.PAIRS_MAX):
                self.assertEqual(verdict(pattern, n), want, (name, n))

    def test_an_unclear_first_look_goes_on_to_the_second(self):
        maybe = [pair(1.2)] * 11 + [pair(0.8)] * 7           # a median gain of 20 %, but much against it
        self.assertEqual(nt.judge(maybe), (None, ""))
        for n in range(nt.PAIRS + 1, nt.PAIRS_MAX):
            self.assertIsNone(nt.judge((maybe * 2)[:n])[0], n)
        self.assertEqual(nt.judge(maybe * 2)[0], "rejected")
        self.assertEqual(nt.judge(maybe + [pair(1.3)] * 18)[0], "kept")
        small = [pair(1.01)] * 11 + [pair(0.99)] * 7         # under 2 %: given up at the first look
        self.assertEqual(nt.judge(small), ("rejected", "no clear improvement"))

    def test_the_level_is_shared_by_the_candidates_chosen_and_the_two_looks(self):
        # the first few of 18 differences against: the level is 0.02 / (6 x candidates)
        def rows(against):
            return [pair(1 / (1.2 + i / 1000) if i < against else 1.2 + i / 1000) for i in range(18)]
        for against in range(2, 9):
            p = nt.signed_rank_p(nt.differences(rows(against))[0])
            for k in (1, 2, 3):
                self.assertEqual(nt.judge(rows(against), 0, k)[0], "kept" if p < 0.02 / (6 * k) else None, (against, k))
        levels = [nt.signed_rank_p(nt.differences(rows(a))[0]) for a in range(2, 9)]
        self.assertTrue(any(0.02 / 18 <= p < 0.02 / 6 for p in levels))       # a case the candidates decide

    def test_a_trial_cut_short_counts_as_the_worst_in_every_measure(self):
        aborted = {"abort": 1, "s": 1}
        low, jit, stu = nt.differences([GOOD, aborted])
        self.assertTrue(low[1] < -1e6 and jit[1] < -1e6 and stu[1] < -1e6)
        got = nt.compare([GOOD] * 5 + [aborted])
        self.assertEqual((got["pairs"], got["aborted"], got["stutters_candidate"]), (6, 1, 5))
        self.assertEqual(got["p"][0], nt.signed_rank_p([1] * 5 + [-9]))
        self.assertEqual(nt.judge([GOOD] * 12 + [aborted] * 6)[0], None)          # it would be kept without them

    def test_blocks_with_pauses_or_few_frames_are_not_used(self):
        frames = [1 / 60] * 600
        self.assertIsNotNone(nt.block_metrics(frames, 10.0))
        self.assertIsNone(nt.block_metrics(frames, 20.0))                    # half of it was a loading screen
        self.assertIsNone(nt.block_metrics(frames[:200], 3.4))
        m = nt.block_metrics([1 / 60] * 600 + [0.1], 10.1)
        self.assertEqual((round(m["fps"], 1), m["stutters"]), (59.5, 1))
        a = dict(m, fps=60, load=2.0)
        self.assertFalse(nt.pair_ok(a, dict(a, fps=40)))
        self.assertFalse(nt.pair_ok(dict(a, fps=40), a))                     # the same either way round
        self.assertFalse(nt.pair_ok(a, dict(a, load=4.0)))
        self.assertTrue(nt.pair_ok(a, dict(a, load=2.5, fps=55)))

    def test_a_frame_limit_is_recognised(self):
        rng = random.Random(1)
        for cap in (30, 40, 60, 90):
            w = [tune_sim.block(rng, 0.3, cap=cap) for _ in range(3)]
            self.assertEqual(nt.cap_of(w), cap)
        self.assertIsNone(nt.cap_of([tune_sim.block(rng, 1.0) for _ in range(3)]))
        self.assertIsNone(nt.cap_of(w[:2]))


class Simulations(unittest.TestCase):
    """Fixed seeds. The full table: python3 tests/tune_sim.py 500."""

    @classmethod
    def setUpClass(cls):
        cls.fps = tune_sim.FPS
        tune_sim.FPS = 20.0

    @classmethod
    def tearDownClass(cls):
        tune_sim.FPS = cls.fps

    def test_false_changes_stay_under_two_percent(self):
        kept = total = 0
        for name, runs in (("equal", 60), ("noisy", 30), ("drifting", 30), ("loading", 20), ("equal, dips 20 %", 30)):
            kept += tune_sim.rate(name, runs)[0] * runs
            total += runs
        kept += tune_sim.rate("equal", 20, tried=3, of=3)[0] * 20
        self.assertLessEqual(kept / (total + 20), 0.02)

    def test_worse_is_never_kept_and_clearly_better_is_found(self):
        self.assertEqual(tune_sim.rate("15 % worse lows", 30)[0], 0.0)
        self.assertGreaterEqual(tune_sim.rate("25 % better lows", 30)[0], 0.6)


def thread_data(**kw):
    return dict({"busy_p90": 3, "used_p90": 2.5, "shared": 0.3, "on_background": 0.2}, **kw)


class Choice(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def topo(self, **kw):
        fake_sys(self.tmp.name, **kw)
        return nl.topology(self.tmp.name)

    def test_candidates_follow_the_cpu_and_the_threads(self):
        online, cores = self.topo(cores=8, groups=2)
        got = nt.choose(thread_data(), online, cores, {0, 1, 8, 9})
        self.assertEqual([(c["layout"], c["status"]) for c in got], [("cores", "pending"), ("nobg", "pending"), ("l3", "pending")])
        self.assertEqual(got[0]["cpus"], list(range(8)))
        self.assertEqual(got[2]["cpus"], [4, 5, 6, 7, 12, 13, 14, 15])       # the group without the first cores
        got = nt.choose(thread_data(busy_p90=20, used_p90=7.5, shared=0.0, on_background=0.0), online, cores, None)
        self.assertEqual([c["layout"] for c in got], ["cores", "l3"])
        self.assertTrue(all(c["status"] == "dropped" for c in got))

    def test_a_deck_has_one_candidate_and_12_busy_threads_rule_it_out(self):
        online, cores = self.topo(cores=4)
        self.assertEqual([c["layout"] for c in nt.choose(thread_data(), online, cores, None)], ["cores"])
        (c,) = nt.choose(thread_data(busy_p90=12, used_p90=3.9), online, cores, None)
        self.assertEqual(c["status"], "dropped")
        self.assertIn("12 threads busy", c["reason"])

    def test_no_layout_below_four_cpus_and_none_without_smt(self):
        online, cores = self.topo(cores=2)
        self.assertEqual(nt.choose(thread_data(), online, cores, None), [])
        with tempfile.TemporaryDirectory() as t:
            fake_sys(t, cores=8, smt=1)
            self.assertEqual(nt.choose(thread_data(), *nl.topology(t), None), [])


class SamplerTest(unittest.TestCase):
    def test_busy_threads_are_read_from_proc(self):
        stop = threading.Event()

        def spin():
            while not stop.is_set():
                pass

        t = threading.Thread(target=spin)
        t.start()
        try:
            clock = [0.0]
            s = nt.Sampler(clock=lambda: clock[0])
            self.assertIsNone(s.sample([os.getpid()], []))
            end = os.times()[0] + 0.3
            while os.times()[0] < end:
                stop.wait(0.05)
            clock[0] = 0.5
            got = s.sample([os.getpid(), 2 ** 30], [])
        finally:
            stop.set()
            t.join()
        self.assertGreaterEqual(got["threads"], 2)
        self.assertTrue(got["busy"])
        self.assertEqual(got["busy"][0][2], os.getpid())
        data = nt.summary([got])
        self.assertEqual(data["threads"], got["threads"])
        self.assertGreater(data["used"], 0.2)


class FakeSampler:
    def __init__(self):
        self.busy = 3
        self.calls = 0

    def sample(self, pids, cores, background=None):
        self.calls += 1
        busy = [("GameThread", 0.9, 100, 100, 0)] + [("Worker%d" % i, 0.5, 100, 101 + i, 4) for i in range(self.busy - 1)]
        return {"used": 2.5, "busy": busy, "threads": 60, "wait": 0.1, "shared": 0.3, "moved": 0.2, "other": 0.4,
                "on_background": 0.0, "mhz": 3400}


class World(unittest.TestCase):
    """A 4 core 8 thread machine, one game, and a stand-in for root/norn that sets the game's effective CPUs from the
    request file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = self.tmp.name
        fake_sys(t + "/sys")
        os.makedirs(t + "/group")
        put(t + "/proc/cpuinfo", "model name\t: Fake CPU\n")
        put(t + "/proc/90/stat", stat_line(90, "python3", 555))
        self.request = t + "/run/tune-request"
        self.saved = (gp.steam_libraries, gp.steam_roots)
        gp.steam_libraries = gp.steam_roots = lambda home=None: []
        env = {"NORN_LAUNCH_CONFIG": t + "/launch.json", "NORN_BACKGROUND_CPUSET": t + "/none"}
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        self.addCleanup(self.restore_env, old)
        self.clock, self.rng = 1000.0, random.Random(3)
        self.how, self.works, self.sessions = "auto", True, 0
        self.other = None           # a restriction someone else set
        self.delay, self.since = 0, None    # seconds until a requested layout is in force
        self.asked = []             # seconds into the session at which a layout was requested
        self.sampler = FakeSampler()

    def restore_env(self, old):
        gp.steam_libraries, gp.steam_roots = self.saved
        for k, v in old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def tuner(self):
        return nt.Tuner(now=lambda: self.clock, rng=random.Random(self.sessions), proc=self.tmp.name + "/proc",
                        sys_root=self.tmp.name + "/sys", directory=self.tmp.name + "/state", request=self.request,
                        settings=lambda: self.how, sampler=self.sampler)

    def layout(self):
        try:
            with open(self.request) as f:
                return f.read().split()[0]
        except FileNotFoundError:
            return None

    def play(self, seconds, effect=1.6, cap=None, loading=False, frames=True, tuner=None, speed=1.0, cap_after=None):
        """One session; effect: how slow the hitches are while the layout "cores" is in force (1.6 by default), speed:
        what all its frame times are multiplied by then."""
        self.sessions += 1
        tuner = tuner or self.tuner()
        games = {(50, self.sessions): ("20", [100], self.tmp.name + "/group", 100, ["game"], LAUNCH)}
        start, t = self.clock, self.clock
        tuner.tick(games)
        lag = None
        while self.clock < start + seconds:
            layout = self.layout()
            if layout and self.delay:
                self.since = self.clock if self.since is None else self.since
                layout = layout if self.clock - self.since >= self.delay else None
            put(self.tmp.name + "/group/cpuset.cpus.effective",
                "0-3\n" if layout == "cores" and self.works else "0-7\n")
            # the process's own affinity follows the cgroup, one tick late as with the real helper
            put(self.tmp.name + "/proc/100/status", "Cpus_allowed_list:\t%s\n" % (self.other or
                                                    ("0-3" if lag == "cores" and self.works else "0-7")))
            lag = layout
            if layout:
                self.asked.append(self.clock - start)
            hitch = effect if layout == "cores" else 1.6
            self.clock += 3
            while frames and t < self.clock:
                limit = cap or (60 if cap_after and t - start > cap_after else None)
                if limit:
                    dt = 1 / limit
                else:
                    dt = math.exp(self.rng.gauss(0, 0.08)) / 60
                    if layout == "cores":
                        dt *= speed
                    if self.rng.random() < 0.03:
                        dt *= hitch
                if loading and int(t / 7) % 3 == 0:
                    dt = 2.0
                t += dt
                if dt < 1:
                    tuner.frames((50, self.sessions), "w", t * 1e6, dt)
            t = max(t, self.clock)
            tuner.tick(games)
        return tuner

    def record(self):
        return nt.load_record("steam-20", self.tmp.name + "/state")

    def finish(self, tuner):
        tuner.tick({})
        self.assertIsNone(self.layout())


class Sessions(World):
    def test_a_better_layout_is_kept_after_at_least_three_sessions(self):
        for i in range(5):
            t = self.play(1500, effect=1.2)
            self.finish(t)
            done = nt.verdict(self.record())[1]
            if done == "cores":
                break
        self.assertEqual(done, "cores")
        self.assertGreaterEqual(self.sessions, 3)
        self.assertGreaterEqual(min(self.asked), nt.WARMUP)
        d = nt.details(self.record(), nl.topology(self.tmp.name + "/sys")[1])
        self.assertEqual((d["candidates"][0]["pairs"], d["candidates"][0]["sessions"] >= 3, d["next_launch"]),
                         (nt.PAIRS, True, "physical"))
        text = nt.report(d)
        for word in ("60", "GameThread", "kept", "likely", "--cores physical"):
            self.assertIn(word, text)
        del self.asked[:]                                   # and from then on it is simply used
        t = self.play(600)
        self.assertEqual(self.layout(), "cores")
        self.assertGreaterEqual(min(self.asked), nt.WARMUP)
        t.shutdown()
        self.assertIsNone(self.layout())

    def test_the_candidate_has_a_small_part_of_the_time(self):
        self.finish(self.play(1500))
        self.assertLess(len(self.asked) * 3 / 1500, 0.2)
        self.assertGreaterEqual(len(self.record()["candidates"][0]["pairs"]), 4)

    def test_a_worse_layout_is_given_up_quickly(self):
        self.finish(self.play(1500, effect=2.6))
        c = self.record()["candidates"][0]
        self.assertEqual(c["status"], "rejected")
        self.assertLess(len(c["pairs"]), 8)
        del self.asked[:]
        self.finish(self.play(900, effect=2.6))
        self.assertEqual(self.asked, [])

    def test_watch_mode_and_a_layout_of_the_users_change_nothing(self):
        self.how = "watch"
        t = self.play(900)
        self.assertIn("would try: one thread per physical core", t.state)
        self.finish(t)
        self.how = "auto"
        put(self.tmp.name + "/launch.json", json.dumps({"games": {"20": {"layout": "all"}}}))
        t = self.play(900)
        self.assertIn("chose a core layout yourself", t.state)
        self.assertEqual(self.asked, [])
        self.how = "off"
        self.finish(self.play(600))
        self.assertEqual(self.asked, [])

    def test_a_restriction_set_by_someone_else_ends_it(self):
        self.other = "0,1"
        t = self.play(900)
        self.assertIn("something else already limits", t.state)
        self.assertEqual(self.asked, [])
        self.finish(t)
        self.other = None
        self.finish(self.play(900))
        self.assertTrue(self.asked)
        self.other, self.asked = "0,1", []
        self.finish(self.play(900))                         # also in a later session, with the choice already made
        self.assertEqual(self.asked, [])

    def trials(self):
        """How often the candidate was begun."""
        return sum(1 for i, t in enumerate(self.asked) if not i or t - self.asked[i - 1] > 4)

    def known(self, *candidates):
        """A record with these candidates already chosen, as of an earlier session."""
        context = nt.context("20", ["game"], self.tmp.name + "/proc", self.tmp.name + "/sys")
        nt.save_record("steam-20", {"v": 1, "key": "steam-20", "appid": "20", "name": "G", "context": context,
                                    "candidates": [dict({"reason": "", "strikes": 0, "pairs": [], "of": len(candidates),
                                                         "cpus": [0], "status": "pending"}, **c)
                                                   for c in candidates]}, self.tmp.name + "/state")

    def test_a_collapsing_candidate_leaves_its_trials_in_the_record(self):
        self.finish(self.play(1500, speed=2.0))
        c = self.record()["candidates"][0]
        self.assertEqual(c["status"], "rejected")
        self.assertTrue(any(p.get("abort") for p in c["pairs"]))
        self.assertIn("cut short", nt.report(nt.details(self.record())))

    def test_a_session_starts_no_more_than_ten_pairs(self):
        self.known({"layout": "cores"})
        self.finish(self.play(3600, speed=0.6))             # much faster: another scene, so every pair is thrown away
        self.assertEqual(len(self.record()["candidates"][0]["pairs"]), 0)
        self.assertEqual(self.trials(), nt.ATTEMPTS_SESSION)

    def test_two_pairs_at_a_frame_limit_end_the_sessions_trials(self):
        self.known({"layout": "cores"})
        self.finish(self.play(1800, cap=60))
        self.assertEqual(self.trials(), 2)

    def test_threads_are_looked_at_only_while_frames_arrive_and_something_is_open(self):
        self.finish(self.play(600, frames=False))
        self.assertEqual(self.sampler.calls, 0)
        self.how = "watch"
        self.finish(self.play(900))
        calls = self.sampler.calls
        self.assertTrue(calls)
        self.finish(self.play(900))
        self.assertEqual(self.sampler.calls, calls)

    def test_wine_cpu_topology_in_the_environment_is_the_users_choice(self):
        put(self.tmp.name + "/proc/90/environ", "HOME=/x\0WINE_CPU_TOPOLOGY=4:0,1,2,3\0SECRET=hunter2\0")
        t = self.play(900)
        self.assertIn("WINE_CPU_TOPOLOGY is set", t.state)
        self.assertEqual(self.asked, [])
        self.finish(t)
        self.assertNotIn("hunter2", json.dumps(self.record()))

    def test_only_the_launch_processes_environment_is_ever_opened(self):
        # the game's own pid (100) has the variable: it must not even be looked at
        put(self.tmp.name + "/proc/100/environ", "WINE_CPU_TOPOLOGY=4:0,1,2,3\0")
        put(self.tmp.name + "/proc/90/environ", "HOME=/x\0")
        opened, real = [], builtins.open

        def spy(path, *a, **k):
            if str(path).endswith(("/environ", "/mem", "/maps")) or "/map_files" in str(path):
                opened.append(str(path))
            return real(path, *a, **k)
        builtins.open = spy
        try:
            self.finish(self.play(900))
        finally:
            builtins.open = real
        self.assertEqual(opened, [self.tmp.name + "/proc/90/environ"])
        self.assertTrue(self.asked)                 # nothing found: trials as before

    def test_launch_processes_are_the_proton_script_else_the_reaper(self):
        def p(pid, ppid, *argv):
            x = gp.Proc()
            x.pid, x.ppid, x.argv, x.comm, x.start = pid, ppid, list(argv), os.path.basename(argv[0])[:15], pid * 10
            return x
        reaper = p(1, 0, "/s/reaper", "SteamLaunch", "AppId=620", "--", "/c/proton", "waitforexitandrun", "g.exe")
        wrapper = p(2, 1, "/s/steam-launch-wrapper", "--", "/c/proton", "waitforexitandrun", "g.exe")
        script = p(3, 2, "python3", "/c/proton", "waitforexitandrun", "g.exe")
        wine = [p(4, 3, "/c/files/bin/wineserver"), p(5, 3, "/c/files/bin/wine-preloader", "g.exe"),
                p(6, 3, "Z:\\g\\g.exe"), p(7, 6, "C:\\windows\\system32\\services.exe")]
        procs = {x.pid: x for x in [reaper, wrapper, script] + wine}
        self.assertEqual(nt.launch_processes(procs, 1), [(3, 30, "python3", True)])
        procs = {1: reaper, 2: wrapper, 8: p(8, 2, "/g/game")}
        self.assertEqual(nt.launch_processes(procs, 1), [(1, 10, "reaper", False)])

    def test_a_process_number_that_was_reused_is_not_opened(self):
        put(self.tmp.name + "/proc/90/environ", "WINE_CPU_TOPOLOGY=4:0,1,2,3\0")
        for comm, start in (("python3", 556), ("g.exe", 555)):
            put(self.tmp.name + "/proc/90/stat", stat_line(90, comm, start))
            t = self.tuner()
            t.game = nt.Game(1, "20", 100, 0)
            self.assertEqual(t.environment(LAUNCH), "", (comm, start))
            self.assertEqual(t.game.looked, set())
        put(self.tmp.name + "/proc/90/stat", stat_line(90, "python3", 555))
        self.assertIn("WINE_CPU_TOPOLOGY", t.environment(LAUNCH))

    def test_an_unreadable_start_script_environment_stops_trials_and_is_said_once(self):
        os.makedirs(self.tmp.name + "/proc/90/environ")          # open() fails, though the process is there
        said, saved = [], nt.log
        nt.log = said.append
        nt._logged.clear()
        try:
            self.finish(self.play(900))
        finally:
            nt.log = saved
        self.assertEqual(self.asked, [])
        self.assertEqual(sum(m.startswith("AppId=20: the environment") and "cannot be read" in m for m in said), 2)

    def test_a_layout_may_take_a_while_to_be_in_force(self):
        self.known({"layout": "cores", "status": "kept"})
        self.delay = 15
        t = self.play(600)
        self.assertNotIn("did not take effect", t.state)
        self.assertEqual(self.layout(), "cores")

    def scx(self, name):
        put(self.tmp.name + "/sys/kernel/sched_ext/state", "enabled\n" if name else "disabled\n")
        put(self.tmp.name + "/sys/kernel/sched_ext/root/ops", (name or "") + "\n")

    def test_the_scheduler_is_read_by_name_and_version(self):
        sys_root = self.tmp.name + "/sys"
        self.assertEqual(nt.scheduler(sys_root), "none")
        for ops, name in (("lavd_1.1.3_x86_64_unknown_linux_gnu", "lavd_1.1.3"), ("simple", "simple"),
                          ("rusty_1.0.4", "rusty_1.0.4")):
            self.scx(ops)
            self.assertEqual(nt.scheduler(sys_root), name)
        self.scx(None)
        self.assertEqual(nt.scheduler(sys_root), "none")

    def test_results_under_another_scheduler_are_kept_apart(self):
        self.known({"layout": "cores", "status": "kept"})
        t = self.play(600)
        self.assertEqual(self.layout(), "cores")
        self.scx("lavd_1.1.3_x86_64_unknown_linux_gnu")
        games = {(50, self.sessions): ("20", [100], self.tmp.name + "/group", 100, ["game"], LAUNCH)}
        t.tick(games)                                            # same session: the other context from here on
        self.assertIsNone(self.layout())
        r = t.game.record
        self.assertEqual((r["context"]["sched"], r.get("candidates")), ("lavd_1.1.3", None))
        self.assertEqual(r["schedulers"]["none"]["candidates"][0]["status"], "kept")
        self.finish(t)
        d = nt.details(self.record())
        self.assertEqual([o["scheduler"] for o in d["other_schedulers"]], ["none"])
        self.assertIn("CPU scheduler: lavd_1.1.3", nt.report(d))
        self.scx(None)
        back = self.tuner()
        back.tick(games)                                         # a new session takes up the right results at once
        self.assertEqual((back.game.record["context"]["sched"], back.game.record["candidates"][0]["status"]),
                         ("none", "kept"))
        self.finish(self.play(600))                              # back: what was kept there is used again
        self.assertEqual(self.record()["candidates"][0]["status"], "kept")
        self.assertIn("lavd_1.1.3", self.record()["schedulers"])

    def test_a_change_of_scheduler_ends_the_running_pair(self):
        self.known({"layout": "cores"})
        t = self.play(200)                      # inside the first pair
        self.assertIsNotNone(t.game.pair)
        self.scx("lavd_1.1.3")
        t.tick({(50, self.sessions): ("20", [100], self.tmp.name + "/group", 100, ["game"], LAUNCH)})
        self.assertEqual((t.game.pair, t.game.block, self.layout()), (None, None, None))
        self.assertEqual(t.game.record["schedulers"]["none"]["candidates"][0]["pairs"], [])

    def test_an_unavailable_candidate_is_passed_over(self):
        self.known({"layout": "nobg"}, {"layout": "cores"})          # no core split: nobg cannot be tried
        self.finish(self.play(900))
        self.assertTrue(self.asked)

    def test_a_kept_layout_that_does_not_take_effect_is_said(self):
        self.known({"layout": "cores", "status": "kept"})
        self.works = False
        t = self.play(600)
        self.assertIn("did not take effect", t.state)
        self.assertIsNone(self.layout())

    def test_a_damaged_record_is_not_used_and_said_once(self):
        good = {"v": 1, "key": "steam-20", "appid": "20", "name": "G", "context": {}}
        d = self.tmp.name + "/state"
        said, saved = [], nt.log
        nt.log = said.append
        try:
            for bad in ([], {"v": 1}, dict(good, candidates=[{"layout": "x"}]), dict(good, candidates=5),
                        dict(good, threads={"threads": "many"}), dict(good, capped="yes"), dict(good, notes=[1])):
                nt.save_record("steam-20", bad, d)
                self.assertIsNone(nt.load_record("steam-20", d), bad)
                self.assertEqual(nt.records(d), [])
        finally:
            nt.log = saved
        self.assertEqual(len(said), 1)
        nt.save_record("steam-20", good, d)
        self.assertEqual(nt.load_record("steam-20", d), good)

    def test_the_watcher_takes_the_request_away_first_and_whatever_fails(self):
        order = []
        w = watch.Watcher(True, self.tmp.name + "/registered.json", self.tmp.name + "/game-active")
        w.game_known, w.comp_known = {(1, 1): True}, {}
        w.unregister = lambda k, name: order.append("gamemode")
        w.tune.shutdown = lambda: order.append("tune")

        def fail():
            raise RuntimeError("no")
        w.cache.shutdown = fail
        w.sdcache.shutdown = lambda: order.append("sd")
        w.storage.shutdown = fail
        w.frames.shutdown = lambda: order.append("frames")
        w.shutdown()                                         # a failing step does not stop the later ones
        self.assertEqual(order, ["tune", "gamemode", "sd", "frames"])
        w.tune.shutdown, w.cache.shutdown = fail, lambda: None
        w.shutdown()                                         # a failing tuner does not stop the rest
        self.assertEqual(order[-3:], ["gamemode", "sd", "frames"])

    def test_a_capped_game_is_left_alone(self):
        t = self.play(900, cap=60)
        self.assertEqual((self.asked, self.record()["capped"]), ([], 60))
        self.assertEqual(nt.verdict(self.record())[0], "limited to 60 fps, no change needed")
        self.finish(t)
        self.finish(self.play(1500))                        # the limit is gone: looked at again
        self.assertTrue(self.asked)

    def test_loading_pauses_and_missing_frames_decide_nothing(self):
        self.finish(self.play(1200, loading=True))
        self.assertEqual(sum(len(c["pairs"]) for c in (self.record() or {}).get("candidates", [])), 0)
        t = self.play(600, frames=False)
        self.assertIn("no frame times", t.state)
        self.assertIsNone(self.layout())

    def test_frames_stopping_and_the_end_of_the_game_drop_the_request(self):
        t = self.play(300)
        games = {(50, self.sessions): ("20", [100], self.tmp.name + "/group", 100, ["game"], LAUNCH)}
        for _ in range(100):
            self.play_more = t
            if self.layout():
                break
            self.clock += 3
            for i in range(180):
                t.frames((50, self.sessions), "w", (self.clock - 3 + i / 60) * 1e6, 1 / 60)
            t.tick(games)
        self.assertEqual(self.layout(), "cores")
        self.clock += nt.NO_FRAMES + 3
        t.tick(games)
        self.assertIsNone(self.layout())

    def test_a_layout_that_does_not_take_effect_is_noticed(self):
        self.works = False
        t = self.play(1500)
        self.assertIn("did not take effect", t.state)
        self.assertEqual(len(self.record()["candidates"][0]["pairs"]), 0)

    def test_reset_is_honoured_by_a_running_watcher(self):
        t = self.play(600)
        os.unlink(self.tmp.name + "/state/steam-20.json")
        t.shutdown()
        self.assertIsNone(self.record())

    def test_a_new_proton_or_game_build_starts_over(self):
        self.finish(self.play(1500, effect=2.6))
        r = self.record()
        r["context"]["game"] = "123"
        nt.save_record("steam-20", r, self.tmp.name + "/state")
        self.finish(self.play(600))
        self.assertIn("starting over", self.record()["notes"][0][1])

    def test_old_records_are_dropped_and_two_games_are_not_tuned(self):
        d = self.tmp.name + "/many"
        saved, nt.MAX_GAMES = nt.MAX_GAMES, 3
        try:
            for i in range(6):
                nt.save_record("steam-%d" % i, {"v": 1}, d)
        finally:
            nt.MAX_GAMES = saved
        self.assertEqual(len(os.listdir(d)), 3)
        t = self.tuner()
        one = ("20", [100], None, 100, [], [])
        t.tick({1: one, 2: one})
        self.assertIsNone(t.game)


if __name__ == "__main__":
    unittest.main()
