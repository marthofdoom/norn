"""Frame times: Wine's lines, the log follower, storage, and the experimental kernel capture on a fake tracefs.
Nothing here touches the real tracefs or the system bus."""
import contextlib
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import _path
import norn_common as gp
import norn_framelog as fl
from test_helper import read, wait_for, write

TOOLS = os.path.isdir(os.path.join(_path.ROOT, "tools"))     # the packages' source tarball has no developer tools
if TOOLS:
    sys.path.append(os.path.join(_path.ROOT, "tools"))
    from _load import load  # noqa: E402

    nf = load("frame_kernel", "tools")
needs_tools = unittest.skipUnless(TOOLS, "tools/ is not in this tree")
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


@needs_tools
class Parsing(unittest.TestCase):
    def test_lines(self):
        self.assertEqual(nf.parse_line(job(5.5, 33, 4)), ("J", 5.5, 33, 4, "gfx_0.0.0"))
        self.assertEqual(nf.parse_line(present(5.5, 33)), ("I", 5.5, 33, nf.IMPORT_SYNC_FILE))
        self.assertEqual(nf.parse_line("CPU:3 [LOST 120 EVENTS]"), ("L", 120))
        self.assertEqual(nf.parse_line("x-5 (  100) [000] d..1. 12.000001: sys_enter_ioctl: fd: 1, cmd: 5401, arg: 0")[3],
                         0x5401)
        for junk in ("", "# tracer: nop", "drm_sched_job_queue: nothing", "ioctl", "LOST"):
            self.assertIsNone(nf.parse_line(junk))


@needs_tools
class Detection(unittest.TestCase):
    def check(self, det, fps, confident=True, tol=0.01):
        r = det.result()
        self.assertAlmostEqual(r["avg_fps"], fps, delta=fps * tol, msg=r)
        if confident:
            self.assertGreaterEqual(r["confidence"], nf.MIN_CONFIDENCE, r)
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
        self.assertLess(r["confidence"], nf.MIN_CONFIDENCE)

    def test_submissions_without_a_pattern_of_bursts_are_not_trusted(self):
        lines = [job(s + p) for s in frame_starts(30) for p in (0.0, 0.0066)]         # twice a frame, far apart
        self.assertLess(detect(lines).result()["confidence"], nf.MIN_CONFIDENCE)
        rnd, t, lines = random.Random(3), T0, []
        while t < T0 + 30:
            lines.append(job(t))
            t += rnd.expovariate(200)
        self.assertLess(detect(lines).result()["confidence"], nf.MIN_CONFIDENCE)

    def test_present_markers_give_the_presented_rate_with_frame_generation(self):
        starts = frame_starts(30)
        lines = submissions(starts, 3) + [present(s + d) for s in starts for d in (0.004, 0.0123)]
        r = self.check(detect(lines), 120, tol=0.02)
        self.assertEqual(r["method"], "marker")
        # without markers only the rendered rate is seen; Wine counts the presented one, so it is rejected
        r = detect(submissions(starts, 3)).result()
        self.assertFalse(nf.judge(r, (100, 60.0, 120.0))[0])

    def test_two_presenting_threads(self):
        starts = frame_starts(30)
        lines = [present(s) for s in starts] + [present(s + 0.005, tid=99) for s in starts]
        self.assertLess(detect(lines).result()["confidence"], nf.MIN_CONFIDENCE)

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
        self.assertLess(r["confidence"], nf.MIN_CONFIDENCE)           # one stretch in eight is far too many
        self.assertIn(None, det.stats.counts.values())
        self.assertAlmostEqual(r["avg_fps"], 60, delta=1)              # the hole is not counted as a long frame

    def test_percentiles_against_known_answers(self):
        s = fl.Stats()
        times = [0.010] * 989 + [0.020] * 10 + [0.100]
        random.Random(4).shuffle(times)
        for i, dt in enumerate(times):
            s.add(dt, i)
        self.assertAlmostEqual(s.low(0.01), 10 / (0.1 + 9 * 0.02), places=3)
        self.assertAlmostEqual(s.low(0.001), 10.0, places=3)
        self.assertAlmostEqual(s.frames / s.total, 1000 / (9.89 + 0.2 + 0.1), places=3)
        self.assertEqual(s.stutters, 1)           # the 20 ms frames are exactly twice the median, not longer
        small = fl.Stats()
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

