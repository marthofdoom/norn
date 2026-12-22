"""Game mode in root/norn: config, core split, L3, pause, restore on every exit path. Fake trees only."""
import importlib.machinery
import json
import importlib.util
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest

import _path
from test_helper import Base, UID, HELPER, GB, read, wait_for, write

CONF_ON = "CORE_SPLIT=on\nCACHE_SPLIT=off\nPAUSE=\"\"\n"


def load_helper_module():
    loader = importlib.machinery.SourceFileLoader("norn_helper", HELPER)
    spec = importlib.util.spec_from_loader("norn_helper", loader)
    mod = importlib.util.module_from_spec(spec)
    os.environ.setdefault("CG", "/nonexistent")
    loader.exec_module(mod)
    return mod


class GameBase(Base):
    SLICES = ("system.slice", "qemu.slice", "lxc")

    def setUp(self):
        super().setUp()
        self.build_cpus(8, 2)
        for s in self.SLICES:
            write("%s/%s/cpuset.cpus" % (self.cg, s), "0-15\n")
        for s in ("app.slice", "background.slice"):
            write("%s/%s/cpuset.cpus" % (self.usercg, s), "")
        write(self.gaming + "/cpuset.cpus", "0-15\n")             # never touched
        write(self.cg + "/system.slice/child.service/cpuset.cpus", "0-15\n")   # child: never touched

    def build_cpus(self, cores, smt, shared=True):
        n = cores * smt
        s = self.tmp.name + "/sys/devices/system/cpu"
        write(s + "/online", "0-%d\n" % (n - 1))
        for c in range(n):
            write("%s/cpu%d/topology/core_id" % (s, c), "%d\n" % (c % cores))
            write("%s/cpu%d/topology/physical_package_id" % (s, c), "0\n")
            write("%s/cpu%d/cache/index3/level" % (s, c), "3\n")
            write("%s/cpu%d/cache/index3/shared_cpu_list" % (s, c), ("0-%d" % (n - 1) if shared else "%d" % c) + "\n")

    def cpus(self, rel):
        return read("%s/%s/cpuset.cpus" % (self.cg, rel))

    def user_cpus(self, s):
        return read("%s/%s/cpuset.cpus" % (self.usercg, s))

    def applied(self):
        return self.cpus("system.slice") != "0-15"


class ConfTest(GameBase):
    def check_off(self, **env):
        self.set_game(True)
        r = self.run_helper(**env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.cpus("system.slice"), "0-15")
        return r.stdout

    def test_no_file_means_everything_off(self):
        self.assertEqual(self.check_off(), "")

    def test_refused_files(self):
        self.write_conf(CONF_ON, 0o664)                                   # group writable
        self.assertIn("refusing", self.check_off())
        self.write_conf(CONF_ON, 0o666)
        self.assertIn("refusing", self.check_off())
        self.write_conf(CONF_ON, 0o644)
        self.assertIn("refusing", self.check_off(CONF_OWNER=str(os.getuid() + 1)))      # not owned by root
        os.unlink(self.conf)
        write(self.tmp.name + "/real.conf", CONF_ON)
        os.chmod(self.tmp.name + "/real.conf", 0o644)
        os.symlink(self.tmp.name + "/real.conf", self.conf)                 # not a regular file
        self.assertIn("refusing", self.check_off())
        os.unlink(self.conf)
        os.mkdir(self.conf)
        self.assertIn("refusing", self.check_off())

    def test_a_valid_file_is_accepted(self):
        self.write_conf(CONF_ON)
        self.set_game(True)
        self.run_helper()
        self.assertEqual(self.cpus("system.slice"), "0-1,8-9")

    def test_unknown_keys_and_bad_values_are_logged_once_and_off(self):
        self.write_conf("FOO=1\nCORE_SPLIT=yes\nCACHE_SPLIT=maybe\nBACKGROUND_CPUS=0-x\nBACKGROUND_CACHE_WAYS=-3\n"
                        "$(touch %s/pwned)\nCORE_SPLIT=yes\n" % self.tmp.name)
        out = self.check_off()
        self.assertEqual(out.count("unknown key"), 1)
        self.assertEqual(out.count("CORE_SPLIT must be on or off"), 1)       # repeated line: logged once
        self.assertIn("CACHE_SPLIT must be on or off", out)
        self.assertIn("BACKGROUND_CPUS", out)
        self.assertIn("BACKGROUND_CACHE_WAYS", out)
        self.assertFalse(os.path.exists(self.tmp.name + "/pwned"))

    def test_conf_is_never_executed(self):
        self.write_conf("CORE_SPLIT=on\nPAUSE=\"$(touch %s/pwned)\"\n`touch %s/pwned2`\n" % (self.tmp.name, self.tmp.name))
        self.set_game(True)
        self.run_helper()
        self.assertFalse(os.path.exists(self.tmp.name + "/pwned"))
        self.assertFalse(os.path.exists(self.tmp.name + "/pwned2"))


