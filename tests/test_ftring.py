"""The reader of Proton's frame-time interface, on files the tests write themselves as a writer would (one of them from
a thread of its own), and the monitor that uses it. Never touches /dev/shm."""
import contextlib
import io
import json
import os
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

import _path
import norn_cli
import norn_common as gp
import norn_framelog as fl
import norn_ftring as ft
from test_frames import Names
from test_helper import read


class Writer:
    """A ring file, laid out and published as the writer in Wine does it."""

    def __init__(self, directory, pid, capacity=2048, created=None, record_size=32, header_size=4096, head=0, **wrong):
        self.cap, self.rsize, self.hsize, self.head = capacity, record_size, header_size, head
        fields = dict(magic=ft.MAGIC, version=1, hsize=header_size, rsize=record_size, cap=capacity, clock=1, pid=pid,
                      created=time.monotonic_ns() if created is None else created)
        fields.update(wrong)
        tmp = "%s/.%d.tmp" % (directory, pid)
        self.path = "%s/%d" % (directory, pid)
        self.fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o644)
        os.ftruncate(self.fd, header_size + capacity * record_size)
        os.pwrite(self.fd, struct.pack("<8s6IQQI", fields["magic"], fields["version"], fields["hsize"], fields["rsize"],
                                       fields["cap"], fields["clock"], fields["pid"], fields["created"], 0, head), 0)
        os.rename(tmp, self.path)

    def present(self, t, surface=0x20010, flags=1):
        os.pwrite(self.fd, struct.pack("<QIII", t, 0, surface, flags),
                  self.hsize + (self.head & (self.cap - 1)) * self.rsize)
        self.head = (self.head + 1) & 0xFFFFFFFF
        os.pwrite(self.fd, struct.pack("<I", self.head), ft.HEAD_AT)

    def frames(self, n, ms, start=None, **kw):
        """n frames of ms milliseconds that end now (or begin at start, in ns)."""
        step = int(ms * 1e6)
        t = time.monotonic_ns() - step * n if start is None else start
        for i in range(n):
            self.present(t + i * step, **kw)

    def close(self):
        os.close(self.fd)