@needs_tools
class Instance(FakeTree):
    def test_games(self):
        self.assertEqual(nf.find_games(self.proc, os.getuid()), {12345: (1000, {101, 102})})
        self.assertEqual(nf.find_games(self.proc, os.getuid() + 1), {})

    def test_instance_lifecycle(self):
        write(self.inst + "/trace_pipe", "old\n")                          # left by a crash
        t = nf.Tracer(self.t + "/tracing", "norn", fake=True)
        self.assertTrue(t.create({101, 102}))
        self.assertEqual(read(self.inst + "/set_event_pid").split(), ["101", "102"])
        self.assertEqual(read(self.inst + "/trace_pipe"), "")
        self.assertEqual(read(self.inst + "/trace_clock"), "mono")
        self.assertEqual(read(self.inst + "/events/syscalls/sys_enter_ioctl/filter"), "cmd == 0x40086203")
        self.assertFalse(os.path.exists(self.t + "/tracing/trace"))         # the global buffer is left alone
        t.add_pids({103})
        self.assertIn("103", read(self.inst + "/set_event_pid").split())
        self.assertTrue(t.remove())
        self.assertFalse(os.path.exists(self.inst))

    def test_never_enabled_without_a_thread_filter(self):
        t = nf.Tracer(self.t + "/tracing", "norn", fake=True)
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


@needs_tools
class WineCounter(unittest.TestCase):
    def test_lines(self):
        self.assertEqual(fl.parse_fps_line(wine(12.5, 59.94)), (12.5, "0020", 59.94))
        self.assertEqual(fl.parse_fps_line("trace:fps:wined3d_swapchain_present 0x1 @ approx 30.00fps, total 1.00fps"),
                         (None, "0x1", 30.0))
        self.assertIsNone(fl.parse_fps_line("err:module:x approx 3fps"))

    def test_windows_and_comparison(self):
        w = nf.WineWindows()
        for i in range(21):                     # Wine's tick runs 500 s behind our clock; reads are a little late
            w.add(wine(500 + 1.5 * i, 9999.0 if i == 0 else 60.0), 1000 + 1.5 * i + (0.01 if i == 4 else 0.2))
        w.add(wine(501.0, 10.0, pid="0099"), 1002.0)
        rows = w.windows()
        self.assertEqual(len(rows), 19)
        self.assertAlmostEqual(rows[0][0], 1001.51, places=2)
        counts = {s: 60 for s in range(1000, 1040)}
        used, ours, theirs = nf.compare(counts, rows)
        self.assertEqual(used, 19)
        self.assertAlmostEqual(ours, 60)
        self.assertAlmostEqual(theirs, 60)
        counts[1010] = None
        self.assertLess(nf.compare(counts, rows)[0], 19)

    def test_judge(self):
        good = {"confidence": 0.9, "method": "bursts"}
        self.assertTrue(nf.judge(good, (20, 60.0, 61.0))[0])
        self.assertFalse(nf.judge(good, (20, 60.0, 62.0))[0])          # 3.2% apart
        self.assertFalse(nf.judge(good, (0, None, None))[0])
        self.assertTrue(nf.judge(dict(good, method="marker"), (0, None, None))[0])
        self.assertFalse(nf.judge(dict(good, confidence=0.7), (20, 60.0, 60.0))[0])