class CoreSplitTest(GameBase):
    def test_apply_and_restore_when_the_game_ends(self):
        self.write_conf(CONF_ON)
        self.set_game(True)
        pr = self.start()
        # the helper changes one group after another: wait for each
        self.assertTrue(wait_for(lambda: self.applied() and self.user_cpus("app.slice") == "0-1,8-9"
                                 and self.user_cpus("background.slice") == "0-1,8-9"))
        self.assertEqual(self.cpus("system.slice/child.service"), "0-15")      # children untouched
        self.assertEqual(read(self.gaming + "/cpuset.cpus"), "0-15")           # gaming.slice untouched
        self.assertEqual(self.cpus("qemu.slice"), "0-15")                       # guests untouched by default
        self.assertEqual(self.cpus("lxc"), "0-15")
        self.set_game(False)
        self.assertTrue(wait_for(lambda: self.cpus("system.slice") == "0-15" and self.user_cpus("app.slice") == ""
                                 and self.user_cpus("background.slice") == ""))      # empty originals restored
        self.stop(pr)
        self.assertFalse(os.path.exists(self.tmp.name + "/state/%s.state" % UID))

    def test_split_guests_moves_qemu_and_lxc(self):
        self.write_conf(CONF_ON + "SPLIT_GUESTS=on\n")
        self.set_game(True)
        self.run_helper()
        self.assertEqual(self.cpus("qemu.slice"), "0-1,8-9")
        self.assertEqual(self.cpus("lxc"), "0-1,8-9")
        self.run_helper("--reset", UID)
        self.assertEqual(self.cpus("qemu.slice"), "0-15")

    def test_empty_original_is_restored_as_an_empty_line(self):
        self.write_conf(CONF_ON)
        self.set_game(True)
        self.run_helper()
        self.assertEqual(self.user_cpus("app.slice"), "0-1,8-9")
        self.run_helper("--reset", UID)
        with open(self.usercg + "/app.slice/cpuset.cpus") as f:
            self.assertEqual(f.read(), "\n")

    def test_a_value_changed_by_someone_else_is_not_overwritten(self):
        self.write_conf(CONF_ON)
        self.set_game(True)
        pr = self.start()
        self.assertTrue(wait_for(self.applied))
        write(self.cg + "/system.slice/cpuset.cpus", "2-5\n")                  # someone else
        self.set_game(False)
        self.assertTrue(wait_for(lambda: self.user_cpus("app.slice") == ""))
        self.stop(pr)
        self.assertEqual(self.cpus("system.slice"), "2-5")

    def test_crash_then_restart_restores_before_anything_else(self):
        self.write_conf(CONF_ON)
        self.set_game(True)
        pr = self.start()
        self.assertTrue(wait_for(self.applied))
        pr.kill()
        pr.wait()
        self.assertTrue(self.applied())                                        # a kill leaves it applied
        self.set_game(False)
        self.run_helper()                                                      # the next start puts it back
        self.assertEqual(self.cpus("system.slice"), "0-15")
        self.assertEqual(self.user_cpus("app.slice"), "")

    def test_term_restores(self):
        self.write_conf(CONF_ON)
        self.set_game(True)
        pr = self.start()
        self.assertTrue(wait_for(self.applied))
        self.stop(pr)
        self.assertEqual(self.cpus("system.slice"), "0-15")

    def test_empty_original_falls_back_to_the_online_list_when_the_kernel_refuses_empty(self):
        self.write_conf(CONF_ON)
        self.set_game(True)
        self.run_helper()
        self.assertEqual(self.user_cpus("app.slice"), "0-1,8-9")
        self.run_helper("--reset", UID, EMPTY_CPUSET_FAILS="1")
        self.assertEqual(self.user_cpus("app.slice"), "0-15")                  # restored, not left on the split
        self.assertFalse(os.path.exists(self.tmp.name + "/state/%s.state" % UID))

    def test_a_failed_restore_is_kept_and_retried(self):
        self.write_conf(CONF_ON)
        self.set_game(True)
        self.run_helper()
        os.chmod(self.cg + "/system.slice/cpuset.cpus", 0o444)               # cannot be written now
        if os.geteuid() == 0:
            self.skipTest("root ignores file modes")
        r = self.run_helper("--reset", UID)
        self.assertIn("could not restore", r.stdout)
        self.assertTrue(os.path.exists(self.tmp.name + "/state/%s.state" % UID))
        os.chmod(self.cg + "/system.slice/cpuset.cpus", 0o644)
        self.run_helper("--reset", UID)
        self.assertEqual(self.cpus("system.slice"), "0-15")
        self.assertFalse(os.path.exists(self.tmp.name + "/state/%s.state" % UID))

    def test_nothing_is_changed_when_the_state_cannot_be_saved(self):
        self.write_conf(CONF_ON + 'PAUSE="system:a.service"\n')
        write(self.cg + "/system.slice/a.service/cgroup.freeze", "0\n")
        self.add_guest("qemu.slice", GB)
        write(self.tmp.name + "/blocker", "")
        r = self.run_helper(STATE_DIR=self.tmp.name + "/blocker/state")
        self.assertIn("cannot write state", r.stdout)
        self.assertEqual(self.cpus("system.slice"), "0-15")
        self.assertEqual(read(self.cg + "/system.slice/a.service/cgroup.freeze"), "0")
        self.assertEqual(read(self.cg + "/qemu.slice/cpu.weight"), "100")

    def test_a_group_left_on_the_background_list_without_a_record_is_cleared_at_start_and_reset(self):
        self.write_conf(CONF_ON)
        write(self.cg + "/system.slice/cpuset.cpus", "0-1,8-9\n")             # state was lost
        write(self.usercg + "/app.slice/cpuset.cpus", "0-1,8-9\n")
        r = self.run_helper("--reset", UID)
        self.assertEqual(self.cpus("system.slice"), "")
        self.assertIn("cleared", r.stdout)
        r = self.run_helper()                                                   # also at a normal start
        self.assertEqual(self.user_cpus("app.slice"), "")
        write(self.cg + "/system.slice/cpuset.cpus", "0-1,8-9\n")
        self.run_helper("--reset", UID, EMPTY_CPUSET_FAILS="1")
        self.assertEqual(self.cpus("system.slice"), "0-15")
        write(self.cg + "/system.slice/cpuset.cpus", "2-5\n")                 # someone else's value: left
        self.run_helper("--reset", UID)
        self.assertEqual(self.cpus("system.slice"), "2-5")

    def test_hand_set_values_are_left_alone_unless_the_core_split_is_on(self):
        hand = "0-1,8-9"
        for conf in (None, "CORE_SPLIT=off\n"):
            if conf:
                self.write_conf(conf)
            for s in ("system.slice", "qemu.slice"):
                write("%s/%s/cpuset.cpus" % (self.cg, s), hand + "\n")
            write(self.usercg + "/app.slice/cpuset.cpus", hand + "\n")
            self.run_helper()
            self.run_helper("--reset", UID)
            pr = self.start()
            time.sleep(0.4)
            self.stop(pr)
            self.assertEqual((self.cpus("system.slice"), self.cpus("qemu.slice"), self.user_cpus("app.slice")),
                             (hand, hand, hand), conf)

    def test_guests_are_cleared_only_with_split_guests_and_not_when_systemd_sets_allowed_cpus(self):
        write(self.cg + "/qemu.slice/cpuset.cpus", "0-1,8-9\n")
        write(self.cg + "/system.slice/cpuset.cpus", "0-1,8-9\n")
        self.write_conf(CONF_ON)
        self.run_helper("--reset", UID)
        self.assertEqual(self.cpus("system.slice"), "")
        self.assertEqual(self.cpus("qemu.slice"), "0-1,8-9")                    # guests: SPLIT_GUESTS is off
        self.write_conf(CONF_ON + "SPLIT_GUESTS=on\n")
        write(self.cg + "/system.slice/cpuset.cpus", "0-1,8-9\n")
        stub = self.tmp.name + "/systemctl"
        write(stub, '#!/bin/sh\ncase "$4$5" in *system.slice*) echo 0-3;; esac\n')
        os.chmod(stub, 0o755)
        self.run_helper("--reset", UID, SYSTEMCTL=stub)
        self.assertEqual(self.cpus("system.slice"), "0-1,8-9")                  # AllowedCPUs set: the admin's value
        self.assertEqual(self.cpus("qemu.slice"), "")

    def test_a_burst_of_term_never_hangs_and_always_restores(self):
        self.write_conf(CONF_ON + 'PAUSE="system:a.service"\n')
        write(self.cg + "/system.slice/a.service/cgroup.freeze", "0\n")
        self.set_game(True)
        for i in range(40):
            pr = self.start()
            pr.stdout.readline()                      # "running": handlers are in place (a signal during Python's own
            time.sleep((i % 8) * 0.03)                #  start-up is outside what the helper can catch)
            for _ in range(5):
                try:
                    pr.send_signal(signal.SIGTERM if i % 2 else signal.SIGINT)
                except ProcessLookupError:
                    break
            pr.communicate(timeout=10)
            self.assertEqual(read(self.cg + "/system.slice/a.service/cgroup.freeze"), "0", i)
            self.assertEqual(self.cpus("system.slice"), "0-15", i)
            self.assertEqual(self.user_cpus("app.slice"), "", i)
            self.assertFalse(os.path.exists(self.tmp.name + "/state/%s.state" % UID), i)

    def test_reset_finishes_when_signalled(self):
        self.write_conf(CONF_ON)
        self.set_game(True)
        self.run_helper()
        pr = subprocess.Popen([sys.executable, "-I", HELPER, "--reset", UID], env=self.env(), stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True)
        self.procs.append(pr)
        for _ in range(3):
            pr.send_signal(signal.SIGTERM)
        pr.communicate(timeout=10)
        self.assertIn(pr.returncode, (0, -signal.SIGTERM))                      # only a signal before the mask exists
        self.run_helper("--reset", UID)
        self.assertEqual(self.cpus("system.slice"), "0-15")

    def test_a_group_without_a_cpuset_file_is_logged_once_and_skipped(self):
        self.write_conf(CONF_ON)
        os.unlink(self.cg + "/system.slice/cpuset.cpus")
        self.set_game(True)
        pr = self.start()
        self.assertTrue(wait_for(lambda: self.user_cpus("app.slice") == "0-1,8-9"))
        time.sleep(0.5)
        out = self.stop(pr)
        self.assertEqual(out.count("system.slice has no cpuset.cpus"), 1)

    def controllers(self):
        paths = [self.cg, self.cg + "/user.slice", self.user, self.usercg]
        for q in paths:
            write(q + "/cgroup.subtree_control", "memory pids\n")
        return paths

    def test_the_cpuset_controller_is_enabled_in_the_root_and_the_users_parents(self):
        paths = self.controllers()
        self.write_conf(CONF_ON)
        self.set_game(True)
        self.run_helper()
        for q in paths:
            self.assertEqual(read(q + "/cgroup.subtree_control"), "+cpuset", q)

    def test_nothing_is_enabled_when_the_core_split_is_off_or_no_game_runs(self):
        paths = self.controllers()
        self.write_conf("CORE_SPLIT=off\n")
        self.set_game(True)
        self.run_helper()
        self.write_conf(CONF_ON)
        self.set_game(False)
        self.run_helper()
        for q in paths:
            self.assertNotIn("cpuset", read(q + "/cgroup.subtree_control"), q)

    def test_a_missing_cpuset_controller_is_named_in_the_status(self):
        self.controllers()
        self.write_conf(CONF_ON)
        for s in self.SLICES:
            os.unlink("%s/%s/cpuset.cpus" % (self.cg, s))
        for s in ("app.slice", "background.slice"):
            os.unlink("%s/%s/cpuset.cpus" % (self.usercg, s))
        self.set_game(True)
        self.run_helper()
        core = json.loads(read("%s/state/%s.status" % (self.tmp.name, UID)))["features"]["core_split"]
        self.assertFalse(core["applied"])
        self.assertEqual(core["reason"], "cpuset controller not enabled")

    def test_auto_needs_six_cores_in_one_l3(self):
        self.write_conf(CONF_ON)
        self.set_game(True)
        self.build_cpus(4, 2)
        self.assertIn("unsupported: fewer than 6 physical cores", self.run_helper().stdout)
        self.assertEqual(self.cpus("system.slice"), "0-15")
        self.build_cpus(8, 2, shared=False)
        self.assertIn("unsupported: the CPUs do not share a single L3", self.run_helper().stdout)
        self.assertEqual(self.cpus("system.slice"), "0-15")

    def test_manual_list_is_validated(self):
        self.set_game(True)
        for bad in ("0-20", "0-12", "", "9,3-1"):          # offline cpu, leaves only 3, empty, reversed
            self.write_conf("CORE_SPLIT=on\nBACKGROUND_CPUS=%s\n" % bad)
            r = self.run_helper()
            self.assertEqual(self.cpus("system.slice"), "0-15", bad)
            self.assertTrue("rejected" in r.stdout or "BACKGROUND_CPUS" in r.stdout, bad)
        self.write_conf("CORE_SPLIT=on\nBACKGROUND_CPUS=0-3\n")
        self.run_helper()
        self.assertEqual(self.cpus("system.slice"), "0-3")


