"""Switches and status in root/norn: override rules, mid-game on and off per feature, dependencies, the status file.
Fake trees only; never touches real cgroups or the real /var/lib/norn."""
import json
import os
import stat
import time
import unittest

import _path
from test_helper import UID, read, wait_for, write
from test_gamemode import GameBase, Resctrl

CONF_ALL_OFF = "CORE_SPLIT=off\nCACHE_SPLIT=off\nPAUSE=\"\"\n"


class SwitchBase(GameBase):
    def setUp(self):
        super().setUp()
        write(self.tmp.name + "/proc/cpuinfo", "processor : 0\nflags : fpu cat_l3 cdp_l3\n")
        self.set_game(True)

    def switches(self, mode=0o644, **kv):
        """Write UID.switches atomically (a new inode each time), as norn-control does."""
        path = "%s/%s.switches" % (self.swdir, UID)
        tmp = path + ".new"
        text = "".join("%s=%s\n" % (k.upper(), v) for k, v in kv.items())
        write(tmp, text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)

    def raw_switches(self, text):
        write("%s/%s.switches" % (self.swdir, UID), text)
        os.chmod("%s/%s.switches" % (self.swdir, UID), 0o644)

    def status(self):
        with open("%s/state/%s.status" % (self.tmp.name, UID)) as f:
            return json.load(f)

    def feat(self, name):
        return self.status()["features"][name]

    def unit(self, rel, freeze="0"):
        p = "%s/%s" % (self.cg, rel)
        write(p + "/cgroup.freeze", freeze + "\n")
        return p

    def frozen(self, p):
        return read(p + "/cgroup.freeze") == "1"


class Overrides(SwitchBase):
    def run_state(self, conf):
        self.write_conf(conf)
        r = self.run_helper()
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_no_switches_file_means_the_conf_decides(self):
        self.run_state("CORE_SPLIT=on\n")
        self.assertTrue(self.applied())

    def test_a_switch_overrides_only_the_on_off_of_the_conf(self):
        self.run_state("CORE_SPLIT=off\n")
        self.assertFalse(self.applied())
        self.switches(core_split="on")
        self.run_state("CORE_SPLIT=off\n")
        self.assertTrue(self.applied())
        self.run_helper("--reset", UID)
        self.switches(core_split="off")
        self.run_state("CORE_SPLIT=on\n")
        self.assertFalse(self.applied())

    def test_background_cpus_still_come_from_the_conf(self):
        self.switches(core_split="on")
        self.run_state("CORE_SPLIT=off\nBACKGROUND_CPUS=0-3\n")
        self.assertEqual(self.cpus("system.slice"), "0-3")

    def test_pause_switch_decides_whether_the_list_is_used(self):
        u = self.unit("system.slice/a.service")
        conf = "PAUSE=\"system:a.service\"\n"
        self.switches(pause="off")
        self.run_state(conf)
        self.assertFalse(self.frozen(u))
        self.switches(pause="on")
        self.run_state(conf)
        self.assertTrue(self.frozen(u))

    def test_pause_on_with_an_empty_list_freezes_nothing(self):
        u = self.unit("system.slice/a.service")
        self.switches(pause="on")
        self.run_state("PAUSE=\"\"\n")
        self.assertFalse(self.frozen(u))

    def test_a_corrupt_switches_file_is_ignored_and_logged(self):
        for text in ("CORE_SPLIT=yes\n", "CORE_SPLIT=on\nFOO=on\n", "CORE_SPLIT=on\nCORE_SPLIT=off\n", "junk\n",
                     "CORE_SPLIT=on\n\n", "CORE_SPLIT = on\n", "CORE_SPLIT=on\0\n"):
            self.raw_switches(text)
            out = self.run_state("CORE_SPLIT=off\n")
            self.assertIn("ignoring", out, text)
            self.assertFalse(self.applied(), text)

    def test_a_wrongly_owned_or_unsafe_switches_file_is_ignored(self):
        self.switches(core_split="on", mode=0o664)                       # group writable
        self.assertIn("ignoring", self.run_state("CORE_SPLIT=off\n"))
        self.assertFalse(self.applied())
        self.switches(core_split="on")
        os.chmod(self.swdir, 0o775)                                       # directory others could write
        self.assertIn("ignoring", self.run_state("CORE_SPLIT=off\n"))
        self.assertFalse(self.applied())
        os.chmod(self.swdir, 0o755)
        out = self.run_helper(CONF_OWNER=str(os.getuid() + 1)).stdout                  # not owned by "root"
        self.assertIn("ignoring %s/%s.switches" % (self.swdir, UID), out)
        path = "%s/%s.switches" % (self.swdir, UID)
        os.unlink(path)
        write(self.tmp.name + "/real", "CORE_SPLIT=on\n")
        os.chmod(self.tmp.name + "/real", 0o644)
        os.symlink(self.tmp.name + "/real", path)                         # a symlink is not a regular file
        self.assertIn("ignoring", self.run_state("CORE_SPLIT=off\n"))
        self.assertFalse(self.applied())

    def test_an_unsafe_conf_turns_everything_off_whatever_the_switches_say(self):
        self.switches(core_split="on", pause="on")
        self.write_conf("CORE_SPLIT=on\n", 0o666)
        r = self.run_helper()
        self.assertIn("refusing", r.stdout)
        self.assertFalse(self.applied())
        self.assertEqual(self.status()["conf"].split(":")[0], "%s/norn.conf was refused" % self.tmp.name)
        for f in self.status()["features"].values():
            self.assertFalse(f["supported"])
            self.assertFalse(f["configured"])

    def test_a_missing_conf_turns_everything_off(self):
        self.switches(core_split="on")
        self.assertEqual(self.run_helper().returncode, 0)
        self.assertFalse(self.applied())
        self.assertIn("does not exist", self.feat("core_split")["reason"])


