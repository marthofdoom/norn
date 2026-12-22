"""root/norn's side of the live tuner, and the switch and command that set its mode. Fake cgroup, proc and sysfs trees
and a private bus only."""
import json
import os
import shutil
import unittest

import _path
import norn_layout as nl
import norn_tune as nt
import test_cli
import test_control
from test_helper import Base, GB, UID, read, wait_for, write
from test_scopes import GAME, SCOPES, ScopeBase
from test_tune import fake_sys

PID = "4111"


class Tune:
    """Mixed into a helper test base."""

    def request(self, text, age=0):
        path = "%s/run/%s/norn/tune-request" % (self.tmp.name, UID)
        write(path, text)
        t = os.path.getmtime(path) - age
        os.utime(path, (t, t))
        return path

    def game(self, path, argv=("/s/reaper", "SteamLaunch", "AppId=620"), pid=PID):
        write("%s/proc/%s/cgroup" % (self.tmp.name, pid), "0::%s\n" % path[len(self.cg):])
        write("%s/proc/%s/comm" % (self.tmp.name, pid), os.path.basename(argv[0]) + "\n")
        write("%s/proc/%s/cmdline" % (self.tmp.name, pid), "\0".join(argv) + "\0")
        write(path + "/cpuset.cpus", "")

    def once(self, **env):
        r = self.run_helper(RUN_OWNER=str(os.getuid()), **env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def set_of(self, path):
        return read(path + "/cpuset.cpus")

    def state(self):
        try:
            with open("%s/state/%s.state" % (self.tmp.name, UID)) as f:
                return json.load(f).get("tune")
        except FileNotFoundError:
            return None

    def ctl(self, d):
        return read(d + "/cgroup.subtree_control")


class Scopes(Tune, ScopeBase):
    def setUp(self):
        super().setUp()
        fake_sys(self.tmp.name + "/sys")
        self.write_conf(SCOPES + "TUNE=auto\n")
        self.g = self.scope(GAME)
        self.game(self.g)
        for d in (self.cg, self.cg + "/user.slice", self.user):
            write(d + "/cgroup.subtree_control", "cpu memory pids")

    def chain(self):
        return [self.cg, self.cg + "/user.slice", self.user, self.usercg, self.app]

    def test_applied_recorded_and_put_back_with_the_controller(self):
        self.request("cores %s\n" % PID)
        self.once()
        self.assertEqual(self.set_of(self.g), "0-3")
        for d in self.chain():
            self.assertEqual(self.ctl(d), "+cpuset", d)          # the fake file holds the last write
        self.assertEqual(self.state()["cpus"][self.g + "/cpuset.cpus"], {"orig": "", "wrote": "0-3"})
        os.unlink(self.request("x"))
        self.run_helper("--reset", UID)
        self.assertEqual(self.set_of(self.g), "")
        for d in self.chain()[:3]:              # (the cpu controller's own restore writes the two below afterwards)
            self.assertEqual(self.ctl(d), "-cpuset", d)
        self.assertIsNone(self.state())

    def test_a_request_expires_and_a_reset_restores(self):
        self.request("cores %s\n" % PID)
        pr = self.start(RUN_OWNER=str(os.getuid()))
        self.assertTrue(wait_for(lambda: self.set_of(self.g) == "0-3"))
        self.request("cores %s\n" % PID, age=30)                 # the watcher died
        self.assertTrue(wait_for(lambda: self.set_of(self.g) == ""))
        self.request("cores %s\n" % PID)
        self.assertTrue(wait_for(lambda: self.set_of(self.g) == "0-3"))
        self.stop(pr)
        self.assertEqual(self.set_of(self.g), "")
        self.request("cores %s\n" % PID)
        self.once()
        r = self.run_helper("--reset", UID)
        self.assertEqual((r.returncode, self.set_of(self.g)), (0, ""), r.stderr)

    def test_only_a_known_layout_of_a_game_scope_is_accepted(self):
        other = self.app + "/dbus.service"
        self.game(other, pid="77")
        self.game(self.g)
        for text in ("0-1 %s" % PID, "cores %s 0-1" % PID, "default %s" % PID, "cores 77", "cores 999999",
                     "cores ../%s" % PID, "cores %s\nnobg %s" % (PID, PID), "cores %s" % PID + " " * 80, "nobg " + PID,
                     "l3 " + PID, ""):
            self.request(text)
            self.once()
            self.assertEqual((self.set_of(self.g), self.set_of(other)), ("", ""), text)
        path = self.request("cores %s" % PID)
        r = self.run_helper(RUN_OWNER="1")                       # not the user's file
        self.assertEqual(self.set_of(self.g), "")
        os.rename(path, path + ".x")
        os.symlink(path + ".x", path)
        self.once()
        self.assertEqual(self.set_of(self.g), "")
        write("%s/proc/%s/cgroup" % (self.tmp.name, PID), "0::/user.slice/../%s\n" % GAME)
        os.unlink(path)
        self.request("cores %s" % PID)
        self.once()
        self.assertEqual(self.set_of(self.g), "")

    def test_nothing_without_auto_a_game_or_protection(self):
        self.request("cores %s\n" % PID)
        for conf in ("TUNE=watch\n", "TUNE=off\n", "TUNE=everything\n", ""):
            self.write_conf(SCOPES + conf)
            self.once()
            self.assertEqual(self.set_of(self.g), "", conf)
        self.write_conf(SCOPES + "TUNE=off\n")
        self.switch(tune="auto")                                 # the switch overrides the file
        self.once()
        r = self.start(RUN_OWNER=str(os.getuid()))
        self.assertTrue(wait_for(lambda: self.set_of(self.g) == "0-3"))
        self.set_game(False)
        self.assertTrue(wait_for(lambda: self.set_of(self.g) == ""))
        self.set_game(True)
        self.assertTrue(wait_for(lambda: self.set_of(self.g) == "0-3"))
        self.switch(tune="auto", protect="off")
        self.assertTrue(wait_for(lambda: self.set_of(self.g) == ""))
        self.stop(r)

    def test_a_value_someone_else_set_is_never_taken_for_ours(self):
        self.request("cores %s\n" % PID)
        pr = self.start(RUN_OWNER=str(os.getuid()))
        self.assertTrue(wait_for(lambda: self.set_of(self.g) == "0-3"))
        write(self.g + "/cpuset.cpus", "2")
        os.unlink(self.request("x"))
        self.assertTrue(wait_for(lambda: not self.state().get("cpus")))
        self.assertNotIn(self.g + "/cpuset.cpus", self.state().get("done", []))
        self.stop(pr)

    def test_the_controller_stays_where_a_group_has_memory_nodes_of_its_own(self):
        write(self.user + "/dbus.service/cpuset.mems", "0")
        self.request("cores %s\n" % PID)
        pr = self.start(RUN_OWNER=str(os.getuid()))
        self.assertTrue(wait_for(lambda: self.set_of(self.g) == "0-3"))
        self.write_conf(SCOPES + "TUNE=off\n")
        self.assertTrue(wait_for(lambda: not self.state()))
        self.assertEqual(self.ctl(self.user), "+cpuset")
        self.stop(pr)

    def test_a_vanished_game_and_a_value_someone_else_set(self):
        self.request("cores %s\n" % PID)
        pr = self.start(RUN_OWNER=str(os.getuid()))
        self.assertTrue(wait_for(lambda: self.set_of(self.g) == "0-3"))
        shutil.rmtree(self.g)
        self.assertTrue(wait_for(lambda: not self.state().get("cpus")))
        self.game(self.g)
        self.scope(GAME)
        self.assertTrue(wait_for(lambda: self.set_of(self.g) == "0-3"))
        write(self.g + "/cpuset.cpus", "2")
        os.unlink(self.request("x"))
        self.assertTrue(wait_for(lambda: not self.state().get("cpus")))
        self.assertEqual(self.set_of(self.g), "2")
        self.stop(pr)
        self.assertEqual(self.set_of(self.g), "2")


class Slice(Tune, Base):
    def setUp(self):
        super().setUp()
        fake_sys(self.tmp.name + "/sys", cores=8, groups=2)
        self.g = self.gaming + "/app-steam-1.scope"
        self.with_gaming()
        self.game(self.g)
        write(self.cg + "/cgroup.subtree_control", "cpu memory")
        write(self.gaming + "/cgroup.subtree_control", "memory")
        self.app = self.usercg + "/app.slice"
        write(self.app + "/cpuset.cpus", "")
        self.set_game(True)

    def test_beside_the_core_split(self):
        self.write_conf("TUNE=auto\nCORE_SPLIT=on\nBACKGROUND_CPUS=0-1,8-9\n")
        self.request("nobg %s\n" % PID)
        pr = self.start(RUN_OWNER=str(os.getuid()))
        self.assertTrue(wait_for(lambda: self.set_of(self.g) == "2-7,10-15"))
        self.assertEqual(self.set_of(self.app), "0-1,8-9")
        self.request("l3 %s\n" % PID)
        self.assertTrue(wait_for(lambda: self.set_of(self.g) == "4-7,12-15"))
        os.unlink(self.request("x"))
        self.assertTrue(wait_for(lambda: self.set_of(self.g) == ""))
        self.assertEqual(self.set_of(self.app), "0-1,8-9")                     # the split stays
        self.stop(pr)
        self.assertEqual((self.set_of(self.app), self.set_of(self.g)), ("", ""))

    def test_nobg_needs_the_core_split_and_the_process_a_reaper_outside_companions(self):
        self.write_conf("TUNE=auto\n")
        self.request("nobg %s\n" % PID)
        self.once()
        self.assertEqual(self.set_of(self.g), "")
        for path, argv in ((self.g, ("/usr/bin/sleep", "9")),
                           (self.gaming + "/norn-companion-x-5.scope", ("/s/reaper", "SteamLaunch")),
                           (self.app + "/x.scope", ("/s/reaper", "SteamLaunch"))):
            self.game(path, argv)
            self.request("cores %s\n" % PID)
            self.once()
            self.assertEqual(self.set_of(path), "", path)
        self.game(self.g)
        self.request("cores %s\n" % PID)
        self.once()
        self.assertEqual(self.set_of(self.g), "0-7")
        self.assertEqual(self.ctl(self.gaming), "+cpuset")


class Careful(Tune, Base):
    """What must never be lost: the original value, and other people's pinning."""

    def setUp(self):
        super().setUp()
        fake_sys(self.tmp.name + "/sys", cores=8, groups=2)
        self.g = self.gaming + "/app-steam-1.scope"
        self.with_gaming()
        self.game(self.g)
        for d in (self.cg, self.cg + "/user.slice", self.user, self.usercg, self.gaming):
            write(d + "/cgroup.subtree_control", "cpu memory")
        self.set_game(True)
        self.write_conf("TUNE=auto\n")
        self.f = self.g + "/cpuset.cpus"

    @unittest.skipIf(os.getuid() == 0, "root may write any file")
    def test_a_refused_change_of_layout_does_not_lose_the_original(self):
        self.request("cores %s\n" % PID)
        pr = self.start(RUN_OWNER=str(os.getuid()))
        self.assertTrue(wait_for(lambda: self.set_of(self.g) == "0-7"))
        os.chmod(self.f, 0o444)                                  # the kernel refuses, as it were
        self.request("l3 %s\n" % PID)
        self.assertFalse(wait_for(lambda: self.set_of(self.g) != "0-7", 1))
        self.assertEqual(self.state()["cpus"][self.f]["orig"], "")
        os.unlink(self.request("x"))
        os.chmod(self.f, 0o644)
        self.assertTrue(wait_for(lambda: self.set_of(self.g) == ""))
        self.stop(pr)

    def test_one_layout_to_another_goes_through_the_original(self):
        self.request("cores %s\n" % PID)
        pr = self.start(RUN_OWNER=str(os.getuid()))
        self.assertTrue(wait_for(lambda: self.set_of(self.g) == "0-7"))
        self.request("l3 %s\n" % PID)
        self.assertTrue(wait_for(lambda: self.set_of(self.g) == "4-7,12-15"))
        out = self.stop(pr)
        self.assertLess(out.index("back to the default"), out.index("-> 4-7,12-15"))
        self.assertEqual(self.set_of(self.g), "")

    def test_a_group_with_cpus_of_its_own_is_left_alone(self):
        write(self.f, "0-3")
        self.request("cores %s\n" % PID)
        self.once()
        self.assertEqual(self.set_of(self.g), "0-3")

    def test_the_controller_stays_on_above_someone_elses_pinning(self):
        other = self.cg + "/system.slice"
        write(other + "/cpuset.cpus", "0-1")
        self.request("cores %s\n" % PID)
        self.once()
        self.assertEqual(self.set_of(self.g), "0-7")
        r = self.run_helper("--reset", UID)
        self.assertEqual((r.returncode, self.set_of(self.g), self.set_of(other)), (0, "", "0-1"), r.stderr)
        self.assertEqual(self.ctl(self.cg), "+cpuset")           # system.slice hangs off the root group
        for d in (self.usercg, self.gaming):
            self.assertEqual(self.ctl(d), "-cpuset", d)

    def test_the_status_says_which_mode_the_helper_uses(self):
        for conf, sw, want in (("TUNE=auto\n", None, "auto"), ("TUNE=off\n", None, "off"), ("", None, "watch")):
            self.write_conf(conf)
            self.once()
            with open("%s/state/%s.status" % (self.tmp.name, UID)) as f:
                self.assertEqual(json.load(f)["tune"], {"mode": want}, conf)


class SameRules(unittest.TestCase):
    def test_root_and_watcher_agree_on_every_layout(self):
        import importlib.machinery
        import importlib.util
        import sys
        import tempfile
        loader = importlib.machinery.SourceFileLoader("norn_root", os.path.join(_path.ROOT, "root", "norn"))
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("norn_root", loader))
        old, sys.dont_write_bytecode = sys.dont_write_bytecode, True
        try:
            loader.exec_module(mod)
        finally:
            sys.dont_write_bytecode = old
        for cores, smt, groups in ((4, 2, 1), (8, 2, 2), (16, 2, 2), (8, 1, 2), (12, 2, 4), (2, 2, 1)):
            with tempfile.TemporaryDirectory() as t:
                fake_sys(t, cores, smt, groups)
                mod.SYS, mod.R["layout"], mod.S = t, "slice", {"cpuset": {"x": {}}}
                online, got = nl.topology(t)
                conf = dict(mod.DEFAULT_CONF, cpus="0-1")
                for name in nt.LAYOUTS:
                    self.assertEqual(mod.tune_cpus(name, conf), nt.layout_cpus(name, online, got, {0, 1}),
                                     (cores, smt, groups, name))
        self.assertEqual(mod.TUNE_LAYOUTS, nt.LAYOUTS)