class Resctrl(GameBase):
    def setUp(self):
        super().setUp()
        self.rc = self.tmp.name + "/resctrl"
        self.log = self.tmp.name + "/mountlog"
        self.make_resctrl(ways="ffff", min_bits=1)
        self.write_conf("CORE_SPLIT=on\nCACHE_SPLIT=on\n")
        write(self.gaming + "/app.scope/cgroup.threads", "11\n12\n")
        write(self.usercg + "/session.slice/cgroup.threads", "21\n")
        self.set_game(True)

    def make_resctrl(self, ways, min_bits, domains=("0", "1")):
        # the kernel's format: right-aligned lines, MB first
        write(self.rc + "/schemata", "    MB:0=2048;1=2048\n    L3:%s\n" % ";".join("%s=%s" % (d, ways) for d in domains))
        write(self.rc + "/info/L3/cbm_mask", ways + "\n")
        write(self.rc + "/info/L3/min_cbm_bits", "%d\n" % min_bits)
        write(self.rc + "/info/last_cmd_status", "ok\n")

    def stub(self, name, body):
        p = self.tmp.name + "/" + name
        write(p, "#!/bin/sh\n" + body)
        os.chmod(p, 0o755)
        return p

    def groups(self):
        return sorted(n for n in os.listdir(self.rc) if n.startswith("norn-") and os.path.isdir(self.rc + "/" + n))

    def test_plan_for_16_ways_and_min_bits(self):
        h = load_helper_module()
        self.assertEqual(h.l3_plan("auto", 0xffff, 1), (0xffff, 0x3, 2))          # 1/8 of 16, at least 2
        self.assertEqual(h.l3_plan("auto", 0xffff, 4), (0xffff, 0xf, 4))          # at least min_cbm_bits
        self.assertEqual(h.l3_plan("auto", 0xfffff, 1)[2], 2)                     # 20 ways: 2
        self.assertEqual(h.l3_plan("auto", 0xffffffff, 1)[2], 4)                  # 32 ways: 4
        self.assertEqual(h.l3_plan("5", 0xffff, 1)[1], 0x1f)
        self.assertIsNone(h.l3_plan("16", 0xffff, 1)[0])                          # would leave games nothing
        self.assertIsNone(h.l3_plan("1", 0xffff, 4)[0])                           # below min_cbm_bits

    def test_groups_schemata_cpus_and_tasks(self):
        write(self.rc + "/norn-game/tasks", "11\n")
        self.run_helper()
        self.assertEqual(read(self.rc + "/norn-game/schemata"), "L3:0=ffff;1=ffff")
        self.assertEqual(read(self.rc + "/norn-background/schemata"), "L3:0=3;1=3")
        self.assertEqual(read(self.rc + "/norn-background/cpus_list"), "0-1,8-9")
        self.assertEqual(read(self.rc + "/norn-game/tasks").split(), ["11", "12", "21"])   # 11 not written twice
        self.assertNotIn("MB", read(self.rc + "/norn-game/schemata") + read(self.rc + "/norn-background/schemata"))
        self.assertIn("MB:0=2048", read(self.rc + "/schemata"))                       # root group untouched

    def test_min_cbm_bits_widens_the_background_part(self):
        self.make_resctrl("ffff", 4)
        self.run_helper()
        self.assertEqual(read(self.rc + "/norn-background/schemata"), "L3:0=f;1=f")

    def test_teardown_when_the_game_ends_keeps_a_mount_we_did_not_make(self):
        umount = self.stub("umount", 'echo umount >> "%s"\n' % self.log)
        pr = self.start(UMOUNT_CMD=umount)
        self.assertTrue(wait_for(lambda: self.groups() == ["norn-background", "norn-game"]))
        self.set_game(False)
        self.assertTrue(wait_for(lambda: self.groups() == []))
        self.stop(pr)
        self.assertFalse(os.path.exists(self.log))                                   # still mounted, not ours

    def test_mounts_and_unmounts_only_when_we_mounted(self):
        for f in ("schemata", "info"):                                                # not mounted: empty directory
            os.rename(self.rc + "/" + f, self.tmp.name + "/saved_" + f)
        mount = self.stub("mount", 'echo mount >> "%s"\ncp "%s/saved_schemata" "%s/schemata"\n'
                                   'cp -r "%s/saved_info" "%s/info"\n' % (self.log, self.tmp.name, self.rc, self.tmp.name, self.rc))
        umount = self.stub("umount", 'echo umount >> "%s"\nrm -rf "%s/schemata" "%s/info"\n' % (self.log, self.rc, self.rc))
        pr = self.start(MOUNT_CMD=mount, UMOUNT_CMD=umount)
        self.assertTrue(wait_for(lambda: len(self.groups()) == 2))
        self.set_game(False)
        self.assertTrue(wait_for(lambda: self.groups() == []))
        self.assertTrue(wait_for(lambda: read(self.log).split() == ["mount", "umount"]))
        self.stop(pr)

    def test_a_foreign_group_leaves_resctrl_alone(self):
        os.mkdir(self.rc + "/other-tool")
        r = self.run_helper()
        self.assertEqual(self.groups(), [])
        self.assertIn("other control groups", r.stdout)
        self.assertEqual(self.cpus("system.slice"), "0-1,8-9")                      # the core split still works

    def test_a_foreign_group_after_our_mount_is_left_mounted(self):
        umount = self.stub("umount", 'echo umount >> "%s"\n' % self.log)
        mount = self.stub("mount", 'mkdir "%s/other-tool"\n' % self.rc)
        os.rename(self.rc + "/schemata", self.tmp.name + "/s")
        self.stub("x", "")
        write(self.tmp.name + "/mount2", "#!/bin/sh\nmkdir '%s/other-tool'\ncp '%s/s' '%s/schemata'\n" % (self.rc, self.tmp.name, self.rc))
        os.chmod(self.tmp.name + "/mount2", 0o755)
        r = self.run_helper(MOUNT_CMD=self.tmp.name + "/mount2", UMOUNT_CMD=umount)
        self.assertIn("other control groups", r.stdout)
        self.assertFalse(os.path.exists(self.log))          # someone else is using it now: not unmounted

    def count(self, name):
        try:
            return read(self.tmp.name + "/" + name).split().count(name)
        except OSError:
            return 0

    def unmounted(self):
        for f in ("schemata", "info"):
            os.rename(self.rc + "/" + f, self.tmp.name + "/saved_" + f)
        mk = lambda name, body: self.stub(name, 'echo %s >> "%s/%s.log"\n' % (name, self.tmp.name, name) + body)
        mount = mk("mount", 'cp "%s/saved_schemata" "%s/schemata"\ncp -r "%s/saved_info" "%s/info"\n%s' % (
            self.tmp.name, self.rc, self.tmp.name, self.rc, self.extra_mount))
        umount = mk("umount", 'rm -rf "%s/schemata" "%s/info"\n' % (self.rc, self.rc))
        return mount, umount

    extra_mount = ""

    def calls_of(self, name):
        try:
            return len(read(self.tmp.name + "/%s.log" % name).split())
        except OSError:
            return 0

    def test_mount_happens_once_per_game_even_when_the_split_is_skipped(self):
        self.extra_mount = 'mkdir "%s/other-tool"\n' % self.rc          # something else appears: skip
        mount, umount = self.unmounted()
        pr = self.start(MOUNT_CMD=mount, UMOUNT_CMD=umount)
        self.assertTrue(wait_for(lambda: self.calls_of("mount") == 1))
        time.sleep(1.0)                                                    # about ten more ticks
        self.stop(pr)
        self.assertEqual(self.calls_of("mount"), 1)
        self.assertEqual(self.calls_of("umount"), 0)                       # the foreign group keeps it mounted

    def test_mount_happens_once_per_game_when_l3_info_is_unusable(self):
        mount, umount = self.unmounted()
        self.stub("mount", 'echo mount >> "%s/mount.log"\ncp "%s/saved_schemata" "%s/schemata"\n' % (self.tmp.name, self.tmp.name, self.rc))
        pr = self.start(MOUNT_CMD=self.tmp.name + "/mount", UMOUNT_CMD=umount)      # no info/L3 files
        self.assertTrue(wait_for(lambda: self.calls_of("umount") == 1))
        time.sleep(1.0)
        self.stop(pr)
        self.assertEqual(self.calls_of("mount"), 1)

    def test_a_group_that_appears_before_unmount_leaves_it_mounted(self):
        mount, umount = self.unmounted()
        pr = self.start(MOUNT_CMD=mount, UMOUNT_CMD=umount)
        self.assertTrue(wait_for(lambda: len(self.groups()) == 2))
        os.mkdir(self.rc + "/other-tool")                                   # a foreign group shows up mid-game
        self.set_game(False)
        self.assertTrue(wait_for(lambda: self.groups() == []))
        self.stop(pr)
        self.assertEqual(self.calls_of("umount"), 0)
        self.assertTrue(os.path.isdir(self.rc + "/other-tool"))

    def test_cache_split_needs_core_split(self):
        self.write_conf("CORE_SPLIT=off\nCACHE_SPLIT=on\n")
        r = self.run_helper()
        self.assertEqual(self.groups(), [])
        self.assertIn("needs a working CORE_SPLIT", r.stdout)

    def test_schemata_failure_undoes_the_whole_feature(self):
        write(self.rc + "/info/last_cmd_status", "schemata: no space left in closids\n")
        write(self.rc + "/norn-background", "")                                        # a file in the way: mkdir fails
        r = self.run_helper()
        self.assertIn("L3 split failed", r.stdout)
        self.assertIn("no space left in closids", r.stdout)
        self.assertEqual(self.groups(), [])
        self.assertEqual(self.cpus("system.slice"), "0-1,8-9")                      # core split stays

    def test_reset_removes_the_groups_after_a_kill(self):
        pr = self.start()
        self.assertTrue(wait_for(lambda: len(self.groups()) == 2))
        pr.kill()
        pr.wait()
        self.run_helper("--reset", UID)
        self.assertEqual(self.groups(), [])
        self.assertEqual(self.cpus("system.slice"), "0-15")


