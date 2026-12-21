"""Frame times: detection on synthetic traces, the trace instance on a fake tracefs, the Wine comparison and storage.
Nothing here touches the real tracefs."""
import contextlib
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import unittest

import _path
import norn_common as gp
import norn_framelog as fl
from test_helper import Base, UID, read, wait_for, write

sys.path.append(os.path.join(_path.ROOT, "tools"))
from _load import load  # noqa: E402

nf = load("norn_frames", "root")
T0 = 1000.0


def job(t, tid=10, client=7, ring="gfx_0.0.0"):
    return (" dxvk-sub mit-x-%d   [003] ..... %.6f: drm_sched_job_queue: dev=0000:03:00.0, fence=9:9, ring=%s, "
            "job count:0, hw job count:0, client_id:%d" % (tid, t, ring, client))


def present(t, tid=10):
    return "          game-%d    [001] ..... %.6f: sys_ioctl(fd: 0x2a, cmd: 0x40086203, arg: 0x7ffd1234)" % (tid, t)


def wine(t, fps, pid="0020", stamp=True):
    return "%s%s:0024:trace:fps:win32u_vkQueuePresentKHR 0x7f00 @ approx %.2ffps, total %.2ffps" % (
        "%.3f:" % t if stamp else "", pid, fps, fps)


def frame_starts(seconds, fps=60.0, jitter=0.0, stutter_every=0, stutter=0.1, seed=1):
    rnd, t, out, n = random.Random(seed), T0, [], 0
    while t < T0 + seconds:
        out.append(t)
        n += 1
        dt = 1 / fps * (1 + rnd.uniform(-jitter, jitter))
        t += stutter if stutter_every and n % stutter_every == 0 else dt
    return out


def submissions(starts, per_frame, spread=0.0005, **kw):
    """per_frame jobs right at the start of each frame, `spread` apart."""
    return [job(s + i * spread, **kw) for s in starts for i in range(per_frame)]


def detect(lines):
    det = nf.Detector()
    for n, line in enumerate(sorted(lines, key=lambda x: float(x.split("] ..... ")[1].split(":")[0]))):
        det.feed(nf.parse_line(line))
        if n % 500 == 0:
            det.advance()
    det.advance(final=True)
    return det


class Parsing(unittest.TestCase):
    def test_lines(self):
        self.assertEqual(nf.parse_line(job(5.5, 33, 4)), ("J", 5.5, 33, 4, "gfx_0.0.0"))
        self.assertEqual(nf.parse_line(present(5.5, 33)), ("I", 5.5, 33, nf.IMPORT_SYNC_FILE))
        self.assertEqual(nf.parse_line("CPU:3 [LOST 120 EVENTS]"), ("L", 120))
        self.assertEqual(nf.parse_line("x-5 (  100) [000] d..1. 12.000001: sys_enter_ioctl: fd: 1, cmd: 5401, arg: 0")[3],
                         0x5401)
        for junk in ("", "# tracer: nop", "drm_sched_job_queue: nothing", "ioctl", "LOST"):
            self.assertIsNone(nf.parse_line(junk))


