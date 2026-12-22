"""What is in effect for a running game, on a fake /proc; NTsync and BORE health rows."""
import os
import shutil
import tempfile
import unittest

import _path
import norn_common as gp
import norn_health as nh
import norn_verify as nv


def put(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(text if isinstance(text, bytes) else text.encode())


class Verify(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="norn-verify-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.proc = self.root + "/proc"
        self.proton = self.root + "/GE-Proton10-34"
        put(self.proton + "/proton", "")
        put(self.proton + "/version", "1 GE-Proton10-34\n")
        put(self.proton + "/files/bin/wineserver", b"\x7fELF /dev/ntsync ")
        self.add(100, 1, "reaper", ["/s/reaper", "SteamLaunch", "AppId=5", "--", self.proton + "/proton", "run"])
        self.add(101, 100, "python3", ["python3", self.proton + "/proton", "waitforexitandrun", "g.exe"])
        self.add(102, 100, "wineserver", ["wineserver"])
        self.add(103, 101, "g.exe", ["Z:\\g.exe"])

    def add(self, pid, ppid, comm, argv):
        d = "%s/%d" % (self.proc, pid)
        put(d + "/stat", "%d (%s) S %d %s\n" % (pid, comm, ppid, " ".join(["0"] * 30)))
        put(d + "/cmdline", "\0".join(argv) + "\0")
        put(d + "/maps", "")
        put(d + "/environ", "A=1\0")
        os.makedirs(d + "/fd")

    def report(self, query=lambda pid: 2):
        return nv.game_report(gp.scan(proc=self.proc), 100, query, self.proc, self.root)

    def test_ntsync_in_effect(self):
        for target in nv.NTSYNC_FDS:
            os.symlink(target, self.proc + "/103/fd/7")
            r = self.report()
            self.assertEqual(r["sync"], (nv.ON, "NTsync"))
            self.assertEqual((r["proton"], r["gamemode"][0], r["appid"]), ("GE-Proton10-34", nv.ON, "5"))
            os.unlink(self.proc + "/103/fd/7")

    def test_reasons(self):
        put(self.proc + "/103/maps", "7f-8f rw-s 0 00:1a 1 /dev/shm/wine-1a2b-fsync\n")
        state, why = self.report()["sync"]
        self.assertEqual(state, nv.OFF)
        self.assertIn("no /dev/ntsync", why)
        self.assertIn("fsync", why)
        put(self.root + "/dev/ntsync", "")
        put(self.proc + "/101/environ", "PROTON_NO_NTSYNC=1\0")
        self.assertIn("PROTON_NO_NTSYNC", self.report()["sync"][1])
        put(self.proc + "/101/environ", "A=1\0")
        looked, real = [], nv.environ_of
        self.addCleanup(setattr, nv, "environ_of", real)
        nv.environ_of = lambda pid, proc: looked.append(pid) or real(pid, proc)
        for pid in (102, 103):                          # the game and wineserver are never looked into
            put(self.proc + "/%d/environ" % pid, "PROTON_NO_NTSYNC=1\0")
        self.assertNotIn("PROTON_NO_NTSYNC", self.report()["sync"][1])
        self.assertEqual(looked, [101])
        put(self.proton + "/files/bin/wineserver", b"\x7fELF")
        self.assertIn("no NTsync support", self.report()["sync"][1])

    def test_health_status_for_native_games_and_old_builds(self):
        h = nh.Health(self.root)
        h.gm_query = lambda: lambda pid: 2
        put(self.proton + "/files/bin/wineserver", b"\x7fELF")
        r, = h.running_games()
        self.assertEqual(r["status"], nh.INFO)
        self.assertIn("no NTsync support", r["found"])
        for pid in (101, 102, 103):
            shutil.rmtree("%s/%d" % (self.proc, pid))
        put(self.proc + "/100/cmdline", "/s/reaper\0SteamLaunch\0AppId=5\0--\0/games/native\0")
        self.add(104, 100, "native", ["/games/native"])
        r, = h.running_games()
        self.assertEqual(r["status"], nh.OK)
        self.assertNotIn("NTsync", r["found"])

    def test_unknown_and_gamemode(self):
        shutil.rmtree(self.proc + "/102")
        self.assertEqual(self.report()["sync"][0], nv.UNKNOWN)
        self.assertEqual(self.report(None)["gamemode"][0], nv.UNKNOWN)
        self.assertEqual(self.report(lambda pid: 0)["gamemode"][0], nv.OFF)
        self.assertEqual(self.report(lambda pid: 2 if pid == 103 else 1)["gamemode"][0], nv.ON)
        self.assertEqual(self.report(lambda pid: 1 / 0)["gamemode"][0], nv.UNKNOWN)

    def test_health_rows(self):
        h = nh.Health(self.root)
        h.gm_query = lambda: lambda pid: 0
        r, = h.running_games()
        self.assertEqual((r["id"], r["status"]), ("game-5", nh.ATTENTION))
        self.assertEqual(h.bore()["status"], nh.INFO)
        for v, st in (("0", nh.ATTENTION), ("1", nh.OK)):
            put(self.proc + "/sys/kernel/sched_bore", v + "\n")
            self.assertEqual(h.bore()["status"], st)
        self.assertEqual(h.ntsync_boot()["status"], nh.NA)
        put(self.proc + "/sys/kernel/osrelease", "9.9\n")
        put(self.root + "/lib/modules/9.9/modules.dep", "kernel/drivers/misc/ntsync.ko.zst:\n")
        self.assertIn("modprobe ntsync", h.ntsync()["todo"])
        self.assertEqual(h.ntsync_boot()["status"], nh.ATTENTION)
        put(self.root + "/etc/modules-load.d/n.conf", "ntsync\n")
        self.assertEqual(h.ntsync_boot()["status"], nh.OK)
        put(self.root + "/lib/modules/9.9/modules.builtin", "kernel/drivers/misc/ntsync.ko\n")
        self.assertIn("built into", h.ntsync_boot()["found"])


if __name__ == "__main__":
    unittest.main()
