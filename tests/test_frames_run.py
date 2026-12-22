"""Frame times end to end: the real norn-run starts a fake game that prints Wine-style lines on its standard error, and
the watcher's real frame monitor reads the file norn-run made and stores the result."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

import _path
import norn_common as gp
import norn_data
import norn_framelog as fl
from test_helper import wait_for
from test_launch import put

RUN = os.path.join(_path.ROOT, "src", "norn_launch.py")
APPID = 4242
# The game: PHASES blocks of frames STEP us apart, the first stamped AGO seconds before now (Wine's clock). Between
# blocks it waits for the test, so that the watcher reads in mid-session.
GAME = r'''import os, sys, time
ctl = os.environ["GAME_CTL"]
step, t = int(os.environ["STEP"]), time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW) // 1000 - int(os.environ["AGO"]) * 10 ** 6
with open(ctl + "/winedebug", "w") as f:
    f.write(os.environ.get("WINEDEBUG", ""))
for phase in range(int(os.environ["PHASES"])):
    for n in range(int(os.environ["FRAMES"])):
        t += step
        head = "%d.%06d:0128:012c:trace:" % divmod(t, 10 ** 6)
        sys.stderr.write(head + "frametime:win32u_vkQueuePresentKHR swapchain 0x7f00 hwnd 0x2004a\n")
        if n % 150 == 149:
            fps = 10 ** 6 / step
            sys.stderr.write(head + "fps:win32u_vkQueuePresentKHR 0x7f00 @ approx %.2ffps, total %.2ffps\n" % (fps, fps))
    sys.stderr.write("an ordinary line %d\n" % phase)
    sys.stderr.flush()
    open(ctl + "/done%d" % phase, "w").close()
    while not os.path.exists(ctl + "/go%d" % phase):
        time.sleep(0.01)
'''


class Names:
    def name(self, appid):
        return "Example Game"


@unittest.skipIf(fl.wine_now() < 700 * 10 ** 6, "the fake game's time stamps need ten minutes of uptime")
class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="norn-frames-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        t = self.tmp
        self.proton = t + "/GE-Proton10-1"
        put(self.proton + "/version", "1 GE-Proton10-1\n")
        put(self.proton + "/proton", "#!%s\n%s" % (sys.executable, GAME))
        put(self.proton + "/files/lib/wine/x86_64-unix/win32u.so", "")
        with open(self.proton + "/files/lib/wine/x86_64-unix/win32u.so", "wb") as f:
            f.write(b"\0\xffframetime\0")
        os.chmod(self.proton + "/proton", 0o755)
        # Stays as the game's parent, as Steam's reaper does. Deliberately not shaped like one (no "reaper", SteamLaunch or
        # AppId= argument): a Norn installed on this PC would take it for a game and register it with the real GameMode.
        put(t + "/parent", '#!/bin/sh\n"$@"\n')
        os.chmod(t + "/parent", 0o755)
        put(t + "/launch.json", '{"measure_frames": true}')
        for k, v in (("XDG_RUNTIME_DIR", t + "/run"), ("NORN_FRAMES_STATE", t + "/state")):
            self.addCleanup(self.restore, k, os.environ.get(k))
            os.environ[k] = v
        self.addCleanup(self.restore, "NORN_WINE_FPS_DIR", os.environ.pop("NORN_WINE_FPS_DIR", None))
        self.log = t + "/run/norn/wine-fps/%d.log" % APPID
        self.now = 0.0
        self.monitor = fl.Monitor(clock=lambda: self.now, names=Names(), preload=lambda: False,
                                  features=lambda: {}, happened=lambda key, since: False)
        self.runs = 0

    def restore(self, key, value):
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value

    def games(self, child):
        """What the watcher would hand to the monitor for a game: this test's parent process."""
        found = {}

        def look():
            found.update({(pid, p.start): APPID for pid, p in gp.scan().items() if pid == child.pid})
            return found
        self.assertTrue(wait_for(look))
        return found

    def play(self, frames, step, ago, phases=1, between=None, **env):
        """One start of the game under the watcher; returns (its WINEDEBUG, its standard error as passed on)."""
        self.runs += 1
        ctl = "%s/run%d" % (self.tmp, self.runs)
        os.makedirs(ctl)
        base = {k: v for k, v in os.environ.items()
                if k not in ("NORN_RUN_ACTIVE", "NORN_DISABLE", "WINEDEBUG", "PROTON_LOG", "WINE_CPU_TOPOLOGY")}
        base.update(SteamAppId=str(APPID), NORN_LAUNCH_CONFIG=self.tmp + "/launch.json", XDG_CACHE_HOME=self.tmp + "/cache",
                    GAME_CTL=ctl, FRAMES=str(frames), STEP=str(step), AGO=str(ago), PHASES=str(phases), **env)
        err = open(ctl + "/stderr", "wb")
        self.addCleanup(err.close)
        child = subprocess.Popen([self.tmp + "/parent", sys.executable, RUN,
                                  self.proton + "/proton", "waitforexitandrun", "game.exe"], env=base, stderr=err)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        games = self.games(child)
        self.assertEqual(list(games.values()), [APPID])
        for phase in range(phases):
            self.assertTrue(wait_for(lambda: os.path.exists(ctl + "/done%d" % phase), 20))
            measured = "+fps" in self.text(ctl + "/winedebug")
            if measured:                        # the filter has copied the block once its last line is there
                self.assertTrue(wait_for(lambda: self.text(ctl + "/stderr").count("an ordinary line") > phase))
            self.monitor.tick(games)
            if between:
                between(phase)
            open(ctl + "/go%d" % phase, "w").close()
        self.assertEqual(child.wait(20), 0)
        self.now += 60
        self.monitor.tick(games)
        self.monitor.tick({})
        return self.text(ctl + "/winedebug"), self.text(ctl + "/stderr")

    def text(self, path):
        try:
            with open(path, errors="replace") as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def stored(self):
        try:
            with open(self.tmp + "/state/steam-%d.json" % APPID) as f:
                return json.load(f)["sessions"]
        except FileNotFoundError:
            return []

    def test_rotation_a_second_launch_and_an_own_winedebug(self):
        rotated = []
        # 8000 frames of 10 ms are under 1 MiB, twice as many are over it
        debug, err = self.play(8000, 10000, 600, phases=2,
                               between=lambda phase: rotated.append(os.path.exists(self.log + ".1")))
        self.assertEqual(debug, "-all,+microsecs,+pid,+fps,+frametime")
        self.assertEqual(rotated, [False, True])
        self.assertGreater(os.path.getsize(self.log + ".1"), 1 << 20)
        self.assertNotIn(":trace:", err)
        self.assertIn("an ordinary line 1", err)
        first = self.stored()[0]
        self.assertEqual((first["source"], first["reason"]), ("frametime", "from every present call"))
        # every interval between the 16000 frames: nothing lost at the rotation, nothing counted twice
        self.assertEqual((first["frames"], first["avg_fps"], first["low1_fps"], first["stutters"]), (15999, 100.0, 100.0, 0))

        self.play(4000, 20000, 300)                                     # the same game again
        self.assertFalse(os.path.exists(self.log + ".1"))
        self.assertEqual([(s["frames"], s["avg_fps"]) for s in self.stored()], [(15999, 100.0), (3999, 50.0)])
        rows = norn_data.DirectData().cache()["frames"]
        self.assertEqual([(r["name"], r["avg"]) for r in rows], [("Example Game", "50.0 fps")])

        debug, err = self.play(100, 20000, 100, WINEDEBUG="+seh")       # not measured: the user's own output
        self.assertEqual(debug, "+seh")
        self.assertEqual(err.count(":trace:frametime:"), 100)
        self.assertFalse(os.path.exists(self.log))
        self.assertEqual(len(self.stored()), 2)


if __name__ == "__main__":
    unittest.main()