class MidGame(SwitchBase):
    def settle(self, pr):
        """A pass has happened after what the test just changed."""
        time.sleep(0.5)

    def test_core_split_on_and_off_mid_game(self):
        self.write_conf(CONF_ALL_OFF)
        pr = self.start()
        time.sleep(0.4)
        self.assertFalse(self.applied())
        self.switches(core_split="on")
        # the helper changes one group after another: wait for each
        self.assertTrue(wait_for(lambda: self.applied() and self.user_cpus("app.slice") == "0-1,8-9"
                                 and self.user_cpus("background.slice") == "0-1,8-9"))
        self.switches(core_split="off")
        self.assertTrue(wait_for(lambda: self.cpus("system.slice") == "0-15" and self.user_cpus("app.slice") == ""
                                 and self.user_cpus("background.slice") == ""))      # the empty originals are back
        self.assertTrue(self.stop(pr) is not None)
        self.assertFalse(os.path.exists(self.tmp.name + "/state/%s.state" % UID))

    def test_the_conf_file_is_picked_up_too(self):
        self.write_conf(CONF_ALL_OFF)
        pr = self.start()
        time.sleep(0.3)
        self.write_conf("CORE_SPLIT=on\n")
        self.assertTrue(wait_for(self.applied))
        self.write_conf("CORE_SPLIT=on\nBACKGROUND_CPUS=0-3\n")           # a new list is applied, not kept stale
        self.assertTrue(wait_for(lambda: self.cpus("system.slice") == "0-3"))
        self.write_conf("CORE_SPLIT=on\nBACKGROUND_CPUS=0-3\nSPLIT_GUESTS=on\n")
        self.assertTrue(wait_for(lambda: self.cpus("qemu.slice") == "0-3"))
        self.write_conf("CORE_SPLIT=on\nBACKGROUND_CPUS=0-3\n")           # guests listed no more: put back
        self.assertTrue(wait_for(lambda: self.cpus("qemu.slice") == "0-15"))
        self.assertEqual(self.cpus("system.slice"), "0-3")
        self.stop(pr)

    def test_pause_off_thaws_and_on_freezes_again(self):
        u = self.unit("system.slice/a.service")
        self.write_conf("PAUSE=\"system:a.service\"\n")
        pr = self.start()
        self.assertTrue(wait_for(lambda: self.frozen(u)))
        self.switches(pause="off")
        self.assertTrue(wait_for(lambda: not self.frozen(u)))
        self.switches(pause="on")
        self.assertTrue(wait_for(lambda: self.frozen(u)))
        self.stop(pr)
        self.assertFalse(self.frozen(u))

    def test_changing_the_pause_list_thaws_units_no_longer_listed(self):
        a, b = self.unit("system.slice/a.service"), self.unit("system.slice/b.service")
        self.write_conf("PAUSE=\"system:a.service system:b.service\"\n")
        pr = self.start()
        self.assertTrue(wait_for(lambda: self.frozen(a) and self.frozen(b)))
        self.write_conf("PAUSE=\"system:b.service\"\n")
        self.assertTrue(wait_for(lambda: not self.frozen(a)))
        time.sleep(0.4)
        self.assertTrue(self.frozen(b))
        self.write_conf("PAUSE=\"\"\n")
        self.assertTrue(wait_for(lambda: not self.frozen(b)))
        self.stop(pr)

    def test_turning_one_feature_off_leaves_the_others(self):
        u = self.unit("system.slice/a.service")
        self.write_conf("CORE_SPLIT=on\nPAUSE=\"system:a.service\"\n")
        pr = self.start()
        self.assertTrue(wait_for(lambda: self.applied() and self.frozen(u)))
        self.switches(pause="off")
        self.assertTrue(wait_for(lambda: not self.frozen(u)))
        self.assertTrue(self.applied())                                   # the core split is untouched
        self.switches(pause="on", core_split="off")
        self.assertTrue(wait_for(lambda: not self.applied() and self.frozen(u)))
        self.stop(pr)

    def test_a_kill_with_a_switch_applied_is_restored_by_the_next_start(self):
        self.write_conf(CONF_ALL_OFF)
        self.switches(core_split="on")
        pr = self.start()
        self.assertTrue(wait_for(self.applied))
        pr.kill()
        pr.wait()
        self.switches(core_split="off")
        self.set_game(False)
        self.run_helper()
        self.assertEqual(self.cpus("system.slice"), "0-15")
        self.assertFalse(os.path.exists(self.tmp.name + "/state/%s.state" % UID))