def frame(t, pid="0020", hwnd="0000000000010020", swapchain="0x7f00aa00"):
    return "%d.%06d:%s:0024:trace:frametime:win32u_vkQueuePresentKHR swapchain %s hwnd %s" % (
        t // 1000000, t % 1000000, pid, swapchain, hwnd)


def presents(times_ms, start=5000.0, **kw):
    """Lines for frames of the given lengths in milliseconds."""
    t, out = int(start * 1000000), []
    for ms in [0] + list(times_ms):
        t += int(round(ms * 1000))
        out.append(frame(t, **kw))
    return out


def fps_lines(n, fps, start=100.0, pid="0020", digits=6):
    return ["%.*f:%s:0024:trace:fps:win32u_vkQueuePresentKHR 0x7f00 @ approx %.2ffps, total 1.00fps" % (
        digits, start + 1.5 * i, pid, 9999.0 if i == 0 else fps) for i in range(n)]


NOW = 900000 * 1000000                  # Wine's clock for the made-up lines: below the first wrap


def judged(lines, after=0, now=NOW):
    f = fl.Frames(after, lambda: now)
    for line in lines:
        f.feed(line)
    return f, f.result()


class FrameLines(unittest.TestCase):
    def test_lines(self):
        self.assertEqual(fl.parse_frame_line(frame(12000034)), (12000034, ("0020", "0000000000010020")))
        gl = "12.000034:0020:0024:trace:frametime:wglSwapBuffers hdc 0000000000050021"
        self.assertEqual(fl.parse_frame_line(gl), (12000034, ("0020", "gl")))
        self.assertEqual(fl.parse_frame_line("  " + gl + "  ")[0], 12000034)
        self.assertEqual(fl.parse_frame_line(gl.replace("0020:0024", "00012345:00abcdef"))[1][0], "00012345")
        self.assertIsNone(fl.parse_frame_line("1" * 11 + gl[2:]))
        self.assertIsNone(fl.parse_frame_line("noise " + gl))
        self.assertIsNone(fl.parse_fps_line("x1.000:0020:0024:trace:fps:f @ approx 30.00fps"))
        self.assertIsNone(fl.parse_fps_line("1.000:0020:0024:trace:fps:f @ approx %sfps" % ("9" * 11)))
        for bad in (gl[:-20], gl.replace("12.000034", "12.000"), gl + frame(1), frame(5)[:-1] + "zz", ""):
            self.assertIsNone(fl.parse_frame_line(bad), bad)

    def test_percentiles_and_stutters_against_known_answers(self):
        times = [10.0] * 3950 + [20.0] * 45 + [100.0] * 5
        random.Random(7).shuffle(times)
        _f, r = judged(presents(times))
        self.assertEqual((r["source"], r["frames"], r["stutters"]), ("frametime", 4000, 5))
        self.assertAlmostEqual(r["avg_fps"], 4000 / 40.9, places=1)
        self.assertAlmostEqual(r["low1_fps"], 40 / (5 * 0.1 + 35 * 0.02), places=1)
        self.assertAlmostEqual(r["low01_fps"], 4 / 0.4, places=1)

    def test_launcher_windows_and_other_processes_do_not_mix_in(self):
        launcher = presents([33.3] * 1000, start=100.0, pid="0030", hwnd="00000000000A0000")
        game = presents([8.0] * 9000, start=140.0)
        second = presents([100.0] * 500, start=139.0, hwnd="00000000000B0000")
        _f, r = judged(sorted(launcher + game + second, key=lambda x: float(x.split(":")[0])))
        self.assertAlmostEqual(r["avg_fps"], 125, places=1)
        self.assertEqual(r["frames"], 9000)

    def test_a_longer_launcher_does_not_win(self):
        launcher = presents([10.0] * 60000, start=100.0, pid="0030", hwnd="00000000000A0000")
        game = presents([20.0] * 5000, start=800.0)
        brief = presents([5.0] * 7000, start=950.0, hwnd="00000000000B0000")      # 35 s: under a tenth
        _f, r = judged(launcher + game + brief)
        self.assertEqual((r["avg_fps"], r["frames"]), (50.0, 5000))
        old = fps_lines(400, 90.0, start=100.0, pid="0030")
        _f, r = judged(old + fps_lines(60, 60.0, start=800.0))
        self.assertEqual(r["avg_fps"], 60.0)

    def test_the_window_with_the_most_frames_since_the_last_one_appeared(self):
        other = {"pid": "0030", "hwnd": "00000000000A0000"}
        order = lambda lines: sorted(lines, key=lambda x: float(x.split(":")[0]))
        cases = (       # (game: fps, start, seconds), (the other window: fps, start, seconds)
            ("a later slower window", (90, 1000, 1800), (30, 1500, 1300)),
            ("a tool window", (100, 1000, 1800), (60, 2000, 240)),
            ("a launcher first", (60, 1600, 300), (30, 1000, 600)),
            ("a launcher left open, slower", (100, 1060, 600), (30, 1000, 660)),
        )
        for name, (fps, start, secs), (ofps, ostart, osecs) in cases:
            with self.subTest(name, source="frametime"):
                _f, r = judged(order(presents([1000 / fps] * (fps * secs), start=start) +
                                     presents([1000 / ofps] * (ofps * osecs), start=ostart, **other)))
                self.assertEqual((r["source"], round(r["avg_fps"]), r["frames"]), ("frametime", fps, fps * secs))
            with self.subTest(name, source="fps"):
                _f, r = judged(order(fps_lines(int(secs / 1.5), fps, start=start) +
                                     fps_lines(int(ofps and osecs / 1.5), ofps, start=ostart, pid="0030")))
                self.assertEqual((r["source"], r["avg_fps"]), ("fps", fps))

    def test_times_from_the_future_are_refused(self):
        lines = presents([10.0] * 4000)
        lines.insert(10, "1" + lines[10])                                   # a digit glued in front
        f, r = judged(lines + fps_lines(3, 1.0, start=99999.0, pid="0050"), now=6000 * 1000000)
        self.assertEqual((f.bad, r["source"], r["frames"]), (1, "frametime", 3999))
        self.assertLess(f.newest, 6000 * 1000000)
        self.assertNotIn("0050", f.fps)

    def test_wrapped_time_stamps(self):
        def printed(usec):                                                   # as ntdll computes and prints it
            p = (usec * 10 * 1000000 + (1 << 63)) % (1 << 64) - (1 << 63)
            v = abs(p) // 10 ** 7 * (1 if p >= 0 else -1)
            sec = abs(v) // 1000000 * (1 if v >= 0 else -1)
            return "%3u.%06u" % (sec % (1 << 32), (v - sec * 1000000) % (1 << 32))

        def rewrite(line):
            head, rest = line.split(":", 1)
            return printed(int(head.replace(".", ""))) + ":" + rest

        for days in (8, 15, 25, 50):
            start = days * 86400
            lines = [rewrite(x) for x in presents([10.0] * 4000, start=start)]
            lines += [rewrite(x) for x in fps_lines(3, 100.0, start=start)]
            f, r = judged(lines, now=(start + 100) * 1000000)
            self.assertEqual((f.bad, r["source"], r["avg_fps"]), (0, "frametime", 100.0), days)
            self.assertAlmostEqual(f.newest / 1000000, start + 40, delta=0.01)
        lines = [rewrite(x) for x in presents([10.0] * 4000, start=15 * 86400)]
        _f, r = judged(lines, now=40 * 86400 * 1000000)                     # which wrap? cannot be known
        self.assertEqual(r["source"], None)
        self.assertIn("10.67 days", r["reason"])

    def test_fps_counters_are_capped(self):
        f, _r = judged([x for i in range(100) for x in fps_lines(2, 1.0, pid="%04x" % (0x100 + i))])
        self.assertEqual(len(f.fps), fl.MAX_STREAMS)

    def test_no_interval_over_a_gap(self):
        f = fl.Frames(0, lambda: NOW)
        for x in presents([10.0] * 10):
            f.feed(x)
        f.gap()
        for x in presents([10.0] * 10, start=5000.5):
            f.feed(x)
        self.assertEqual(next(iter(f.streams.values())).stats.frames, 20)
        self.assertIsNone(fl.Stats().counts)

    def test_swapchain_recreation_and_pauses(self):
        lines = presents([10.0] * 3000) + presents([10.0] * 3000, start=5050.0, swapchain="0x7f00bb00")
        _f, r = judged(lines)
        self.assertEqual((r["frames"], r["stutters"]), (6000, 0))          # the 20 s between them is a pause

    def test_torn_lines(self):
        lines = presents([10.0] * 6000)
        lines[100] = lines[100][:30]
        lines[2000] = lines[2000][:50] + lines[2001]
        del lines[2001]
        f, r = judged(lines)
        self.assertEqual(f.bad, 1)                                          # the second still ends in a whole line
        self.assertEqual(r["source"], "frametime")
        self.assertEqual(r["stutters"], 0)
        lines = [x[:-30] if i % 20 == 0 else x for i, x in enumerate(presents([10.0] * 6000))]
        _f, r = judged(lines + fps_lines(30, 100.0))
        self.assertEqual((r["source"], r["avg_fps"]), ("fps", 100.0))       # too damaged: the average only

    def test_repeated_and_earlier_lines_are_ignored(self):
        lines = presents([10.0] * 4000)
        _f, r = judged(lines[:3000] + lines[1000:])                         # a log rewritten with its tail
        self.assertEqual(r["frames"], 4000)
        f, r = judged(lines, after=10 ** 12)
        self.assertFalse(r["measured"])

    def test_fps_only(self):
        for digits in (3, 6):
            _f, r = judged(fps_lines(30, 60.0, digits=digits) + fps_lines(5, 10.0, pid="0099"))
            self.assertEqual((r["source"], r["avg_fps"], r["duration_s"]), ("fps", 60.0, 42.0))
            self.assertNotIn("low1_fps", r)
        _f, r = judged(fps_lines(8, 60.0))
        self.assertEqual((r["measured"], r["source"]), (False, None))
        self.assertEqual(fl.parse_fps_line("1.000:0020:0024:trace:fps:wglSwapBuffers @ approx 30.00fps, total 1.00fps"),
                         (1.0, "0020", 30.0))


class Follower(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = self.tmp.name + "/5.log"
        self.tail = fl.Tail(self.path)
        self.addCleanup(self.tail.close)

    def add(self, text, mode="a"):
        with open(self.path, mode) as f:
            f.write(text)

    def test_partial_lines_truncation_and_rotation(self):
        self.assertEqual(self.tail.read(), [])
        self.assertFalse(self.tail.seen)
        self.add("one\ntw")
        self.assertEqual(self.tail.read(), ["one"])
        self.add("o\n")
        self.assertEqual(self.tail.read(), ["two"])
        self.add("3\n", "w")                                      # truncated, now shorter
        self.assertEqual(self.tail.read(), ["3"])
        self.add("four is longer than before\n", "w")             # truncated and already longer again
        self.assertEqual(self.tail.read(), ["four is longer than before"])
        self.assertTrue(self.tail.cut)
        self.tail.cut = False
        self.add("half")
        self.tail.read()
        self.add("x\n", "w")
        self.assertEqual(self.tail.read(), ["x"])                 # the old half line is gone
        self.tail.cut = False
        self.add("late\n")
        os.rename(self.path, self.path + ".1")                    # rotated by renaming
        self.add("new\n")
        self.assertEqual(self.tail.read(), ["late", "new"])
        self.assertFalse(self.tail.cut)                           # nothing was lost
        os.unlink(self.path)
        self.assertEqual(self.tail.read(), [])
        self.add("again\n")
        self.assertEqual(self.tail.read(), ["again"])

    def test_links_and_pipes_are_not_opened(self):
        self.add("x\n")
        os.rename(self.path, self.path + ".real")
        os.symlink(self.path + ".real", self.path)
        self.assertEqual(self.tail.read(), [])
        os.unlink(self.path)
        os.mkfifo(self.path)
        self.assertEqual(self.tail.read(), [])


class Names:
    def name(self, appid):
        return "Example Game"


class Storage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = self.tmp.name
        os.makedirs(self.t + "/wine")
        for k, v in (("NORN_WINE_FPS_DIR", self.t + "/wine"), ("NORN_FRAMES_STATE", self.t + "/state")):
            self.addCleanup(os.environ.__setitem__, k, os.environ[k])
            os.environ[k] = v
        self.now = [0.0]
        self.preloaded = True
        self.m = self.monitor()

    def monitor(self):
        return fl.Monitor(clock=lambda: self.now[0], names=Names(), preload=lambda: True,
                          features=lambda: {"core_split": True, "pause": False}, now=lambda: NOW,
                          happened=lambda key, since: self.preloaded)

    def play(self, lines, key=(100, 1)):
        self.m.tick({key: 12345})
        if lines is not None:
            with open(self.t + "/wine/12345.log", "a") as f:
                f.write("".join(x + "\n" for x in lines))
        self.now[0] += 60
        self.m.tick({key: 12345})
        if self.m.asking:
            self.m.asking.join()
        self.m.tick({})

    def stored(self):
        path = self.t + "/state/steam-12345.json"
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        return json.loads(read(path))["sessions"]

    def test_session_and_the_next_one(self):
        self.play(presents([10.0] * 4000))
        rec = self.stored()[0]
        self.assertEqual((rec["source"], rec["avg_fps"], rec["stutters"]), ("frametime", 100.0, 0))
        self.assertEqual(rec["features"], {"core_split": True, "cache_split": False, "pause": False, "preload": True,
                                           "preload_enabled": True})
        row = fl.rows()[0]
        self.assertEqual((row["name"], row["avg"], row["low1"], row["features"]),
                         ("Example Game", "100.0 fps", "100.0 fps", "core split, preload"))
        self.play(presents([20.0] * 2000, start=9000.0), key=(200, 2))     # the first run's lines are still there
        self.assertEqual(self.stored()[1]["avg_fps"], 50.0)

    def test_a_restarted_watcher_stores_nothing_twice(self):
        self.play(presents([10.0] * 4000))
        self.m = self.monitor()                                             # remembers nothing
        self.preloaded = False
        self.play(presents([20.0] * 2000, start=9000.0))
        self.assertEqual([s["avg_fps"] for s in self.stored()], [100.0, 50.0])
        self.assertEqual(fl.rows()[0]["features"], "core split, preload enabled")

    def test_the_gap_of_an_emptied_log_is_no_frame(self):
        self.m.tick({(1, 1): 12345})
        path = self.t + "/wine/12345.log"
        write(path, "".join(x + "\n" for x in presents([10.0] * 10)))
        self.m.tick({(1, 1): 12345})
        write(path, "".join(x + "\n" for x in presents([10.0] * 3, start=5000.5)))
        self.m.tick({(1, 1): 12345})
        stream = next(iter(self.m.sessions[(1, 1)].frames.streams.values()))
        self.assertEqual(stream.stats.frames, 13)

    def test_preload_is_seen_in_the_cache_summaries(self):
        rows = [{"key": "steam-12345+mo2-ab", "last_preload": {"at": 100, "bytes": 5}},
                {"key": "steam-777", "last_preload": {"at": 100, "bytes": 0}}]
        with mock.patch.object(fl.norn_cache, "summaries", lambda: rows):
            self.assertTrue(fl.preloaded("steam-12345", 90))
            self.assertFalse(fl.preloaded("steam-12345", 110))
            self.assertFalse(fl.preloaded("steam-1234", 90))
            self.assertFalse(fl.preloaded("steam-777", 90))

    def test_average_only_and_not_measured(self):
        self.play(fps_lines(40, 72.0))
        row = fl.rows()[0]
        self.assertEqual((row["avg"], row["low1"], row["stutters"]), ("72.0 fps", "-", "-"))
        self.assertIn("average only", row["note"])
        os.unlink(self.t + "/wine/12345.log")
        self.play([], key=(200, 2))
        self.assertEqual(fl.rows()[0]["avg"], "not measured")
        self.assertNotIn("avg_fps", self.stored()[1])

    def test_a_log_nothing_wrote_to_is_no_result(self):
        path = self.t + "/wine/12345.log"
        write(path, "".join(x + "\n" for x in presents([10.0] * 4000)))
        old = time.time() - 3600                                            # left behind by an earlier start
        os.utime(path, (old, old))
        self.play(None)
        self.assertFalse(os.path.exists(self.t + "/state"))

    def test_no_log_is_no_result(self):
        self.play(None)
        self.assertFalse(os.path.exists(self.t + "/state"))

    def test_keys(self):
        self.assertEqual(fl.game_key(12345), "steam-12345")
        self.assertTrue(fl.game_key(3000000000).startswith("shortcut-" if gp.is_non_steam("3000000000") else "steam-"))


@needs_tools
class LogTool(unittest.TestCase):
    def test_against_mangohud(self):
        ft = load("frame-times", "tools")
        with tempfile.TemporaryDirectory() as t:
            write(t + "/log", "\n".join(presents([10.0] * 4000)) + "\n")
            write(t + "/hud.csv", "os,cpu\nx,y\nfps,frametime,elapsed\n" + "100,10.0,1\n" * 500)
            shown = io.StringIO()
            with contextlib.redirect_stdout(shown):
                self.assertEqual(ft.main([t + "/log", "--mangohud", t + "/hud.csv"]), 0)
        self.assertIn("average: ours +0.0% from MangoHud's", shown.getvalue())


if __name__ == "__main__":
    unittest.main()