class Cli(test_cli.CliBase):
    def setUp(self):
        super().setUp()
        self.env["NORN_TUNE_STATE"] = self.t + "/tune"
        self.env["NORN_SWITCH_DIR"] = self.t + "/none"
        self.env.pop("NORN_TUNE_MODE", None)
        pair = {"s": 1, "d": {"fps": 60, "low1": 40, "jitter": 0.1, "stutters": 2, "load": 2},
                "c": {"fps": 60, "low1": 46, "jitter": 0.1, "stutters": 1, "load": 2}}
        nt.save_record("steam-620", {
            "v": 1, "key": "steam-620", "appid": "620", "name": "Example", "context": {},
            "threads": {"threads": 40, "busy": 3, "busy_p90": 4, "used": 2.1, "used_p90": 2.5, "busiest": "Main",
                        "busiest_share": 0.9, "main_share": 0.9, "shared": 0.2, "moved": 0.1, "other": 0.3, "wait": 0,
                        "on_background": 0, "mhz": 3000},
            "candidates": [{"layout": "cores", "cpus": [0, 1, 2, 3], "status": "pending", "reason": "", "strikes": 0, "of": 1,
                            "pairs": [pair] * 7}]}, self.t + "/tune")

    def test_status_show_and_reset(self):
        d = self.js("tune", "--json")
        self.assertEqual((d["mode"], d["helper_mode"], d["games"][0]["appid"]), ("watch", None, "620"))
        self.assertIn("the root helper uses: not known", self.ok("tune"))
        self.assertIn("7 of 18 pairs", self.ok("tune", "status"))
        d = self.js("tune", "show", "620", "--json")
        c = d["candidates"][0]
        self.assertEqual((c["pairs"], c["pairs_needed"], round(c["result"]["low1"], 2), d["layout"]), (7, 18, 1.15, "default"))
        text = self.ok("tune", "show", "620")
        self.assertIn("1% lows +15 %", text)
        self.assertIn("Busiest thread: Main", text)
        self.ok("tune", "reset", "620")
        self.assertEqual(self.js("tune", "status", "--json")["games"], [])
        self.assertEqual(self.norn("tune", "show", "620").returncode, 1)
        self.assertEqual(self.norn("tune", "reset", "620").returncode, 1)

    def test_usage(self):
        for bad in (("tune", "show"), ("tune", "status", "620"), ("tune", "auto", "--json"), ("tune", "sometimes"),
                    ("tune", "show", "../x")):
            self.assertEqual(self.norn(*bad).returncode, 2, bad)
        self.assertEqual(self.norn("tune", "auto").returncode, 3)          # no root service here