class RestoreRetry(SwitchBase):
    def setUp(self):
        super().setUp()
        if os.geteuid() == 0:
            self.skipTest("root ignores file modes")

    def test_a_ctime_only_change_is_noticed(self):
        self.write_conf(CONF_ALL_OFF)
        self.switches(core_split="on")
        pr = self.start()
        self.assertTrue(wait_for(self.applied))
        os.chmod("%s/%s.switches" % (self.swdir, UID), 0o664)            # same mtime, inode and size: only ctime moves
        self.assertTrue(wait_for(lambda: not self.applied()))              # now unsafe, so ignored, so off
        self.stop(pr)

    def test_a_failed_core_restore_is_retried_every_pass_while_the_record_exists(self):
        self.write_conf(CONF_ALL_OFF)
        self.switches(core_split="on")
        pr = self.start()
        self.assertTrue(wait_for(self.applied))
        f = self.cg + "/system.slice/cpuset.cpus"
        os.chmod(f, 0o444)                                                 # the restore cannot write
        self.switches(core_split="off")
        time.sleep(0.8)                                                    # several passes, all failing
        self.assertTrue(self.applied())
        os.chmod(f, 0o644)
        self.assertTrue(wait_for(lambda: self.cpus("system.slice") == "0-15"))       # a later pass finishes it
        self.stop(pr)
        self.assertFalse(os.path.exists(self.tmp.name + "/state/%s.state" % UID))

    def test_a_failed_thaw_of_an_unlisted_unit_is_retried(self):
        u = self.unit("system.slice/a.service")
        self.write_conf("PAUSE=\"system:a.service\"\n")
        pr = self.start()
        self.assertTrue(wait_for(lambda: self.frozen(u)))
        os.chmod(u + "/cgroup.freeze", 0o444)
        self.write_conf("PAUSE=\"\"\n")
        time.sleep(0.8)
        self.assertTrue(self.frozen(u))
        os.chmod(u + "/cgroup.freeze", 0o644)
        self.assertTrue(wait_for(lambda: not self.frozen(u)))
        self.stop(pr)

    def test_the_status_clock_is_the_boottime_clock(self):
        with open(os.path.join(_path.ROOT, "root", "norn")) as f:
            self.assertIn("time.clock_gettime(time.CLOCK_BOOTTIME)", f.read())


