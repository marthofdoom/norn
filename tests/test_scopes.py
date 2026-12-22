"""The scopes layout (LAYOUT=scopes, the Steam Deck): root/norn and norn-watch against fake trees only."""
import json
import os
import signal
import unittest

import _path
import norn_common as gp
from test_helper import Base, GB, UID, read, wait_for, write
from test_watcher import fake_proc, watch

SCOPES = "LAYOUT=scopes\n"
GAME = "app-steam-app620-4111.scope"
GAME2 = "app-steam-app730-5222.scope"
COMP = "norn-companion-tool-900.scope"


class ScopeBase(Base):
    def setUp(self):
        super().setUp()
        write(self.tmp.name + "/meminfo", "MemTotal:       %d kB\n" % (16 * GB // 1024))
        self.app = self.usercg + "/app.slice"
        self.session = self.usercg + "/session.slice"
        write(self.app + "/memory.low", "0")
        write(self.session + "/memory.low", "0")
        write(self.session + "/memory.current", str(GB))
        for d in (self.usercg, self.app):
            write(d + "/cgroup.subtree_control", "cpu memory pids")
        write(self.cg + "/dmem.capacity", "drm/card0 1000\n")           # present: nothing may still be written
        self.dmem = [p + "/dmem.low" for p in self.parents + [self.app, self.session]]
        for f in self.dmem:
            write(f, "keep")
        self.write_conf(SCOPES)
        self.set_game(True)

    def scope(self, name, mem=4 * GB):
        d = self.app + "/" + name
        write(d + "/memory.current", str(mem))
        write(d + "/memory.low", "0")
        write(d + "/cpu.weight", "100")
        write(d + "/dmem.low", "keep")
        self.dmem.append(d + "/dmem.low")
        return d

    def low(self, d):
        return read(d + "/memory.low")

    def status(self):
        with open("%s/state/%s.status" % (self.tmp.name, UID)) as f:
            return json.load(f)

    def switch(self, **kv):
        path = "%s/%s.switches" % (self.swdir, UID)
        write(path + ".new", "".join("%s=%s\n" % (k.upper(), v) for k, v in kv.items()))
        os.chmod(path + ".new", 0o644)
        os.replace(path + ".new", path)

    def once(self, *args):
        r = self.run_helper(*args)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("error", r.stdout)
        return r.stdout

    def assert_untouched(self, *scopes):
        for p in self.parents + [self.app, self.session]:
            self.assertEqual(self.low(p), "0", p)
        for d in scopes:
            self.assertEqual((self.low(d), read(d + "/cpu.weight")), ("0", "100"), d)

    def assert_no_dmem(self):
        for f in self.dmem:
            if os.path.exists(f):
                self.assertEqual(read(f), "keep", f)
        for p in self.parents + [self.app]:
            self.assertNotIn("dmem", read(p + "/cgroup.subtree_control") if os.path.exists(p + "/cgroup.subtree_control") else "")


class Protect(ScopeBase):
    def test_game_scope_and_its_parents_are_protected_with_what_is_used(self):
        g = self.scope(GAME)
        self.once()
        self.assertEqual((self.low(g), read(g + "/cpu.weight")), ("max", "1000"))
        for p in self.parents:
            self.assertEqual(self.low(p), str(5 * GB), p)           # game 4 + session 1
        self.assertEqual(self.low(self.app), str(4 * GB))           # never more than the scopes use
        self.assertEqual(self.low(self.session), str(GB))
        for p in self.parents:
            self.assertEqual(read(p + "/cpu.weight"), "0")          # only the scopes get a weight
        self.assert_no_dmem()
        s = self.status()
        self.assertEqual(s["layout"], "scopes")
        self.assertEqual(s["scopes"], {"games": 1, "companions": 0, "protected_mib": 5120})
        for name in ("core_split", "cache_split", "pause"):
            f = s["features"][name]
            self.assertEqual((f["supported"], f["applied"], f["reason"]),
                             (False, False, "not available on the Steam Deck yet"), name)

    def test_two_scopes_and_a_companion_but_nothing_else(self):
        a, b, c = self.scope(GAME, 3 * GB), self.scope(GAME2, 2 * GB), self.scope(COMP, GB)
        others = [self.scope(n) for n in ("app-steam-app1-2.service", "app-steam-appX-2.scope", "xapp-steam-app1-2.scope",
                                          "norn-cache-1.scope", "app-firefox-1.scope")]
        self.once()
        for d in (a, b, c):
            self.assertEqual((self.low(d), read(d + "/cpu.weight")), ("max", "1000"), d)
        for d in others:
            self.assertEqual((self.low(d), read(d + "/cpu.weight")), ("0", "100"), d)
        self.assertEqual(self.low(self.app), str(6 * GB))
        self.assertEqual(self.low(self.usercg), str(7 * GB))

    def test_a_companion_alone_is_not_a_game(self):
        c = self.scope(COMP)
        self.once()
        self.assert_untouched(c)

    def test_capped_at_total_minus_three_gib(self):
        self.scope(GAME, 20 * GB)
        self.once()
        for p in self.parents + [self.app]:
            self.assertEqual(self.low(p), str(13 * GB), p)

    def test_a_larger_existing_protection_is_not_lowered(self):
        write(self.session + "/memory.low", "max")
        self.scope(GAME)
        self.once()
        self.assertEqual(self.low(self.session), "max")
        self.set_game(False)
        self.once()
        self.assertEqual(self.low(self.session), "max")

    def test_no_game_or_master_switch_off_writes_nothing(self):
        g = self.scope(GAME)
        self.set_game(False)
        self.once()
        self.assert_untouched(g)
        self.set_game(True)
        self.switch(protect="off")
        self.once()
        self.assert_untouched(g)
        self.assertEqual(self.status()["protect"], {"on": False, "switch": "off"})
        self.assert_no_dmem()

    def test_a_symlinked_scope_is_never_followed(self):
        elsewhere = self.tmp.name + "/elsewhere"
        write(elsewhere + "/memory.low", "0")
        write(elsewhere + "/memory.current", "5")
        os.symlink(elsewhere, self.app + "/" + GAME)
        g = self.scope(GAME2)
        os.unlink(g + "/cpu.weight")
        os.symlink(elsewhere + "/memory.low", g + "/cpu.weight")
        self.once()
        self.assertEqual(read(elsewhere + "/memory.low"), "0")
        self.assertEqual(self.low(g), "max")

    def test_split_and_pause_settings_apply_nothing(self):
        self.write_conf(SCOPES + 'CORE_SPLIT=on\nCACHE_SPLIT=on\nPAUSE="system:a.service"\n')
        write(self.cg + "/system.slice/a.service/cgroup.freeze", "0\n")
        write(self.cg + "/system.slice/cpuset.cpus", "0-15\n")
        self.scope(GAME)
        self.once()
        self.assertEqual(read(self.cg + "/system.slice/a.service/cgroup.freeze"), "0")
        self.assertEqual(read(self.cg + "/system.slice/cpuset.cpus"), "0-15")
        self.once("--reset", UID)
        self.assertEqual(read(self.cg + "/system.slice/cpuset.cpus"), "0-15")
        self.assert_no_dmem()

    def test_the_cpu_controller_is_enabled_and_turned_off_again(self):
        write(self.app + "/cgroup.subtree_control", "memory pids")
        self.scope(GAME)
        self.once()
        self.assertEqual(read(self.app + "/cgroup.subtree_control"), "+cpu")
        self.assertEqual(read(self.usercg + "/cgroup.subtree_control"), "cpu memory pids")
        self.set_game(False)
        self.once()
        self.assertEqual(read(self.app + "/cgroup.subtree_control"), "-cpu")


class Restore(ScopeBase):
    def test_game_end_stop_and_reset_put_the_originals_back(self):
        g = self.scope(GAME)
        write(g + "/cpu.weight", "200")
        pr = self.start()
        self.assertTrue(wait_for(lambda: self.low(g) == "max"))
        self.set_game(False)
        self.assertTrue(wait_for(lambda: self.low(g) == "0" and read(g + "/cpu.weight") == "200"))
        self.assertTrue(wait_for(lambda: self.low(self.app) == "0"))
        self.set_game(True)
        self.assertTrue(wait_for(lambda: self.low(g) == "max"))
        self.stop(pr)
        self.assertEqual((self.low(g), read(g + "/cpu.weight")), ("0", "200"))
        for p in self.parents + [self.app, self.session]:
            self.assertEqual(self.low(p), "0")
        self.assertFalse(os.path.exists(self.tmp.name + "/state/%s.state" % UID))
        self.assert_no_dmem()

    def test_after_a_crash_the_start_restores_and_keeps_the_first_originals(self):
        g = self.scope(GAME)
        pr = self.start()
        self.assertTrue(wait_for(lambda: self.low(g) == "max"))
        pr.send_signal(signal.SIGKILL)
        pr.wait()
        self.once()                             # restart with the game still running
        self.once("--reset", UID)
        self.assert_untouched(g)
        self.assert_no_dmem()

    def test_reset_with_the_settings_file_gone_restores_without_dmem(self):
        g = self.scope(GAME)
        self.once()
        os.unlink(self.conf)
        self.once("--reset", UID)
        self.assert_untouched(g)
        self.assert_no_dmem()

    def test_the_settings_file_going_away_mid_run_restores_and_writes_no_dmem(self):
        g = self.scope(GAME)
        pr = self.start()
        self.assertTrue(wait_for(lambda: self.low(g) == "max"))
        os.unlink(self.conf)
        self.assertTrue(wait_for(lambda: self.low(g) == "0" and self.low(self.usercg) == "0"))
        self.stop(pr)
        self.assert_no_dmem()

    def test_master_switch_off_restores_within_a_pass_and_on_applies_again(self):
        g = self.scope(GAME)
        pr = self.start()
        self.assertTrue(wait_for(lambda: self.low(g) == "max"))
        self.switch(protect="off")
        self.assertTrue(wait_for(lambda: self.low(g) == "0" and self.low(self.usercg) == "0"))
        self.switch(protect="on")
        self.assertTrue(wait_for(lambda: self.low(g) == "max"))
        self.stop(pr)

    def test_a_scope_that_vanishes_is_forgotten(self):
        g, h = self.scope(GAME), self.scope(GAME2)
        pr = self.start()
        self.assertTrue(wait_for(lambda: self.low(h) == "max"))
        for n in os.listdir(g):
            os.unlink(g + "/" + n)
        os.rmdir(g)
        state = self.tmp.name + "/state/%s.state" % UID
        self.assertTrue(wait_for(lambda: GAME not in read(state)))
        self.assertEqual(self.low(h), "max")
        out = self.stop(pr)
        self.assertNotIn("error", out)
        self.assertEqual(self.low(h), "0")


class SliceMode(ScopeBase):
    def test_without_the_setting_scopes_are_not_looked_at(self):
        for conf in ("CORE_SPLIT=off\n", "LAYOUT=slice\n"):
            self.write_conf(conf)
            g = self.scope(GAME)
            self.with_gaming()
            self.once()
            self.assertEqual(self.low(g), "0")
            self.assertEqual(self.low(self.usercg), str(12 * GB))       # session 2 + gaming 10, the slice way
            self.assertEqual(read(self.usercg + "/cpu.weight"), "1000")
            self.assertEqual(self.status()["layout"], "slice")

    def test_the_master_switch_works_in_slice_mode_too(self):
        self.write_conf("LAYOUT=slice\n")
        self.with_gaming()
        self.add_guest("qemu.slice", GB)
        pr = self.start()
        self.assertTrue(wait_for(lambda: self.low(self.usercg) != "0"))
        self.switch(protect="off")
        self.assertTrue(wait_for(lambda: self.low(self.usercg) == "0"
                                 and read(self.cg + "/qemu.slice/cpu.weight") == "100"))
        self.assertEqual(read(self.usercg + "/cpu.weight"), "100")
        self.stop(pr)

    def test_an_unknown_layout_applies_nothing(self):
        self.write_conf("LAYOUT=scope\n")
        g = self.scope(GAME)
        self.with_gaming()
        for p in self.parents:
            write(p + "/memory.low", "0")
        self.assertIn("LAYOUT must be", self.run_helper().stdout)
        self.assert_untouched(g)


class ForcedLayout(ScopeBase):
    """The Deck's unit states the layout: without a usable settings file that says the same, nothing is written."""

    def sentinels(self):
        for p in self.parents:
            write(p + "/memory.low", "123")
            write(p + "/cpu.weight", "900")

    def assert_nothing(self, *scopes):
        for p in self.parents:
            self.assertEqual((self.low(p), read(p + "/cpu.weight")), ("123", "900"), p)
            self.assertNotIn("dmem", read(p + "/cgroup.subtree_control") if os.path.exists(p + "/cgroup.subtree_control") else "")
        for f in self.dmem:
            self.assertEqual(read(f), "keep", f)
        for d in scopes:
            self.assertEqual((self.low(d), read(d + "/cpu.weight")), ("0", "100"), d)
        self.assertFalse(os.path.exists(self.usercg + "/gaming.slice"))

    def deck(self, *args):
        r = self.run_helper(*args, NORN_LAYOUT="scopes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("error", r.stdout)

    def test_a_missing_refused_or_other_file_at_start_applies_nothing(self):
        g = self.scope(GAME)
        self.sentinels()
        os.unlink(self.conf)
        self.deck()
        self.assert_nothing(g)
        self.assertEqual(self.status()["layout"], "")
        for text, mode in ((SCOPES, 0o664), ("LAYOUT=slice\nCORE_SPLIT=on\n", 0o644), ("CORE_SPLIT=on\n", 0o644),
                           ("LAYOUT=x\n", 0o644)):
            self.write_conf(text, mode)
            self.deck()
            self.assert_nothing(g)
            self.deck("--reset", UID)
            self.assert_nothing(g)

    def test_reset_after_a_clean_stop_and_a_removed_file_writes_nothing(self):
        g = self.scope(GAME)
        pr = self.start(NORN_LAYOUT="scopes")
        self.assertTrue(wait_for(lambda: self.low(g) == "max"))
        self.stop(pr)
        self.assertEqual(self.low(g), "0")
        os.unlink(self.conf)
        self.sentinels()
        self.deck("--reset", UID)
        self.assert_nothing(g)

    def test_the_file_vanishing_while_running_puts_back_and_applies_nothing(self):
        g = self.scope(GAME)
        pr = self.start(NORN_LAYOUT="scopes")
        self.assertTrue(wait_for(lambda: self.low(g) == "max"))
        os.unlink(self.conf)
        self.assertTrue(wait_for(lambda: self.low(g) == "0"))
        out = self.stop(pr)
        self.assertNotIn("error", out)
        for f in self.dmem:
            self.assertEqual(read(f), "keep", f)
        self.assertFalse(os.path.exists(self.usercg + "/gaming.slice"))

    def test_the_units_state_the_layout(self):
        for name in ("norn@.service", "norn-watch.service"):
            with open(os.path.join(_path.ROOT, "deck", name)) as f:
                self.assertIn("\n[Service]\n", f.read().split("Environment=NORN_LAYOUT=scopes")[0])


class UserSide(unittest.TestCase):
    PREFIX = "/user.slice/user-1000.slice/user@1000.service/"

    def test_cgroup_rules(self):
        p = self.PREFIX
        self.assertTrue(gp.in_game_scope(p + "app.slice/" + GAME))
        for bad in (p + "app.slice/steam-launcher.service", p + "app.slice/app-steam-appX-1.scope",
                    p + "session.slice/" + GAME, "/" + GAME, None):
            self.assertFalse(gp.in_game_scope(bad), bad)
        for keep in (p + "app.slice/" + GAME, p + "app.slice/" + COMP, p + "app.slice/steam-launcher.service",
                     p + "session.slice/gamescope-session.service"):
            self.assertTrue(gp.stays_in_place(keep), keep)
        self.assertFalse(gp.stays_in_place(p + "app.slice/app-thing-1.scope"))

    def test_the_layout_setting_is_read_by_the_helpers_rules(self):
        import tempfile
        with tempfile.TemporaryDirectory() as t:
            f = t + "/norn.conf"
            me = os.getuid()
            self.assertEqual(gp.conf_layout(f, me), "slice")
            for text, want in (("LAYOUT=scopes\n", "scopes"), ('LAYOUT="scopes"\n', "scopes"), ("# LAYOUT=scopes\n", "slice"),
                               ("LAYOUT=x\n", None)):
                write(f, text)
                os.chmod(f, 0o644)
                self.assertEqual(gp.conf_layout(f, me), want, text)
            write(f, "LAYOUT=scopes\n")
            self.assertEqual(gp.conf_layout(f, me + 1), "slice")
            os.chmod(f, 0o666)
            self.assertEqual(gp.conf_layout(f, me), "slice")


class Watcher(unittest.TestCase):
    PREFIX = UserSide.PREFIX

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (gp.scan, gp.load, gp.load_launchers, gp.cgroup_path, gp.conf_layout, gp.gm_call, gp.session_bus)
        self.cg = {}
        self.procs = {1: fake_proc(1, "init", 1)}
        gp.scan = lambda uid=None: self.procs
        gp.load = lambda path=None: ([{"name": "T", "match": "tool", "enabled": True},
                                      {"name": "S", "match": "steam", "enabled": True}], "ok")
        gp.load_launchers = lambda path=None: ({"modorganizer.exe"}, set())
        gp.cgroup_path = lambda pid: self.PREFIX + self.cg.get(pid, "app.slice/other.scope")
        gp.conf_layout = lambda *a: "scopes"
        gp.session_bus = lambda: None
        gp.gm_call = lambda bus, m, sig, args, timeout=5: 1 if m == "QueryStatusByPID" else 0
        self.sig = self.tmp.name + "/norn/game-active"
        self.w = watch.Watcher(False, self.tmp.name + "/registered.json", self.sig)
        self.moved, self.lines = [], []
        self.w.move = lambda name, pids: self.moved.append((name, pids))
        self.saved_log, watch.log = watch.log, self.lines.append

    def tearDown(self):
        gp.scan, gp.load, gp.load_launchers, gp.cgroup_path, gp.conf_layout, gp.gm_call, gp.session_bus = self.saved
        watch.log = self.saved_log
        self.tmp.cleanup()

    def add(self, pid, comm, ppid=1, argv=None, cg=None):
        p = fake_proc(pid, comm)
        p.ppid = ppid
        if argv:
            p.argv = argv
        self.procs[pid] = p
        if cg:
            self.cg[pid] = cg

    def reaper(self, cg):
        self.add(10, "reaper", argv=["/x/reaper", "SteamLaunch", "AppId=620", "--"], cg=cg)

    def test_a_game_in_its_scope_is_active_and_stays_there(self):
        self.reaper("app.slice/" + GAME)
        self.add(11, "game", ppid=10, cg="app.slice/" + GAME)
        self.add(20, "steam", cg="app.slice/steam-launcher.service")
        self.w.tick()
        self.assertTrue(os.path.exists(self.sig))
        self.assertEqual(self.moved, [])

    def test_a_game_outside_a_scope_gives_no_signal(self):
        self.reaper("app.slice/steam-launcher.service")
        self.w.tick()
        self.assertFalse(os.path.exists(self.sig))
        self.assertTrue([x for x in self.lines if "outside a Steam game scope" in x])

    def test_a_launcher_alone_is_not_a_game(self):
        self.reaper("app.slice/" + GAME)
        self.add(11, "ModOrganizer.exe", ppid=10, cg="app.slice/" + GAME)
        self.w.tick()
        self.assertFalse(os.path.exists(self.sig))

    def test_a_forced_layout_without_a_usable_file_does_nothing(self):
        conf = self.tmp.name + "/norn.conf"
        gp.conf_layout = self.saved[4]              # the real reader
        keys = ("NORN_CONF", "NORN_CONF_OWNER", "NORN_LAYOUT", "NORN_SWITCH_DIR")
        old = {k: os.environ.get(k) for k in keys}
        os.environ.update(NORN_CONF=conf, NORN_CONF_OWNER=str(os.getuid()), NORN_LAYOUT="scopes",
                          NORN_SWITCH_DIR=self.tmp.name)
        calls = []
        self.w.cache.update = lambda procs, games: calls.append("ram")
        self.w.sdcache.update = lambda procs, games: calls.append("sd")
        self.reaper("app.slice/" + GAME)
        self.add(11, "game", ppid=10, cg="app.slice/" + GAME)
        self.add(30, "tool", cg="app.slice/app-thing-1.scope")

        def put(text, mode):
            if os.path.lexists(conf):
                os.unlink(conf)
            if text is not None:
                write(conf, text)
                os.chmod(conf, mode)

        def look():
            del calls[:], self.moved[:]
            self.w.tick()
            return os.path.exists(self.sig), bool(self.moved), calls
        try:
            for text, mode in ((None, 0), (SCOPES + "SD_PRELOAD=on\n", 0o664), ("LAYOUT=slice\nSD_PRELOAD=on\n", 0o644)):
                put(text, mode)
                self.assertEqual(look(), (False, False, []), (text, mode))
            put(SCOPES + "SD_PRELOAD=on\n", 0o644)
            self.assertEqual(look(), (True, True, ["sd"]))
            put(None, 0)                                        # vanishes while running
            self.assertEqual(look(), (False, False, []))
        finally:
            for k, v in old.items():
                os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)

    def test_sd_preload_runs_only_when_switched_on(self):
        calls = []
        self.w.sdcache.update = lambda procs, games: calls.append("update")
        self.w.sdcache.stop_all = lambda: calls.append("stop")
        saved = gp.sd_preload_on
        try:
            for on, want in ((False, "stop"), (True, "update")):
                gp.sd_preload_on = lambda: on
                del calls[:]
                self.w.tick()
                self.assertEqual(calls, [want])
        finally:
            gp.sd_preload_on = saved

    def test_companions_are_moved_and_the_ram_cache_stays_off_and_says_so_once(self):
        updates = []
        self.w.cache.update = lambda *a: updates.append(a)
        self.add(30, "tool")
        self.w.tick()
        self.w.tick()
        self.assertEqual(self.moved[0], ("T", [30]))
        self.assertEqual(updates, [])
        self.assertEqual(len([x for x in self.lines if "RAM cache off" in x and "Steam Deck" in x]), 1)

    def test_the_companion_scope_is_made_in_app_slice(self):
        calls = []

        class Bus:
            def call_blocking(self, *a, **k):
                calls.append(a[5])
        try:
            import dbus  # noqa: F401
        except ImportError:
            self.skipTest("no dbus")
        w = watch.Watcher(False, self.tmp.name + "/r.json", self.sig)
        w.scopes, w.bus, w.procs = True, Bus(), {999999999: fake_proc(999999999, "tool")}
        w.move("My Tool", [999999999])
        unit, _mode, props, _aux = calls[0]
        self.assertEqual(unit, "norn-companion-my-tool-999999999.scope")
        self.assertEqual(str(dict(props)["Slice"]), "app.slice")


if __name__ == "__main__":
    unittest.main()