@unittest.skipUnless(test_control.HAVE, "python3-dbus, python3-gi or dbus-daemon missing")
class Switch(test_cli.CliBase):
    @classmethod
    def setUpClass(cls):
        cls.bus = test_control.PrivateBus()

    @classmethod
    def tearDownClass(cls):
        cls.bus.close()

    def setUp(self):
        super().setUp()
        self.bus.reset()
        self.bus.write("polkit", "yes")
        self.env["DBUS_SYSTEM_BUS_ADDRESS"] = self.bus.address
        self.env.pop("NORN_TUNE_MODE", None)
        self.env["NORN_SWITCH_DIR"] = self.bus.sw
        self.env["NORN_TUNE_STATE"] = self.t + "/tune"

    def test_the_helpers_own_mode_is_shown(self):
        feature = {"configured": False, "supported": False, "applied": False, "reason": "", "switch": None}
        self.bus.status_file(text=json.dumps({"version": 1, "conf": "ok", "tune": {"mode": "auto"},
                                              "features": {"core_split": feature}}))
        self.assertEqual(self.js("tune", "--json")["helper_mode"], "auto")
        self.assertIn("the root helper uses: auto", self.ok("tune"))

    def test_the_mode_is_stored_by_the_control_service(self):
        self.ok("set", "pause", "off")
        for m in nt.MODES:
            self.ok("tune", m)
            self.assertEqual(self.bus.switches_text(), "PAUSE=off\nTUNE=%s\n" % m)
        self.ok("on")
        self.assertIn("TUNE=auto", self.bus.switches_text())      # other changes keep it
        iface = self.bus.iface()
        for feature, on in (("tune_auto", False), ("tune_fast", True), ("tune", True)):
            with self.assertRaises(Exception, msg=feature):
                iface.SetFeature(feature, on)
        self.bus.write("polkit", "no")
        self.assertEqual(self.norn("tune", "off").returncode, 1)
        self.assertIn("TUNE=auto", self.bus.switches_text())


if __name__ == "__main__":
    unittest.main()