class CacheSwitches(SwitchBase):
    """Uses the fake resctrl tree of test_gamemode.Resctrl without repeating its tests."""
    make_resctrl = Resctrl.make_resctrl
    groups = Resctrl.groups

    def setUp(self):
        super().setUp()
        self.rc = self.tmp.name + "/resctrl"
        self.make_resctrl(ways="ffff", min_bits=1)
        write(self.gaming + "/app.scope/cgroup.threads", "11\n12\n")
        write(self.usercg + "/session.slice/cgroup.threads", "21\n")
        self.write_conf(CONF_ALL_OFF)

    def have_groups(self):
        return self.groups() == ["norn-background", "norn-game"]

    def test_cache_split_on_and_off_mid_game_with_the_core_split_staying(self):
        self.switches(core_split="on")
        pr = self.start(MOUNT_CMD="true")
        self.assertTrue(wait_for(self.applied))
        self.assertEqual(self.groups(), [])
        self.switches(core_split="on", cache_split="on")
        self.assertTrue(wait_for(self.have_groups))
        self.switches(core_split="on", cache_split="off")
        self.assertTrue(wait_for(lambda: self.groups() == []))
        self.assertTrue(self.applied())
        self.stop(pr)

    def test_turning_the_core_split_off_undoes_the_cache_split_too(self):
        self.switches(core_split="on", cache_split="on")
        pr = self.start(MOUNT_CMD="true")
        self.assertTrue(wait_for(lambda: self.applied() and self.have_groups()))
        self.switches(core_split="off", cache_split="on")
        self.assertTrue(wait_for(lambda: not self.applied() and self.groups() == []))
        self.assertTrue(wait_for(lambda: self.feat("cache_split")["reason"] == "needs the core split"))
        self.assertFalse(self.feat("cache_split")["applied"])
        self.switches(core_split="on", cache_split="on")                  # and it comes back
        self.assertTrue(wait_for(lambda: self.applied() and self.have_groups()))
        self.stop(pr)

    def test_cache_on_without_the_core_split_does_nothing_and_says_why(self):
        self.switches(cache_split="on")
        r = self.run_helper()
        self.assertEqual(self.groups(), [])
        st = self.feat("cache_split")
        self.assertEqual((st["configured"], st["supported"], st["applied"], st["reason"]),
                         (True, True, False, "needs the core split"))


