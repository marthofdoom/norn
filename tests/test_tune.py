"""The live tuner's user side (src/norn_tune.py): the statistics on simulated games with a known truth, the choice of
candidates, the thread sampler, and whole sessions in a fake world (fake clock, sysfs, cgroup and root helper). No
process is started that looks like a game, and nothing of this PC's Steam, settings or cgroups is read."""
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


class Statistics(unittest.TestCase):
    def test_the_signed_rank_test_is_exact(self):
        self.assertEqual(nt.signed_rank_p([1, 2, 3, 4, 5]), 1 / 32)
        self.assertEqual(nt.signed_rank_p([-1, -2, -3]), 1.0)
        self.assertEqual(nt.signed_rank_p([0, 0]), 1.0)
        self.assertEqual(nt.signed_rank_p([1, 1, -1]), 0.5)                  # ties share a rank
        # enumerated by hand: ranks 1..4 with the smallest negative: sum 9 reached by {234}{1234}
        self.assertEqual(nt.signed_rank_p([-1, 2, 3, 4]), 2 / 16)

    def test_nothing_is_kept_before_the_fixed_number_of_pairs(self):
        good = {"d": {"fps": 60, "low1": 40, "jitter": .1, "stutters": 3, "load": 3},
                "c": {"fps": 60, "low1": 48, "jitter": .1, "stutters": 1, "load": 3}}
        for n in range(nt.PAIRS):
            self.assertIsNone(nt.judge([good] * n)[0], n)
        self.assertEqual(nt.judge([good] * nt.PAIRS)[0], "kept")
        slower = {"d": good["d"], "c": dict(good["c"], fps=55)}
        self.assertEqual(nt.judge([slower] * nt.PAIRS), ("rejected", "average frame rate -8 %"))
        same = {"d": good["d"], "c": good["d"]}
        self.assertEqual(nt.judge([same] * nt.PAIRS)[0], "rejected")
        worse = {"d": good["c"], "c": good["d"]}
        self.assertEqual(nt.judge([worse] * 6)[0], "rejected")               # early rejection is allowed
        self.assertEqual(nt.judge([good] * 2, nt.STRIKES)[0], "rejected")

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
        tune_sim.FPS = 40.0

    @classmethod
    def tearDownClass(cls):
        tune_sim.FPS = cls.fps

    def test_false_changes_stay_under_two_percent(self):
        for name, runs in (("equal", 100), ("noisy", 40), ("drifting", 30), ("loading", 20)):
            kept, _open = tune_sim.rate(name, runs)
            self.assertLessEqual(kept, 0.02, name)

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

    def sample(self, pids, cores, background=None):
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

    def play(self, seconds, effect=1.6, cap=None, loading=False, frames=True, tuner=None):
        """One session; effect: how slow the hitches are while the layout "cores" is in force (1.6 by default)."""
        self.sessions += 1
        tuner = tuner or self.tuner()
        games = {(50, self.sessions): ("20", [100], self.tmp.name + "/group", 100, ["game"])}
        start, t = self.clock, self.clock
        tuner.tick(games)
        lag = None
        while self.clock < start + seconds:
            layout = self.layout()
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
                if cap:
                    dt = 1 / cap
                else:
                    dt = math.exp(self.rng.gauss(0, 0.08)) / 60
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
        games = {(50, self.sessions): ("20", [100], self.tmp.name + "/group", 100, ["game"])}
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
        one = ("20", [100], None, 100, [])
        t.tick({1: one, 2: one})
        self.assertIsNone(t.game)


if __name__ == "__main__":
    unittest.main()