class Detection(unittest.TestCase):
    def check(self, det, fps, confident=True, tol=0.01):
        r = det.result()
        self.assertAlmostEqual(r["avg_fps"], fps, delta=fps * tol, msg=r)
        if confident:
            self.assertGreaterEqual(r["confidence"], fl.MIN_CONFIDENCE, r)
        return r

    def test_one_three_and_eight_submissions_per_frame(self):
        for n in (1, 3, 8):
            r = self.check(detect(submissions(frame_starts(30), n)), 60)
            self.assertEqual(r["method"], "bursts")
            self.assertAlmostEqual(r["low1_fps"], 60, delta=1)
            self.assertEqual(r["stutters"], 0)

    def test_jitter(self):
        for n in (1, 3, 8):
            self.check(detect(submissions(frame_starts(30, jitter=0.15), n)), 60, tol=0.02)

    def test_stutters(self):
        for n in (1, 3):
            det = detect(submissions(frame_starts(30, stutter_every=200), n))
            r = det.result()
            starts = frame_starts(30, stutter_every=200)
            self.assertAlmostEqual(r["stutters"], len(starts) // 200, delta=1, msg=r)
            self.assertLess(r["low01_fps"], 15)
            self.assertGreater(r["avg_fps"], 55)

    def test_async_compute_helper_thread_and_page_table_jobs(self):
        starts = frame_starts(30)
        lines = submissions(starts, 3)
        lines += [job(s + 0.008, tid=10, ring="comp_1.0.0") for s in starts]          # async compute of the same thread
        lines += [job(s + 0.011, tid=11) for s in starts[::3]]                        # a helper thread
        lines += [job(s + 0.0061, ring="sdma0") for s in starts]                       # kernel page table updates
        self.check(detect(lines), 60)

    def test_two_clients(self):
        starts = frame_starts(30)
        other = [job(s + 0.004, tid=50, client=9) for s in frame_starts(30, fps=10)]
        self.check(detect(submissions(starts, 3) + other), 60)                         # a small overlay
        r = detect(submissions(starts, 3) + [job(s + 0.009, tid=50, client=9) for s in starts for _ in (0, 1, 2)]).result()
        self.assertLess(r["confidence"], fl.MIN_CONFIDENCE)

    def test_submissions_without_a_pattern_of_bursts_are_not_trusted(self):
        lines = [job(s + p) for s in frame_starts(30) for p in (0.0, 0.0066)]         # twice a frame, far apart
        self.assertLess(detect(lines).result()["confidence"], fl.MIN_CONFIDENCE)
        rnd, t, lines = random.Random(3), T0, []
        while t < T0 + 30:
            lines.append(job(t))
            t += rnd.expovariate(200)
        self.assertLess(detect(lines).result()["confidence"], fl.MIN_CONFIDENCE)

    def test_present_markers_give_the_presented_rate_with_frame_generation(self):
        starts = frame_starts(30)
        lines = submissions(starts, 3) + [present(s + d) for s in starts for d in (0.004, 0.0123)]
        r = self.check(detect(lines), 120, tol=0.02)
        self.assertEqual(r["method"], "marker")
        # without markers only the rendered rate is seen; Wine counts the presented one, so it is rejected
        r = detect(submissions(starts, 3)).result()
        self.assertFalse(fl.judge(r, (100, 60.0, 120.0))[0])

    def test_two_presenting_threads(self):
        starts = frame_starts(30)
        lines = [present(s) for s in starts] + [present(s + 0.005, tid=99) for s in starts]
        self.assertLess(detect(lines).result()["confidence"], fl.MIN_CONFIDENCE)

    def test_rare_imports_are_not_taken_for_presents(self):
        starts = frame_starts(30, fps=120)
        lines = submissions(starts, 8, spread=0.0002) + [present(T0 + i * 0.4) for i in range(70)]
        r = self.check(detect(lines), 120)
        self.assertEqual(r["method"], "bursts")

    def test_loading_screen_is_not_frames(self):
        a, b = frame_starts(10), [s + 25 for s in frame_starts(10)]
        r = self.check(detect(submissions(a + b, 3)), 60)
        self.assertLess(r["duration_s"], 21)
        self.assertEqual(r["stutters"], 0)

    def test_lost_events(self):
        det = nf.Detector()
        lines = submissions(frame_starts(30), 1)
        for i, line in enumerate(lines):
            det.feed(nf.parse_line(line))
            if i == 900:
                det.feed(nf.parse_line("CPU:1 [LOST 500 EVENTS]"))
            det.advance()
        det.advance(final=True)
        r = det.result()
        self.assertEqual(r["lost"], 500)
        self.assertLess(r["confidence"], fl.MIN_CONFIDENCE)           # one stretch in eight is far too many
        self.assertIn(None, det.stats.counts.values())
        self.assertAlmostEqual(r["avg_fps"], 60, delta=1)              # the hole is not counted as a long frame

    def test_percentiles_against_known_answers(self):
        s = nf.Stats()
        times = [0.010] * 989 + [0.020] * 10 + [0.100]
        random.Random(4).shuffle(times)
        for i, dt in enumerate(times):
            s.add(dt, i)
        self.assertAlmostEqual(s.low(0.01), 10 / (0.1 + 9 * 0.02), places=3)
        self.assertAlmostEqual(s.low(0.001), 10.0, places=3)
        self.assertAlmostEqual(s.frames / s.total, 1000 / (9.89 + 0.2 + 0.1), places=3)
        self.assertEqual(s.stutters, 1)           # the 20 ms frames are exactly twice the median, not longer
        small = nf.Stats()
        for i in range(500):
            small.add(0.01, i)
        self.assertIsNone(small.low(0.001))
        self.assertAlmostEqual(small.low(0.01), 100, places=3)


class FakeTree(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = self.tmp.name
        os.makedirs(self.t + "/tracing/instances")
        self.inst = self.t + "/tracing/instances/norn"
        self.proc = self.t + "/proc"
        self.process(100, 1, ["/x/reaper", "SteamLaunch", "AppId=12345", "--", "game"])
        self.process(101, 100, ["game.exe"], tids=(101, 102))
        self.process(200, 1, ["other"])

    def process(self, pid, ppid, argv, tids=None):
        d = "%s/%d" % (self.proc, pid)
        comm = "reaper" if argv[0].endswith("/reaper") else "a b) c"
        write(d + "/stat", "%d (%s) S %d %s %d\n" % (pid, comm, ppid, " ".join("0" * 17), pid * 10))
        write(d + "/cmdline", "\0".join(argv) + "\0")
        for t in tids or (pid,):
            os.makedirs("%s/task/%d" % (d, t), exist_ok=True)

    def collector(self):
        self.said = []
        return nf.Collector(os.getuid(), self.t + "/out", self.t + "/tracing", self.proc, True, self.said.append)

    def feed(self, lines):
        with open(self.inst + "/trace_pipe", "a") as f:
            f.write("\n".join(lines) + "\n")

    def published(self):
        with open("%s/out/%d.json" % (self.t, os.getuid())) as f:
            return json.load(f)


class Instance(FakeTree):
    def test_games(self):
        self.assertEqual(nf.find_games(self.proc, os.getuid()), {12345: (1000, {101, 102})})
        self.assertEqual(nf.find_games(self.proc, os.getuid() + 1), {})

    def test_session_from_start_to_end(self):
        c = self.collector()
        c.tick(True, True, {"core_split": True, "pause": False})
        self.assertEqual(read(self.inst + "/set_event_pid").split(), ["101", "102"])
        self.assertEqual(read(self.inst + "/trace_clock"), "mono")
        self.assertEqual(read(self.inst + "/events/syscalls/sys_enter_ioctl/filter"), "cmd == 0x40086203")
        self.assertEqual(read(self.inst + "/events/gpu_scheduler/drm_sched_job_queue/enable"), "1")
        self.assertFalse(os.path.exists(self.t + "/tracing/trace"))             # the global buffer is left alone
        self.feed(submissions(frame_starts(30), 3))
        self.process(103, 101, ["child"])
        c.tick(True, True, {"core_split": False, "pause": True})
        self.assertIn("103", read(self.inst + "/set_event_pid").split())
        d = self.published()
        self.assertEqual((d["state"], d["appid"], d["features"]), ("running", 12345, {"core_split": True, "pause": True}))
        self.assertEqual(os.stat("%s/out/%d.json" % (self.t, os.getuid())).st_mode & 0o777, 0o400)
        self.assertGreater(sum(n or 0 for n in d["counts"]), 1000)
        c.tick(True, False, {})
        self.assertFalse(os.path.exists(self.inst))
        d = self.published()
        self.assertEqual(d["state"], "ended")
        self.assertAlmostEqual(d["avg_fps"], 60, delta=0.5)

    def test_off_does_nothing(self):
        c = self.collector()
        c.tick(False, True, {})
        self.assertFalse(os.path.exists(self.inst))
        self.assertFalse(os.path.exists(self.t + "/out"))

    def test_game_gone_and_switched_off_end_the_session(self):
        for how in ("off", "gone"):
            c = self.collector()
            c.tick(True, True, {})
            self.assertTrue(os.path.isdir(self.inst))
            if how == "gone":
                os.unlink(self.proc + "/100/cmdline")
                c.tick(True, True, {})
            else:
                c.tick(False, True, {})
            self.assertFalse(c.running)
            self.assertFalse(os.path.exists(self.inst))

    def test_instance_left_behind_is_replaced_or_removed(self):
        write(self.inst + "/set_event_pid", "999\n")
        write(self.inst + "/trace_pipe", "old\n")
        c = self.collector()
        c.tick(True, True, {})
        self.assertEqual(read(self.inst + "/set_event_pid").split(), ["101", "102"])
        self.assertEqual(read(self.inst + "/trace_pipe"), "")
        self.collector().stop()                                 # what a restart and --reset do
        self.assertFalse(os.path.exists(self.inst))

    def test_instance_in_use(self):
        os.makedirs(self.inst)
        c = self.collector()
        c.tracer.remove = lambda: False                         # as the kernel does while another reader holds it
        c.tick(True, True, {})
        c.tick(True, True, {})
        self.assertFalse(c.running)
        self.assertEqual(len([m for m in self.said if "could not set up" in m]), 1)

    def test_never_enabled_without_a_thread_filter(self):
        t = nf.Tracer(self.t + "/tracing", fake=True)
        self.assertFalse(t.create(set()))
        self.assertFalse(os.path.exists(self.inst))
        t.add_pids = lambda tids: False
        self.assertFalse(t.create({5}))
        self.assertFalse(os.path.exists(self.inst))

    def test_capture_and_analyze(self):
        cap = load("frame_capture", "tools")
        log = self.t + "/wine.log"
        write(log, "")
        out = self.t + "/capture.txt"
        args = [sys.executable, "-I", os.path.join(_path.ROOT, "tools", "frame_capture.py"), "--fake",
                "--seconds", "3", "--tracefs", self.t + "/tracing", "--proc", self.proc, "--out", out,
                "--wine-log", log]
        pr = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              env=dict(os.environ, SUDO_UID=str(os.getuid()), SUDO_GID=str(os.getgid())))
        inst = self.t + "/tracing/instances/norn-capture"
        self.assertTrue(wait_for(lambda: os.path.exists(inst + "/trace_pipe")))
        with open(inst + "/trace_pipe", "a") as f:
            f.write("\n".join(submissions(frame_starts(30), 3)) + "\n")
        with open(log, "a") as f:
            f.write("a private line\n" + wine(1.0, 60) + "\n")
        said = pr.communicate(timeout=20)[0]
        self.assertEqual(pr.returncode, 0, said)
        self.assertFalse(os.path.exists(inst))
        text = read(out)
        self.assertNotIn("mit-x", text)                        # no thread names
        self.assertNotIn("private", text)
        self.assertIn("# W ", text)
        self.assertEqual(os.stat(out).st_mode & 0o777, 0o600)
        self.assertTrue(cap.IOCTLS)
        ana = load("frame-analyze", "tools")
        shown = io.StringIO()
        hud = self.t + "/hud.csv"
        write(hud, "os,cpu\nx,y\nfps,frametime,elapsed\n" + "60,16.667,1\n" * 500)
        with contextlib.redirect_stdout(shown):
            rc = ana.main([out, "--mangohud", hud])
        self.assertIn("average 60.00 fps", shown.getvalue())
        self.assertIn("3.00 per frame  <- possible present marker", shown.getvalue())
        self.assertEqual(rc, 1, shown.getvalue())              # bursts and no usable Wine window: not measured


class WineCounter(unittest.TestCase):
    def test_lines(self):
        self.assertEqual(fl.parse_wine_line(wine(12.5, 59.94)), (12.5, "0020", 59.94))
        self.assertEqual(fl.parse_wine_line("trace:fps:wined3d_swapchain_present 0x1 @ approx 30.00fps, total 1.00fps"),
                         (None, "0x1", 30.0))
        self.assertIsNone(fl.parse_wine_line("err:module:x approx 3fps"))

    def test_windows_and_comparison(self):
        w = fl.WineWindows()
        for i in range(21):                     # Wine's tick runs 500 s behind our clock; reads are a little late
            w.add(wine(500 + 1.5 * i, 9999.0 if i == 0 else 60.0), 1000 + 1.5 * i + (0.01 if i == 4 else 0.2))
        w.add(wine(501.0, 10.0, pid="0099"), 1002.0)
        rows = w.windows()
        self.assertEqual(len(rows), 19)
        self.assertAlmostEqual(rows[0][0], 1001.51, places=2)
        counts = {s: 60 for s in range(1000, 1040)}
        used, ours, theirs = fl.compare(counts, rows)
        self.assertEqual(used, 19)
        self.assertAlmostEqual(ours, 60)
        self.assertAlmostEqual(theirs, 60)
        counts[1010] = None
        self.assertLess(fl.compare(counts, rows)[0], 19)

    def test_judge(self):
        good = {"confidence": 0.9, "method": "bursts"}
        self.assertTrue(fl.judge(good, (20, 60.0, 61.0))[0])
        self.assertFalse(fl.judge(good, (20, 60.0, 62.0))[0])          # 3.2% apart
        self.assertFalse(fl.judge(good, (0, None, None))[0])
        self.assertTrue(fl.judge(dict(good, method="marker"), (0, None, None))[0])
        self.assertFalse(fl.judge(dict(good, confidence=0.7), (20, 60.0, 60.0))[0])


class Storage(FakeTree):
    def run_session(self, lines, wine_fps=None):
        os.environ["NORN_WINE_FPS_DIR"] = self.t + "/wine"
        state = self.t + "/state"
        os.environ["NORN_FRAMES_STATE"] = state
        self.addCleanup(os.environ.__setitem__, "NORN_FRAMES_STATE", _path._iso + "/frames")
        self.addCleanup(os.environ.__setitem__, "NORN_WINE_FPS_DIR", _path._iso + "/wine-fps")
        clock = [T0]

        class Names:
            def name(self, appid):
                return "Example Game"

        m = fl.Monitor(path="%s/out/%d.json" % (self.t, os.getuid()), clock=lambda: clock[0], names=Names(),
                       preload=lambda: True)
        c = self.collector()
        c.tick(True, True, {"core_split": True})
        self.feed(lines)
        c.tick(True, True, {})
        if wine_fps:
            write(self.t + "/wine/12345.log",
                  "".join(wine(T0 + 1.5 * i, wine_fps) + "\n" for i in range(39)))
            clock[0] = T0 + 1.5 * 38
        m.tick()
        c.stop()
        m.tick()
        m.tick()
        path = state + "/steam-12345.json"
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        d = json.loads(read(path))
        self.assertEqual(len(d["sessions"]), 1)
        again = fl.Monitor(path=m.path, names=Names(), preload=lambda: True)      # a restarted watcher
        again.counts, again.wine, again.last = {}, fl.WineWindows(), m.read_published()
        again.session = (again.last["session"], again.last["appid"])
        again.finish()
        self.assertEqual(len(json.loads(read(path))["sessions"]), 1)
        return d["sessions"][0], fl.rows(state)[0]

    def test_measured_and_checked(self):
        rec, row = self.run_session(submissions(frame_starts(60), 3), 60.0)
        self.assertEqual((rec["measured"], rec["reason"]), (True, "agrees with Wine's frame counter"))
        self.assertEqual(rec["features"], {"core_split": True, "cache_split": False, "pause": False, "preload": True})
        self.assertEqual((row["name"], row["avg"], row["features"]), ("Example Game", "60.0 fps", "core split, preload"))

    def test_disagreement_keeps_no_numbers(self):
        rec, row = self.run_session(submissions(frame_starts(60), 3), 120.0)
        self.assertFalse(rec["measured"])
        self.assertNotIn("avg_fps", rec)
        self.assertEqual((row["avg"], row["low1"], row["stutters"]), ("not measured", "-", "-"))

    def test_keys(self):
        self.assertEqual(fl.game_key(12345), "steam-12345")
        self.assertEqual(fl.game_key(3000000000), "shortcut-3000000000" if gp.is_non_steam("3000000000") else "steam-3000000000")


class Helper(Base):
    def test_helper_measures_and_cleans_up(self):
        t = self.tmp.name
        os.makedirs(t + "/tracing/instances")
        inst = t + "/tracing/instances/norn"
        d = t + "/proc/100"
        for pid, ppid, argv in ((100, 1, "/x/reaper\0SteamLaunch\0AppId=5\0"), (101, 100, "game\0")):
            d = "%s/proc/%d" % (t, pid)
            write(d + "/stat", "%d (%s) S %d %s 7\n" % (pid, "reaper" if pid == 100 else "x", ppid, " ".join("0" * 17)))
            write(d + "/cmdline", argv)
            os.makedirs("%s/task/%d" % (d, pid))
        # PROC entries belong to the tester, so the helper runs for the tester's id
        uid = str(os.getuid())
        write(self.conf, "FRAME_TIMES=on\n")
        os.chmod(self.conf, 0o644)
        sig = "%s/run/%s/norn/game-active" % (t, uid)
        env = self.env()
        write(sig, "")
        pr = subprocess.Popen([sys.executable, "-I", os.path.join(_path.ROOT, "root", "norn"), uid], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.procs.append(pr)
        self.assertTrue(wait_for(lambda: os.path.exists(inst + "/trace_pipe")))
        with open(inst + "/trace_pipe", "a") as f:
            f.write("\n".join(submissions(frame_starts(20), 1)) + "\n")
        out = "%s/frames/%s.json" % (t, uid)
        self.assertTrue(wait_for(lambda: json.loads(read(out))["frames"] > 500))
        said = self.stop(pr)
        self.assertFalse(os.path.exists(inst), said)
        self.assertEqual(json.loads(read(out))["state"], "ended", said)
        write(inst + "/trace_pipe", "")                            # left by a crash
        r = self.run_helper("--reset", uid)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(inst))


if __name__ == "__main__":
    unittest.main()