class StatusFile(SwitchBase):
    def test_features_when_off_and_no_game(self):
        self.set_game(False)
        self.write_conf("PAUSE=\"\"\n")
        self.run_helper()
        p = "%s/state/%s.status" % (self.tmp.name, UID)
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o644)
        st = self.status()
        self.assertEqual((st["uid"], st["conf"], st["game_active"]), (int(UID), "ok", False))
        core, cache, pause = (st["features"][k] for k in ("core_split", "cache_split", "pause"))
        self.assertEqual((core["configured"], core["supported"], core["applied"], core["reason"]), (False, True, False, ""))
        self.assertFalse(cache["supported"])                                  # no resctrl directory in this fake tree
        self.assertEqual(cache["reason"], "this kernel has no resctrl")
        self.assertEqual((pause["supported"], pause["reason"]), (False, "no jobs listed in %s" % self.conf))

    def test_reasons_when_configured(self):
        self.set_game(False)
        u = self.unit("system.slice/a.service")
        self.write_conf("CORE_SPLIT=on\nPAUSE=\"system:a.service\"\n")
        self.run_helper()
        self.assertEqual(self.feat("core_split")["reason"], "no game running")
        self.assertEqual(self.feat("pause")["reason"], "no game running")
        self.assertTrue(self.feat("core_split")["configured"])
        self.set_game(True)
        self.run_helper()
        self.assertTrue(self.feat("core_split")["applied"])
        self.assertTrue(self.feat("pause")["applied"])
        self.assertEqual(self.feat("pause")["reason"], "")
        self.assertTrue(self.frozen(u))

    def test_unsupported_reasons(self):
        self.build_cpus(2, 2)
        self.write_conf("CORE_SPLIT=on\n")
        self.run_helper()
        core = self.feat("core_split")
        self.assertFalse(core["supported"])
        self.assertEqual(core["reason"], "fewer than 6 physical cores")
        write(self.tmp.name + "/proc/cpuinfo", "flags : fpu\n")
        os.makedirs(self.tmp.name + "/resctrl")
        self.run_helper()
        self.assertEqual(self.feat("cache_split")["reason"], "this CPU has no cache allocation")
        self.write_conf("BACKGROUND_CPUS=0-1\nCORE_SPLIT=on\n")           # leaves too few CPUs on a 4 CPU machine
        self.run_helper()
        self.assertIn("leave at least", self.feat("core_split")["reason"])

    def test_probing_mounts_and_changes_nothing(self):
        self.set_game(False)
        log = self.tmp.name + "/mounts"
        os.makedirs(self.tmp.name + "/resctrl")
        self.write_conf("CORE_SPLIT=on\nCACHE_SPLIT=on\n")
        self.run_helper(MOUNT_CMD="touch " + log)
        self.assertFalse(os.path.exists(log))
        self.assertEqual(os.listdir(self.tmp.name + "/resctrl"), [])
        self.assertTrue(self.feat("cache_split")["supported"])
        self.assertEqual(self.cpus("system.slice"), "0-15")

    def test_switch_seen_is_reported_for_the_pending_check(self):
        self.write_conf(CONF_ALL_OFF)
        self.switches(core_split="on", pause="off")
        self.run_helper()
        self.assertEqual([self.feat(k)["switch"] for k in ("core_split", "cache_split", "pause")], ["on", None, "off"])

    def test_written_only_when_changed_and_touched_regularly_and_removed_at_the_end(self):
        self.set_game(False)
        self.write_conf(CONF_ALL_OFF)
        p = "%s/state/%s.status" % (self.tmp.name, UID)
        pr = self.start(STATUS_REFRESH="3600")
        self.assertTrue(wait_for(lambda: os.path.exists(p)))
        first = os.stat(p)
        time.sleep(0.6)                                                   # several passes, nothing changed
        again = os.stat(p)
        self.assertEqual((first.st_ino, first.st_mtime_ns), (again.st_ino, again.st_mtime_ns))
        self.set_game(True)
        self.assertTrue(wait_for(lambda: os.stat(p).st_ino != first.st_ino))          # content changed: rewritten
        self.assertTrue(self.status()["game_active"])
        self.stop(pr)
        self.assertFalse(os.path.exists(p))
        pr = self.start(STATUS_REFRESH="0.2")
        self.assertTrue(wait_for(lambda: os.path.exists(p)))
        t0 = os.stat(p)
        self.assertTrue(wait_for(lambda: os.stat(p).st_mtime_ns > t0.st_mtime_ns))     # only the mtime moves
        self.assertEqual(os.stat(p).st_ino, t0.st_ino)
        self.stop(pr)

    def test_reset_removes_the_status_file(self):
        self.write_conf(CONF_ALL_OFF)
        self.run_helper()
        self.assertTrue(os.path.exists("%s/state/%s.status" % (self.tmp.name, UID)))
        self.run_helper("--reset", UID)
        self.assertFalse(os.path.exists("%s/state/%s.status" % (self.tmp.name, UID)))


if __name__ == "__main__":
    unittest.main()