class ResctrlKit(GameBase):
    """A fake resctrl tree, a game running and the L3 split on; the helpers the L3 tests below share."""

    def setUp(self):
        super().setUp()
        self.rc = self.tmp.name + "/resctrl"
        write(self.rc + "/schemata", "    MB:0=2048;1=2048\n    L3:0=ffff;1=ffff\n")
        write(self.rc + "/info/L3/cbm_mask", "ffff\n")
        write(self.rc + "/info/L3/min_cbm_bits", "1\n")
        write(self.rc + "/info/last_cmd_status", "ok\n")
        self.write_conf("CORE_SPLIT=on\nCACHE_SPLIT=on\n")
        write(self.gaming + "/app.scope/cgroup.threads", "11\n12\n")
        write(self.usercg + "/session.slice/cgroup.threads", "21\n")
        self.set_game(True)

    def stub(self, name, body):
        p = self.tmp.name + "/" + name
        write(p, "#!/bin/sh\n" + body)
        os.chmod(p, 0o755)
        return p

    def groups(self):
        return sorted(n for n in os.listdir(self.rc) if n.startswith("norn-") and os.path.isdir(self.rc + "/" + n))


class AdaptiveL3(ResctrlKit):
    """BACKGROUND_CACHE_WAYS=auto follows how much of its share the game really uses (fake resctrl, fake clock)."""

    def setUp(self):
        super().setUp()
        write(self.rc + "/info/L3_MON/mon_features", "llc_occupancy\nmbm_total_bytes\n")
        write(self.rc + "/schemata", "    MB:0=2048\n    L3:0=ffff\n")
        for c in range(16):
            write("%s/sys/devices/system/cpu/cpu%d/cache/index3/size" % (self.tmp.name, c), "65536K\n")   # one domain: 64 MiB (the split only adapts with one L3 cache)

    def mon(self, group, occ, mbm="1000", domains=1):
        """Counters of one group. The numbers are written as the sum of a fake pair of caches, so one domain gets twice."""
        for d in range(domains):
            v = occ * 2 // domains if isinstance(occ, int) else occ
            m = int(mbm) * 2 // domains if str(mbm).isdigit() else mbm
            write("%s/%s/mon_data/mon_L3_%02d/llc_occupancy" % (self.rc, group, d), "%s\n" % v)
            write("%s/%s/mon_data/mon_L3_%02d/mbm_total_bytes" % (self.rc, group, d), "%s\n" % m)

    def module(self):
        h = load_helper_module()
        h.RESCTRL, h.SYS, h.GROUPS = self.rc, self.tmp.name + "/sys", ("norn-game", "norn-background")
        h.ADAPT_GRACE = 0                                    # the start-up grace has its own test
        self.t = [1000.0]
        h.mono = lambda: self.t[0]
        h.log_once.__globals__["warned"].clear()
        for g in h.GROUPS:
            os.makedirs(self.rc + "/" + g, exist_ok=True)
        self.lines = []
        h.log = self.lines.append
        return h

    def setup_split(self, h, ways="auto", n=2):
        h.adapt_setup({"ways": ways}, n, 16, 1, ["0"], {0})
        write(self.rc + "/norn-background/schemata", "L3:0=3\n")
        return h.R["ad"]

    def advance(self, h, secs, occ_game, occ_bg=0, step=5):
        """Run adapt_tick every `step` seconds for `secs` seconds with a constant game occupancy (bytes per domain)."""
        end = self.t[0] + secs
        while self.t[0] < end:
            self.mon("norn-game", occ_game)
            self.mon("norn-background", occ_bg)
            self.mon("", self.other)
            h.adapt_tick()
            self.t[0] += step

    other = 0                                                # what the rest of the system holds in the cache

    def bg_mask(self):
        return read(self.rc + "/norn-background/schemata")

    def test_range_and_default(self):
        a = self.setup_split(self.module())
        self.assertEqual((a["n"], a["lo"], a["hi"], a["default"]), (2, 1, 4, 2))                        # 1/16 .. 1/4 of 16 ways
        h = self.module()
        h.adapt_setup({"ways": "auto"}, 4, 16, 4, ["0"], {0})
        self.assertEqual((h.R["ad"]["lo"], h.R["ad"]["hi"], h.R["ad"]["default"]), (4, 4, 4))           # at least the CPU's minimum

    def test_low_use_for_60_seconds_gives_one_more_way_then_waits_30_seconds(self):
        h = self.module()
        a = self.setup_split(h)
        self.advance(h, 55, 5 << 20)                         # 10 MiB of a 56 MiB share: below 70%
        self.assertEqual(a["n"], 2)                          # not yet: 60 s are needed
        self.advance(h, 10, 5 << 20)
        self.assertEqual(a["n"], 3)
        self.assertEqual(self.bg_mask(), "L3:0=7")
        self.assertTrue(any("2 -> 3 of 16 ways" in l and "game occupancy 10 MiB" in l for l in self.lines), self.lines)
        t = self.t[0]
        self.advance(h, 25, 5 << 20)
        self.assertEqual(a["n"], 3)                          # one step per 30 s at most
        self.advance(h, 120, 5 << 20)
        self.assertEqual(a["n"], 4)                          # and it stops at 1/4 of the ways
        self.advance(h, 120, 5 << 20)
        self.assertEqual(a["n"], 4)
        self.assertGreater(self.t[0], t)

    def test_high_use_for_10_seconds_takes_one_back_and_the_dead_band_holds(self):
        h = self.module()
        a = self.setup_split(h)
        self.advance(h, 200, 24 << 20)                       # 48 of 56 MiB = 86%: above 85%
        self.assertEqual(a["n"], 1)                          # taken back down to the minimum, one step per 30 s
        self.assertEqual(self.bg_mask(), "L3:0=1")
        h = self.module()
        a = self.setup_split(h)
        self.advance(h, 400, 22 << 20)                       # 44 of 56 MiB = 78%: inside the dead band
        self.assertEqual(a["n"], 2)
        self.advance(h, 400, 20 << 20)                       # 40 of 56 = 71%: still inside
        self.assertEqual(a["n"], 2)

    def test_a_short_burst_does_not_start_the_timer_over(self):
        h = self.module()
        a = self.setup_split(h)
        self.advance(h, 50, 5 << 20)
        self.advance(h, 5, 22 << 20)                         # back in the band: the 60 s start over
        self.advance(h, 50, 5 << 20)
        self.assertEqual(a["n"], 2)
        self.advance(h, 20, 5 << 20)
        self.assertEqual(a["n"], 3)

    def test_the_start_up_grace_keeps_background_from_growing_for_three_minutes(self):
        h = self.module()
        h.ADAPT_GRACE = 180
        a = self.setup_split(h)
        self.advance(h, 170, 5 << 20)
        self.assertEqual(a["n"], 2)                          # idle for 170 s, still in the grace
        self.advance(h, 20, 5 << 20)
        self.assertEqual(a["n"], 3)

    def test_a_busy_cache_overall_keeps_background_from_growing_even_when_the_game_is_low(self):
        h = self.module()
        a = self.setup_split(h)
        self.other = 40 << 20                                # the rest of the system fills 80 of 64 MiB: not idle
        self.advance(h, 200, 5 << 20)
        self.assertEqual(a["n"], 2)
        self.other = 5 << 20                                 # 10 + 10 + 0 of 64 MiB: really idle
        self.advance(h, 70, 5 << 20)
        self.assertEqual(a["n"], 3)
        h = self.module()
        a = self.setup_split(h)
        os.unlink(self.rc + "/mon_data/mon_L3_00/llc_occupancy")      # the default group cannot be read: no growth
        self.t[0] += 10
        for _ in range(30):
            self.mon("norn-game", 5 << 20)
            self.mon("norn-background", 0)
            os.unlink(self.rc + "/mon_data/mon_L3_00/llc_occupancy") if os.path.exists(self.rc + "/mon_data/mon_L3_00/llc_occupancy") else None
            h.adapt_tick()
            self.t[0] += 5
        self.assertEqual(a["n"], 2)

    def test_more_than_one_l3_cache_stays_at_the_default_and_says_so(self):
        h = self.module()
        write(self.rc + "/schemata", "    L3:0=ffff;1=ffff\n")
        h.adapt_setup({"ways": "auto"}, 2, 16, 1, ["0", "1"], {0, 1})
        a = h.R["ad"]
        self.assertIn("separate L3 caches", a["off"])
        write(self.rc + "/norn-background/schemata", "L3:0=3;1=3\n")
        for _ in range(40):
            self.mon("norn-game", 5 << 20, domains=2)
            self.mon("norn-background", 0, domains=2)
            self.mon("", 0, domains=2)
            h.adapt_tick()
            self.t[0] += 10
        self.assertEqual(a["n"], 2)
        self.assertEqual(self.bg_mask(), "L3:0=3;1=3")
        self.assertEqual(len([l for l in self.lines if "separate L3 caches" in l]), 1)

    def test_a_fixed_number_never_moves_but_still_shows_the_numbers(self):
        h = self.module()
        a = self.setup_split(h, ways="5", n=5)
        self.advance(h, 300, 1 << 20)
        self.assertEqual(a["n"], 5)
        d = h.l3_status(a)
        self.assertEqual((d["mode"], d["ways_background"], d["game_occupancy_mib"]), ("fixed", 5, 2))

    def test_unavailable_and_error_values_count_as_bad_reads_and_five_in_a_row_stop_the_adapting(self):
        h = self.module()
        a = self.setup_split(h)
        self.advance(h, 70, 5 << 20)
        self.assertEqual(a["n"], 3)
        for bad in ("Unavailable", "Error"):
            write(self.rc + "/norn-game/mon_data/mon_L3_00/llc_occupancy", bad + "\n")
            for _ in range(4):
                h.adapt_tick()
            self.assertEqual(a["bad"], 4)
            self.mon("norn-game", 5 << 20)                    # a good read resets the count
            h.adapt_tick()
            self.assertEqual(a["bad"], 0)
        write(self.rc + "/norn-game/mon_data/mon_L3_00/llc_occupancy", "Unavailable\n")
        for _ in range(5):
            h.adapt_tick()
        self.assertTrue(a["off"])
        self.assertEqual(a["n"], 2)                           # back at the default
        self.assertEqual(self.bg_mask(), "L3:0=3")
        self.assertEqual(len([l for l in self.lines if "stays at its default" in l]), 1)               # said once
        self.advance(h, 200, 5 << 20)
        self.assertEqual(a["n"], 2)
        self.assertNotIn("game_occupancy_mib", h.l3_status(a))

    def test_a_missing_counter_file_is_a_bad_read(self):
        h = self.module()
        a = self.setup_split(h)
        self.mon("norn-game", 1)
        self.mon("norn-background", 1)
        os.unlink(self.rc + "/norn-game/mon_data/mon_L3_00/llc_occupancy")
        h.adapt_tick()
        self.assertEqual(a["bad"], 1)

    def test_no_monitoring_support_stays_at_the_default_and_says_so_once(self):
        os.unlink(self.rc + "/info/L3_MON/mon_features")
        h = self.module()
        a = self.setup_split(h)
        self.assertIn("no L3 occupancy monitoring", a["off"])
        self.advance(h, 200, 1 << 20)
        self.assertEqual(a["n"], 2)
        self.assertEqual(len([l for l in self.lines if "stays at its default" in l]), 1)
        h = self.module()
        write(self.rc + "/info/L3_MON/mon_features", "mbm_total_bytes\n")                              # occupancy not among them
        self.assertTrue(self.setup_split(h)["off"])

    def test_bandwidth_comes_from_the_byte_counter_and_a_backwards_counter_is_skipped(self):
        h = self.module()
        a = self.setup_split(h)
        self.mon("norn-game", 1 << 20, mbm=str(0))
        self.mon("norn-background", 0, mbm="0")
        h.adapt_tick()
        self.t[0] += 10
        self.mon("norn-game", 1 << 20, mbm=str(50 << 20))     # 2 domains x 50 MiB in 10 s
        self.mon("norn-background", 0, mbm="0")
        h.adapt_tick()
        d = h.l3_status(a)
        self.assertEqual(d["game_bandwidth_mib_s"], 10)
        self.assertEqual(d["background_bandwidth_mib_s"], 0)
        self.t[0] += 10
        self.mon("norn-game", 1 << 20, mbm="5")               # went backwards: no number, no crash
        h.adapt_tick()
        self.assertNotIn("game_bandwidth_mib_s", h.l3_status(a))

    def test_a_refused_mask_write_keeps_the_old_mask_and_a_double_failure_tears_the_split_down(self):
        h = self.module()
        a = self.setup_split(h)
        undone = []
        h.l3_undo = undone.append
        os.chmod(self.rc + "/norn-background/schemata", 0o444)
        if os.access(self.rc + "/norn-background/schemata", os.W_OK):
            self.skipTest("running as a user that ignores file modes")
        self.advance(h, 70, 5 << 20)
        self.assertEqual(a["n"], 2)                           # the step was refused: nothing changed
        self.assertEqual(self.bg_mask(), "L3:0=3")
        self.assertTrue(undone)                               # and since even the old mask could not be written again, undo

    def test_status_numbers(self):
        h = self.module()
        a = self.setup_split(h)
        self.mon("norn-game", 10 << 20, mbm="7")
        self.mon("norn-background", 3 << 20, mbm="9")
        self.mon("", 1 << 20)
        h.adapt_tick()
        d = h.l3_status(a)
        self.assertEqual(d["other_occupancy_mib"], 2)
        self.assertEqual((d["mode"], d["ways_total"], d["ways_background"], d["ways_min"], d["ways_max"]), ("auto", 16, 2, 1, 4))
        self.assertEqual((d["game_occupancy_mib"], d["game_share_mib"]), (20, 56))
        self.assertEqual((d["background_occupancy_mib"], d["background_share_mib"]), (6, 8))

    def test_end_to_end_in_the_helper_loop_and_the_status_file(self):
        pr = self.start(L3_UP_S="0.3", L3_STEP_S="0.3", L3_DOWN_S="0.3", L3_GRACE_S="0")
        self.assertTrue(wait_for(lambda: len(self.groups()) == 2))
        def feed():
            self.mon("norn-game", 5 << 20)
            self.mon("norn-background", 0)
            self.mon("", 0)
            return read(self.rc + "/norn-background/schemata") == "L3:0=7"
        self.assertTrue(wait_for(feed, timeout=15))
        status = "%s/state/%s.status" % (self.tmp.name, UID)
        self.assertTrue(wait_for(lambda: json.loads(read(status)).get("l3", {}).get("ways_background") == 3))
        st = json.loads(read(status))
        self.assertTrue(st["features"]["cache_split"]["applied"])
        self.set_game(False)
        self.assertTrue(wait_for(lambda: self.groups() == []))
        self.stop(pr)
        self.assertNotIn("l3", json.loads(read("%s/state/%s.status" % (self.tmp.name, UID))) if os.path.exists("%s/state/%s.status" % (self.tmp.name, UID)) else {})

    def test_a_crash_with_a_changed_mask_is_put_back_by_the_restore(self):
        pr = self.start(L3_UP_S="0.2", L3_STEP_S="0.2", L3_GRACE_S="0")
        self.assertTrue(wait_for(lambda: len(self.groups()) == 2))
        def moved():
            self.mon("norn-game", 5 << 20)
            self.mon("norn-background", 0)
            self.mon("", 0)
            return read(self.rc + "/norn-background/schemata") != "L3:0=3"
        self.assertTrue(wait_for(moved, timeout=15))
        pr.kill()
        pr.wait()
        self.assertEqual(read(self.rc + "/norn-game/schemata"), "L3:0=ffff")       # the game group never had a partial mask
        self.run_helper("--reset", UID)
        self.assertEqual(self.groups(), [])

    def test_both_masks_are_always_valid_while_it_steps(self):
        h = self.module()
        a = self.setup_split(h)
        write(self.rc + "/norn-game/schemata", "L3:0=ffff\n")
        seen = set()
        for occ in (5 << 20, 5 << 20, 24 << 20):
            self.advance(h, 130, occ)
            seen.add((read(self.rc + "/norn-game/schemata"), self.bg_mask()))
        for game, bg in seen:
            self.assertEqual(game, "L3:0=ffff")                                        # the game keeps the whole cache
            for part in bg[3:].split(";"):
                mask = int(part.split("=")[1], 16)
                self.assertTrue(mask and (mask + 1) & mask == 0)                               # not empty, contiguous from bit 0