def dead_pid():
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = self.tmp.name
        self.dir = self.t + "/frametime"
        self.reader = ft.Reader(self.dir)
        self.pid = self.sleeper().pid

    def sleeper(self):
        p = subprocess.Popen(["sleep", "60"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def writer(self, pid=None, **kw):
        w = Writer(self.dir, pid or self.pid, **kw)
        self.addCleanup(w.close)
        return w

    def poll(self, *pids):
        return self.reader.poll(set(pids or [self.pid]))


class Directory(Base):
    def test_default_and_override(self):
        with mock.patch.dict(os.environ):
            del os.environ["PROTON_FRAMETIME_DIR"]
            self.assertEqual(ft.default_dir(), "/dev/shm/proton-frametime-%d" % os.getuid())
            os.environ["PROTON_FRAMETIME_DIR"] = self.dir
            self.assertEqual(ft.Reader().dir, self.dir)
            os.environ["PROTON_FRAMETIME_DIR"] = ""
            self.assertIsNone(ft.default_dir())
            r = ft.Reader()
            self.assertEqual((r.create(), r.poll({1}), r.remove()), (False, {}, True))

    def test_create_and_remove(self):
        self.assertTrue(self.reader.create())
        self.assertEqual(os.stat(self.dir).st_mode & 0o777, 0o700)
        self.assertTrue(self.reader.create())
        self.writer().present(1)
        open(self.dir + "/.77.tmp", "w").close()
        self.assertTrue(self.reader.remove())
        self.assertFalse(os.path.exists(self.dir))

    def test_other_names_and_links_stay(self):
        self.reader.create()
        victim = self.t + "/victim"
        with open(victim, "w") as f:
            f.write("keep")
        os.symlink(victim, self.dir + "/123")
        os.mkdir(self.dir + "/456")
        for name in ("notes", "12a", ".12", "12.tmp", "789"):
            open(self.dir + "/" + name, "w").close()
        self.assertFalse(self.reader.remove())
        self.assertEqual(sorted(os.listdir(self.dir)), sorted(["123", "456", "notes", "12a", ".12", "12.tmp"]))
        self.assertEqual(read(victim), "keep")

    def test_a_directory_that_is_not_ours_is_left_alone(self):
        real = self.t + "/real"
        os.mkdir(real, 0o700)
        open(real + "/5", "w").close()
        os.symlink(real, self.dir)
        self.assertFalse(self.reader.create())              # a link
        self.assertEqual(self.poll(5), {})
        self.assertTrue(self.reader.remove())
        self.assertEqual(os.listdir(real), ["5"])
        os.unlink(self.dir)
        os.rename(real, self.dir)
        os.chmod(self.dir, 0o777)                           # writable by others
        self.assertFalse(self.reader.create())
        self.assertTrue(self.reader.remove())
        self.assertEqual(os.listdir(self.dir), ["5"])


class Reading(Base):
    def setUp(self):
        super().setUp()
        self.reader.create()

    def test_new_records_only_and_read_only(self):
        w = self.writer()
        w.frames(10, 10, surface=7)
        os.chmod(w.path, 0o400)                             # a reader must not need to write
        new, lost = self.poll()[self.pid]
        self.assertEqual((len(new), lost, new[0][1], new[0][2]), (10, 0, 7, 1))
        self.assertEqual(self.poll(), {})
        w.present(time.monotonic_ns())
        self.assertEqual(len(self.poll()[self.pid][0]), 1)

    def test_lost_records_and_the_head_wrapping(self):
        t = time.monotonic_ns() - 10 ** 9
        w = self.writer(capacity=8, head=0xFFFFFFF0)
        self.poll()                                         # the 7 slots that may hold history, all empty
        for i in range(4):
            w.present(t + i)
        self.assertEqual(len(self.poll()[self.pid][0]), 4)
        for i in range(40):                                 # over the wrap, far more than the ring holds
            w.present(t + 100 + i)
        new, lost = self.poll()[self.pid]
        self.assertEqual((len(new), lost), (7, 33))         # the oldest slot may be being overwritten
        self.assertEqual(new[-1][0], t + 139)

    def test_sizes_come_from_the_header(self):
        self.writer(capacity=16, record_size=48, header_size=8192).frames(3, 10)
        self.assertEqual(len(self.poll()[self.pid][0]), 3)

    def test_bad_headers_and_short_files(self):
        for wrong in (dict(magic=b"PROTONXX"), dict(version=2), dict(clock=2), dict(pid=1), dict(cap=3), dict(cap=0),
                      dict(cap=1 << 30), dict(hsize=8), dict(rsize=16), dict(cap=4096)):
            with self.subTest(**{k: repr(v) for k, v in wrong.items()}):
                w = self.writer(**wrong)
                w.present(1)
                self.assertEqual(self.poll(), {})
                self.assertTrue(os.path.exists(w.path))     # its writer lives
                os.unlink(w.path)
        for size in (0, 10, 4096, 69631):
            w = self.writer()
            w.frames(5, 10)
            os.ftruncate(w.fd, size)
            self.assertEqual(self.poll(), {}, size)
            os.unlink(w.path)

    def test_a_file_shortened_after_the_header_was_read(self):
        w = self.writer()
        w.frames(5, 10)
        real = ft.header

        def shorten(*a):
            h = real(*a)
            os.ftruncate(w.fd, 4096)
            return h
        with mock.patch.object(ft, "header", shorten):
            self.assertEqual(self.poll(), {})

    def test_links_pipes_and_impossible_times(self):
        other = self.sleeper().pid
        w = self.writer(pid=other)
        w.frames(3, 10)
        name = "%s/%d" % (self.dir, self.pid)
        os.symlink(w.path, name)
        self.assertEqual(self.poll(), {})
        os.unlink(name)
        os.mkfifo(name)
        self.assertEqual(self.poll(), {})
        os.unlink(name)
        w = self.writer()
        for t in (0, time.monotonic_ns() + 10 ** 12, time.monotonic_ns()):
            w.present(t)
        self.assertEqual(len(self.poll()[self.pid][0]), 1)

    def test_only_wanted_processes_are_read(self):
        other = self.sleeper().pid
        self.writer(pid=other).frames(3, 10)
        self.assertEqual(self.poll(), {})
        self.assertEqual(len(self.poll(other)[other][0]), 3)

    def test_dead_and_reused_pids(self):
        gone = dead_pid()
        w = self.writer(pid=gone)
        w.frames(3, 10)
        self.assertEqual(len(self.poll(gone)[gone][0]), 3)  # its last records, then the file goes
        self.assertFalse(os.path.exists(w.path))
        old = self.writer(created=1)                        # made long before this process started
        old.frames(3, 10)
        self.assertEqual(self.poll(), {})
        self.assertFalse(os.path.exists(old.path))
        for pid in (dead_pid(), self.pid):
            open("%s/.%d.tmp" % (self.dir, pid), "w").close()
        self.poll()
        self.assertEqual(os.listdir(self.dir), [".%d.tmp" % self.pid])

    def test_a_file_made_again_starts_over(self):
        w = self.writer()
        w.frames(5, 10)
        self.poll()
        os.unlink(w.path)
        self.writer().frames(2, 10)
        self.assertEqual(len(self.poll()[self.pid][0]), 2)

    def test_a_writer_thread(self):
        w = self.writer(capacity=64)
        total, start = 20000, time.monotonic_ns() - 10 ** 9

        def write():
            for i in range(total):
                w.present(start + i, surface=i, flags=i)
                if i % 500 == 499:
                    time.sleep(0.001)

        self.poll()                                         # the empty ring, before the writer starts
        thread = threading.Thread(target=write)
        thread.start()
        got, lost = [], 0
        while True:
            done = not thread.is_alive()
            new, n = self.poll().get(self.pid, ([], 0))
            got += new
            lost += n
            if done:
                break
        thread.join()
        self.assertEqual(len(got) + lost, total)
        self.assertEqual([t - start for t, _s, _f in got], [s for _t, s, _f in got])        # no torn record
        self.assertEqual([s for _t, s, _f in got], sorted({s for _t, s, _f in got}))        # none twice


class Watching(Base):
    """The monitor on the interface's records, with a sleeping process as the game."""

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, XDG_RUNTIME_DIR=self.t + "/run", NORN_FRAMES_STATE=self.t + "/state",
                              NORN_WINE_FPS_DIR=self.t + "/wine", XDG_CACHE_HOME=self.t + "/cache")
        env.start()
        self.addCleanup(env.stop)
        os.mkdir(self.t + "/wine")
        self.now, self.on = [0.0], True
        self.m = fl.Monitor(clock=lambda: self.now[0], names=Names(), preload=lambda: False, features=lambda: {},
                            happened=lambda key, since: False, enabled=lambda: self.on, ring=self.reader)
        self.procs = gp.scan()
        self.key = (self.pid, self.procs[self.pid].start)

    def tick(self, games=True):
        self.m.tick({self.key: 12345} if games else {}, self.procs)

    def live(self):
        return fl.read_live()["12345"]

    def stored(self):
        return json.loads(read(self.t + "/state/steam-12345.json"))["sessions"]

    def child(self):
        """A second process of the same game."""
        pid = self.sleeper().pid
        self.procs = gp.scan()
        self.procs[pid].ppid = self.pid
        return pid

    def proton(self, mark, n):
        d = "%s/GE-Proton10-%d" % (self.t, n)
        os.makedirs(d + "/files/lib/wine/i386-unix")
        for path, data in ((d + "/proton", b""), (d + "/files/lib/wine/i386-unix/win32u.so", mark)):
            with open(path, "wb") as f:
                f.write(data)
        self.procs[self.pid].argv = ["reaper", d + "/proton", "waitforexitandrun", "game.exe"]

    def test_a_session_from_the_interface_alone(self):
        self.tick()
        self.assertEqual(os.stat(self.dir).st_mode & 0o777, 0o700)
        w = self.writer()
        start = time.monotonic_ns() - 71 * 10 ** 9
        w.frames(4000, 10, start=start)
        self.tick()                                          # the first read takes what the ring holds
        for at in (40, 55):                                  # then more arrives a second at a time
            w.frames(1500, 10, start=start + at * 10 ** 9)
            self.m.poll()
        self.assertEqual({k: self.live()[k] for k in ("state", "source", "avg_fps")},
                         {"state": "measured", "source": "frametime", "avg_fps": 100.0})
        self.now[0] = 60
        self.tick(games=False)
        rec = self.stored()[0]
        self.assertEqual((rec["source"], rec["avg_fps"], rec["low1_fps"]), ("frametime", 100.0, 100.0))
        self.assertIsNone(fl.read_live())

    def test_the_tuner_gets_every_frame_once_in_wines_clock(self):
        got = []
        self.m.sink = lambda key, window, t, dt: got.append((key, window, t, dt))
        self.tick()
        self.writer().frames(1000, 10)
        with open(self.t + "/wine/12345.log", "w") as f:            # the log has frames too: they must not count twice
            f.write("".join("%d.%06d:0020:0024:trace:frametime:wglSwapBuffers hdc 0000000000050021\n"
                            % divmod(fl.wine_now() - 10 ** 7 + i * 20000, 10 ** 6) for i in range(400)))
        self.tick()
        self.tick()
        self.assertEqual(len(got), 999)
        self.assertEqual({(k, w) for k, w, _t, _dt in got}, {(self.key, (self.pid, 0x20010))})
        self.assertTrue(all(abs(dt - 0.01) < 1e-5 for *_x, dt in got))
        self.assertLess(abs(got[-1][2] - fl.wine_now()), 5 * 10 ** 6)

    def test_shutdown_stops_the_writers(self):
        self.tick()
        self.writer().frames(100, 10)
        self.m.shutdown()
        self.assertFalse(os.path.exists(self.dir))

    def test_lost_records_are_reported_and_leave_no_long_frame(self):
        self.tick()
        w = self.writer()
        w.frames(2000, 10, start=time.monotonic_ns() - 80 * 10 ** 9)
        self.tick()
        w.frames(4000, 10, start=time.monotonic_ns() - 55 * 10 ** 9)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.m.poll()
        self.assertIn("records were lost", out.getvalue())
        self.assertEqual((self.live()["lost"], self.live()["stutters"], self.live()["low01_fps"]), (1953, 0, 100.0))

    def test_the_interface_wins_over_the_log(self):
        self.tick()
        with open(self.t + "/wine/12345.log", "w") as f:
            f.write("".join("%d.%06d:0020:0024:trace:frametime:wglSwapBuffers hdc 0000000000050021\n"
                            % divmod(fl.wine_now() - 10 ** 8 + i * 20000, 10 ** 6) for i in range(4000)))
        self.writer(capacity=8192).frames(4000, 10)
        self.tick()
        self.assertEqual(self.live()["avg_fps"], 100.0)
        self.now[0] = 60
        self.tick(games=False)
        self.assertEqual([(s["avg_fps"], s["frames"]) for s in self.stored()], [(100.0, 3999)])

    def test_the_window_drawing_most_now_is_the_game(self):
        self.tick()
        now = time.monotonic_ns()
        self.writer(capacity=8192).frames(4000, 20, start=now - 200 * 10 ** 9, surface=1)    # stopped long ago
        self.writer(pid=self.child(), capacity=8192).frames(4000, 8, start=now - 33 * 10 ** 9, surface=2)
        self.tick()
        self.assertEqual(self.live()["avg_fps"], 125.0)

    def test_processes_outside_the_game_are_ignored(self):
        self.tick()
        self.writer(pid=self.sleeper().pid).frames(100, 10)
        self.procs = gp.scan()
        self.tick()
        self.assertFalse(self.m.sessions[self.key].ring.streams)

    def test_states_of_a_game_without_numbers(self):
        self.tick()
        self.assertEqual(self.live(), {"state": "not_proton"})
        for n, (mark, state) in enumerate(((b"PROTONFT", "unavailable"), (b"\0PROTON_FRAMETIME_DIR\0", "waiting")), 1):
            self.m.sessions.clear()
            self.proton(mark, n)
            self.tick()
            self.assertEqual(self.live()["state"], state)

    def test_switched_off(self):
        self.tick()
        self.writer().frames(100, 10)
        self.on = False
        self.tick()
        self.assertFalse(os.path.exists(self.dir))
        self.assertIsNone(fl.read_live())
        os.mkdir(self.dir)                                  # another reader's: only the change to off removes
        self.tick()
        self.assertTrue(os.path.isdir(self.dir))

    def test_a_directory_that_stays_is_tried_again_and_not_read(self):
        self.tick()
        open(self.dir + "/notes", "w").close()
        self.on = False
        self.tick()
        self.assertEqual((self.m.on, self.m.leftover), (False, True))
        os.unlink(self.dir + "/notes")
        self.tick()
        self.assertFalse(os.path.exists(self.dir))

    def test_an_unreadable_switch_and_a_dry_run_change_nothing(self):
        def broken():
            raise ValueError("bad")
        fl.Monitor(enabled=broken, ring=self.reader).tick({})
        fl.Monitor(dry=True, enabled=lambda: True, ring=self.reader).tick({})
        self.assertFalse(os.path.exists(self.dir))
        self.reader.create()
        open("%s/.%d.tmp" % (self.dir, dead_pid()), "w").close()
        fl.Monitor(dry=True, enabled=lambda: True, ring=self.reader).tick({})
        self.assertEqual(len(os.listdir(self.dir)), 1)

    def test_a_reader_that_fails_does_not_stop_the_watcher(self):
        self.reader.poll = mock.Mock(side_effect=RuntimeError("x"))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.tick()
            self.tick()
        self.assertEqual(out.getvalue().count("interface error"), 1)


class Shown(unittest.TestCase):
    def test_texts(self):
        text = norn_cli.frames_text
        self.assertEqual(text({"state": "measured", "avg_fps": 60.0, "low1_fps": 45.0, "low01_fps": None,
                               "stutters": 2, "lost": 0}), "60.0 fps average, 1% low 45.0, 2 stutter(s)")
        self.assertEqual(text({"state": "measured", "avg_fps": 59.5}), "59.5 fps average")
        self.assertEqual(text({"state": "unavailable"}), "no frame times: this Proton does not provide them")

    def test_from_the_watchers_file(self):
        with tempfile.TemporaryDirectory() as t, mock.patch.dict(os.environ, XDG_RUNTIME_DIR=t,
                                                                 NORN_LAUNCH_CONFIG=t + "/launch.json"):
            self.assertEqual(norn_cli.game_frames(["5"]), {"5": {"state": "off"}})
            with open(t + "/launch.json", "w") as f:
                f.write('{"measure_frames": true}')
            self.assertEqual(norn_cli.game_frames(["5"]), {"5": {"state": "no_data"}})
            os.mkdir(t + "/norn")
            for age, want in ((0, "waiting"), (100, "no_data")):
                with open(t + "/norn/frames-now.json", "w") as f:
                    json.dump({"at": time.monotonic() - age, "games": {"5": {"state": "waiting"}}}, f)
                self.assertEqual(norn_cli.game_frames(["5"])["5"]["state"], want)


if __name__ == "__main__":
    unittest.main()
