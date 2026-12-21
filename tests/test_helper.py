"""Runs root/norn with ONCE=1 against a fake cgroup tree. Never touches real cgroups."""
import os
import stat
import subprocess
import tempfile
import time
import unittest

import _path
HELPER = os.path.join(_path.ROOT, "root", "norn")
UID = "4242"
GB = 1 << 30


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def read(path):
    with open(path) as f:
        return f.read().strip()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cg = self.tmp.name + "/cg"
        self.user = "%s/user.slice/user-%s.slice" % (self.cg, UID)
        self.usercg = "%s/user@%s.service" % (self.user, UID)
        self.gaming = self.usercg + "/gaming.slice"
        write(self.tmp.name + "/meminfo", "MemTotal:       %d kB\n" % (32 * GB // 1024))
        self.pgrep = self.tmp.name + "/pgrep"
        self.set_game(False)
        self.parents = [self.cg + "/user.slice", self.user, self.usercg]
        for p in self.parents:
            for f in ("memory.low", "cpu.weight", "cgroup.subtree_control"):
                write(p + "/" + f, "0")

    def tearDown(self):
        self.tmp.cleanup()

    def set_game(self, running):
        write(self.pgrep, "#!/bin/sh\nexit %d\n" % (0 if running else 1))
        os.chmod(self.pgrep, os.stat(self.pgrep).st_mode | stat.S_IXUSR)

    def with_gaming(self, mem=10 * GB, session=2 * GB):
        write(self.gaming + "/memory.current", str(mem))
        write(self.usercg + "/session.slice/memory.current", str(session))

    def add_guest(self, name, mem):
        write("%s/%s/memory.current" % (self.cg, name), str(mem))
        write("%s/%s/memory.low" % (self.cg, name), "0")
        write("%s/%s/cpu.weight" % (self.cg, name), "100")

    def env(self, **kw):
        e = dict(os.environ, CG=self.cg, MEMINFO=self.tmp.name + "/meminfo", PGREP=self.pgrep,
                 STATE_DIR=self.tmp.name + "/state", PROC=self.tmp.name + "/proc")
        e.pop("GAMER_UID", None)
        e.pop("ONCE", None)
        e.update(kw)
        return e

    def run_helper(self, *args):
        env = self.env(ONCE="1")
        return subprocess.run(["bash", HELPER] + list(args or [UID]), env=env, capture_output=True, text=True, timeout=30)


class HelperTest(Base):
    def test_requires_a_non_root_numeric_uid(self):
        for a in ([], ["0"], ["abc"], ["-1"]):
            r = self.run_helper(*a) if a else subprocess.run(
                ["bash", HELPER], env=dict(os.environ, CG=self.cg, ONCE="1"), capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, a)

    def test_no_gaming_slice_no_guests_resets_parents(self):
        for p in self.parents:
            write(p + "/memory.low", "123")
            write(p + "/cpu.weight", "900")
        r = self.run_helper()
        self.assertEqual(r.returncode, 0, r.stderr)
        for p in self.parents:
            self.assertEqual(read(p + "/memory.low"), "0")
            self.assertEqual(read(p + "/cpu.weight"), "100")
        self.assertFalse(os.path.exists(self.cg + "/qemu.slice"))      # nothing created for guests

    def test_gaming_slice_without_guests(self):
        self.with_gaming()
        r = self.run_helper()
        self.assertEqual(r.returncode, 0, r.stderr)
        for p in self.parents:
            self.assertEqual(read(p + "/memory.low"), str(12 * GB))
            self.assertEqual(read(p + "/cpu.weight"), "100")           # no game running

    def test_cpu_weight_rises_while_a_game_runs(self):
        self.with_gaming()
        self.set_game(True)
        self.run_helper()
        for p in self.parents:
            self.assertEqual(read(p + "/cpu.weight"), "1000")

    def test_protection_is_capped_below_reserve(self):
        self.with_gaming(mem=30 * GB)
        self.run_helper()
        self.assertEqual(read(self.usercg + "/memory.low"), str(24 * GB))     # 32 - 8 reserve

    def test_guests_are_protected_and_shrink_the_cap(self):
        self.with_gaming(mem=30 * GB)
        self.add_guest("qemu.slice", 6 * GB)
        self.add_guest("lxc", 2 * GB)
        r = self.run_helper()
        self.assertEqual(r.returncode, 0, r.stderr)
        for g in ("qemu.slice", "lxc"):
            self.assertEqual(read("%s/%s/memory.low" % (self.cg, g)), "max")
            self.assertEqual(read("%s/%s/cpu.weight" % (self.cg, g)), "300")
        self.assertEqual(read(self.usercg + "/memory.low"), str(16 * GB))     # 32 - 8 guests - 8 reserve

    def test_guests_without_gaming_slice_still_protected(self):
        self.add_guest("qemu.slice", GB)
        self.run_helper()
        self.assertEqual(read(self.cg + "/qemu.slice/memory.low"), "max")

    def test_term_restores_guests_and_parents(self):
        self.with_gaming()
        self.add_guest("qemu.slice", GB)
        env = self.env()
        pr = subprocess.Popen(["bash", HELPER, UID], env=env, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                if read(self.usercg + "/memory.low") != "0":
                    break
            except OSError:
                pass
            time.sleep(0.1)
        pr.terminate()
        pr.wait(timeout=10)
        self.assertEqual(read(self.usercg + "/memory.low"), "0")
        self.assertEqual(read(self.cg + "/qemu.slice/memory.low"), "0")
        self.assertEqual(read(self.cg + "/qemu.slice/cpu.weight"), "100")


class HelperStateTest(Base):
    def test_originals_survive_a_kill_and_reset_restores_them(self):
        self.with_gaming()
        self.add_guest("qemu.slice", GB)
        write(self.cg + "/qemu.slice/cpu.weight", "500")      # an admin-chosen value
        self.run_helper()
        self.assertEqual(read(self.cg + "/qemu.slice/cpu.weight"), "300")
        self.run_helper()                                      # restart after SIGKILL: our 300 must not be recorded
        r = self.run_helper("--reset", UID)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(read(self.cg + "/qemu.slice/cpu.weight"), "500")
        self.assertEqual(read(self.cg + "/qemu.slice/memory.low"), "0")
        self.assertFalse(os.path.exists(self.tmp.name + "/state/%s.state" % UID))
        for p in self.parents:
            self.assertEqual(read(p + "/memory.low"), "0")

    def test_reset_restores_vram_protection(self):
        self.with_gaming()
        write(self.cg + "/dmem.capacity", "drm/card0 1000\n")
        write(self.gaming + "/dmem.current", "drm/card0 500\n")
        write(self.gaming + "/dmem.low", "x")
        for p in self.parents:
            write(p + "/dmem.low", "x")
        self.run_helper()
        self.assertEqual(read(self.gaming + "/dmem.low"), "drm/card0 max")
        self.run_helper("--reset", UID)
        for p in self.parents + [self.gaming]:
            self.assertEqual(read(p + "/dmem.low"), "drm/card0 0")

    def test_reset_without_state_is_harmless(self):
        self.assertEqual(self.run_helper("--reset", UID).returncode, 0)


class HelperOomTest(Base):
    def test_guest_processes_in_qemu_slice_lose_the_inherited_score(self):
        write(self.cg + "/qemu.slice/vm1.scope/cgroup.procs", "501\n502\n")
        write(self.tmp.name + "/proc/501/oom_score_adj", "600")
        write(self.tmp.name + "/proc/502/oom_score_adj", "-500")
        write(self.tmp.name + "/proc/503/oom_score_adj", "600")      # not in qemu.slice: untouched
        self.add_guest("qemu.slice", GB)
        self.run_helper()
        self.assertEqual(read(self.tmp.name + "/proc/501/oom_score_adj"), "0")
        self.assertEqual(read(self.tmp.name + "/proc/502/oom_score_adj"), "-500")
        self.assertEqual(read(self.tmp.name + "/proc/503/oom_score_adj"), "600")


if __name__ == "__main__":
    unittest.main()