class TeardownRetry(ResctrlKit):
    """A failed L3 teardown after a settings change is retried before the split is rebuilt (fake tree)."""

    def status(self):
        return json.loads(read("%s/state/%s.status" % (self.tmp.name, UID)))

    def test_a_teardown_that_fails_after_a_settings_change_is_retried_and_status_is_honest(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores directory modes")
        write(self.tmp.name + "/proc/cpuinfo", "flags\t\t: fpu cat_l3\n")
        pr = self.start()
        self.assertTrue(wait_for(lambda: len(self.groups()) == 2))
        self.assertTrue(wait_for(lambda: self.status()["features"]["cache_split"]["applied"]))
        os.chmod(self.rc, 0o555)                                       # groups cannot be removed now
        try:
            self.write_conf("CORE_SPLIT=on\nCACHE_SPLIT=on\nBACKGROUND_CACHE_WAYS=4\n")
            self.assertTrue(wait_for(lambda: "undoing" in self.status()["features"]["cache_split"]["reason"]))
            f = self.status()["features"]["cache_split"]
            self.assertFalse(f["applied"])                              # not claimed as active meanwhile
            self.assertEqual(read(self.rc + "/norn-background/schemata"), "L3:0=3;1=3")      # old masks, not rebuilt over it
        finally:
            os.chmod(self.rc, 0o755)
        self.assertTrue(wait_for(lambda: read(self.rc + "/norn-background/schemata") == "L3:0=f;1=f"))
        self.assertTrue(wait_for(lambda: self.status()["features"]["cache_split"]["applied"]))
        self.stop(pr)

    def test_a_failed_umount_keeps_the_mounted_by_us_record(self):
        write(self.tmp.name + "/state/%s.state" % UID, '{"guests": {}, "cpuset": {}, "frozen": [], "l3": {"mounted": true}}')
        self.set_game(False)
        self.run_helper(UMOUNT_CMD="false")
        self.assertEqual(json.loads(read(self.tmp.name + "/state/%s.state" % UID))["l3"], {"mounted": True})
        stub = self.stub("umount-ok", 'rm -f "%s/schemata"\n' % self.rc)
        self.run_helper(UMOUNT_CMD=stub)
        self.assertFalse(os.path.exists(self.tmp.name + "/state/%s.state" % UID))             # unmounted: record gone


class PauseTest(GameBase):
    def setUp(self):
        super().setUp()
        self.unit_paths = {}
        self.set_game(True)

    def unit(self, rel, freeze="0", root=None):
        p = "%s/%s" % (root or self.cg, rel)
        write(p + "/cgroup.freeze", freeze + "\n")
        return p

    def frozen(self, p):
        return read(p + "/cgroup.freeze") == "1"

    def test_refuse_list_and_syntax(self):
        names = ["systemd-logind.service", "dbus.service", "pve-cluster.service", "qemu-server.service",
                 "lxc.service", "sshd.service", "ssh.service", "NetworkManager.service", "networking.service",
                 "gdm.service", "sddm.service", "pipewire.service", "wireplumber.service", "polkit.service",
                 "user@1000.service", "norn@4242.service", "norn-watch.service", "pulseaudio.service",
                 "wpa_supplicant.service", "iwd.service", "dhcpcd.service", "ModemManager.service",
                 "connman.service", "ifup@eth0.service", "rtkit-daemon.service", "watchdog.service",
                 "qmeventd.service", "spiceproxy.service", "corosync.service", "rrdcached.service",
                 "ksmtuned.service", "zfs-import.service", "lvm2-monitor.service", "dm-event.service",
                 "multipathd.service", "smartd.service", "udisks2.service", "upower.service",
                 "bluetooth.service", "cron.service", "elogind.service", "seatd.service"]
        entries = ["system:" + n for n in names]
        entries += ["system:fine-job.service", "system:bad name.service", "system:x.timer", "system:../up.service",
                    "other:fine-job.service", "system:/etc.service"]
        self.write_conf("PAUSE=\"%s\"\n" % " ".join(entries))
        paths = {n: self.unit("system.slice/" + n) for n in names + ["fine-job.service"]}
        self.run_helper()
        for n, p in paths.items():
            self.assertEqual(self.frozen(p), n == "fine-job.service", n)

    def test_only_present_units_in_the_right_places(self):
        self.write_conf("PAUSE=\"system:a.service user:b.service user:c.service system:d.service\"\n")
        a = self.unit("system.slice/a.service")
        b = self.unit("app.slice/b.service", root=self.usercg)
        c = self.unit("background.slice/c.service", root=self.usercg)
        deep = self.unit("system.slice/x.slice/d.service")                    # two levels: never reached
        wrong = self.unit("app.slice/a.service", root=self.usercg)           # a user unit is not a system one
        self.run_helper()
        self.assertTrue(self.frozen(a) and self.frozen(b) and self.frozen(c))
        self.assertFalse(self.frozen(deep) or self.frozen(wrong))

    def test_symlinks_are_rejected(self):
        self.write_conf("PAUSE=\"system:link.service\"\n")
        real = self.unit("elsewhere/real.service")
        os.makedirs(self.cg + "/system.slice", exist_ok=True)
        os.symlink(real, self.cg + "/system.slice/link.service")
        self.run_helper()
        self.assertFalse(self.frozen(real))

    def test_freeze_then_thaw_exactly_ours(self):
        self.write_conf("PAUSE=\"system:a.service system:already.service\"\n")
        a = self.unit("system.slice/a.service")
        pre = self.unit("system.slice/already.service", freeze="1")           # frozen by someone else
        pr = self.start()
        self.assertTrue(wait_for(lambda: self.frozen(a)))
        self.set_game(False)
        self.assertTrue(wait_for(lambda: not self.frozen(a)))
        self.assertTrue(self.frozen(pre))
        self.stop(pr)
        self.assertTrue(self.frozen(pre))

    def test_a_unit_started_mid_game_is_frozen_too(self):
        self.write_conf("PAUSE=\"system:late.service\"\n")
        pr = self.start()
        late = self.unit("system.slice/late.service")
        self.assertTrue(wait_for(lambda: self.frozen(late)))
        self.stop(pr)
        self.assertFalse(self.frozen(late))

    def test_term_thaws(self):
        self.write_conf("PAUSE=\"system:a.service\"\n")
        a = self.unit("system.slice/a.service")
        pr = self.start()
        self.assertTrue(wait_for(lambda: self.frozen(a)))
        self.stop(pr, signal.SIGTERM)
        self.assertFalse(self.frozen(a))

    def test_kill_then_reset_thaws(self):
        self.write_conf("PAUSE=\"system:a.service\"\n")
        a = self.unit("system.slice/a.service")
        pr = self.start()
        self.assertTrue(wait_for(lambda: self.frozen(a)))
        pr.kill()
        pr.wait()
        self.assertTrue(self.frozen(a))
        self.run_helper("--reset", UID)
        self.assertFalse(self.frozen(a))

    def test_kill_then_restart_thaws(self):
        self.write_conf("PAUSE=\"system:a.service\"\n")
        a = self.unit("system.slice/a.service")
        pr = self.start()
        self.assertTrue(wait_for(lambda: self.frozen(a)))
        pr.kill()
        pr.wait()
        self.set_game(False)
        self.run_helper()
        self.assertFalse(self.frozen(a))

    def test_reset_is_a_backstop_for_every_configured_unit(self):
        self.write_conf("PAUSE=\"system:a.service system:b.service\"\n")
        a = self.unit("system.slice/a.service", freeze="1")                    # no state file at all
        other = self.unit("system.slice/other.service", freeze="1")            # not configured: left alone
        self.run_helper("--reset", UID)
        self.assertFalse(self.frozen(a))
        self.assertTrue(self.frozen(other))

    def test_thaw_does_not_depend_on_the_other_steps(self):
        self.write_conf("PAUSE=\"system:a.service\"\nCORE_SPLIT=on\nCACHE_SPLIT=on\n")
        a = self.unit("system.slice/a.service", freeze="1")
        write(self.tmp.name + "/state/%s.state" % UID,
              '{"frozen": ["%s"], "cpuset": {"%s/gone/cpuset.cpus": {"orig": "0", "wrote": "1"}}, '
              '"l3": {"mounted": true}, "guests": {}}' % (a, self.cg))
        self.run_helper("--reset", UID, UMOUNT_CMD="false", RESCTRL=self.tmp.name + "/no-such-resctrl")
        self.assertFalse(self.frozen(a))

    def test_restore_is_idempotent(self):
        self.write_conf("CORE_SPLIT=on\nPAUSE=\"system:a.service\"\n")
        a = self.unit("system.slice/a.service")
        self.run_helper()
        self.assertTrue(self.frozen(a))
        for _ in range(3):
            self.assertEqual(self.run_helper("--reset", UID).returncode, 0)
        self.assertFalse(self.frozen(a))
        self.assertEqual(self.cpus("system.slice"), "0-15")

    def test_nothing_is_frozen_without_a_game(self):
        self.set_game(False)
        self.write_conf("PAUSE=\"system:a.service\"\n")
        a = self.unit("system.slice/a.service")
        self.run_helper()
        self.assertFalse(self.frozen(a))

    def test_default_config_pauses_nothing(self):
        self.write_conf("CORE_SPLIT=on\nCACHE_SPLIT=on\nPAUSE=\"\"\n")
        a = self.unit("system.slice/a.service")
        self.run_helper()
        self.assertFalse(self.frozen(a))


if __name__ == "__main__":
    unittest.main()
