"""Launcher vs game logic, game-active signal, shortcuts.vdf names. Fake process trees and files only."""
import importlib.util
import json
import os
import random
import struct
import tempfile
import time
import unittest

import _path
import norn_common as gp

spec = importlib.util.spec_from_file_location("watch", os.path.join(_path.ROOT, "src", "norn-watch.py"))
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)

LAU, IGN = gp.load_launchers("/nonexistent")


def proc(pid, ppid, comm, argv=None, exe="", start=5):
    p = gp.Proc()
    p.pid, p.ppid, p.start, p.comm = pid, ppid, start, comm
    p.argv = argv if argv is not None else [comm]
    p.exe, p.nice, p.rss = exe, 0, 1
    return p


def wine(pid, ppid, exe_name, comm=None):
    """A Wine process: argv[0] is the Windows path, exe is the loader, comm is the (cut) file name."""
    return proc(pid, ppid, comm or exe_name[:15], ["C:\\Games\\" + exe_name], "/opt/proton/files/bin/wine64-preloader")


def tree(*extra, appid="100"):
    out = {1: proc(1, 0, "init"), 10: proc(10, 1, "reaper", ["/s/reaper", "SteamLaunch", "AppId=" + appid], "/s/reaper")}
    for p in extra:
        out[p.pid] = p
    return out


def active(procs):
    return gp.tree_active(procs, 10, LAU, IGN)


class Launcher(unittest.TestCase):
    PLUMBING = ("services.exe", "winedevice.exe", "plugplay.exe", "svchost.exe", "explorer.exe", "rpcss.exe",
                "conhost.exe", "xalia.exe", "usvfs_proxy_x64.exe", "QtWebEngineProcess.exe")

    def mo2(self, *extra):
        base = [wine(20, 10, "ModOrganizer.exe")]
        for i, n in enumerate(self.PLUMBING):
            base.append(wine(30 + i, 20, n))
        return tree(*(base + list(extra)))

    def test_plain_game_is_active(self):
        self.assertTrue(active(tree(wine(20, 10, "Game.exe"))))
        self.assertTrue(active(tree(proc(20, 10, "nativegame", ["/g/nativegame"], "/g/nativegame"))))

    def test_launcher_alone_is_not(self):
        self.assertFalse(active(self.mo2()))
        self.assertFalse(active(tree(wine(20, 10, "Vortex.exe"), wine(21, 20, "services.exe"))))

    def test_tool_running_is_not(self):
        for tool in ("SSEEdit.exe", "SSEEdit64.exe", "DynDOLODx64.exe", "LOOT.exe", "Pandora Behaviour Engine+.exe",
                     "BodySlide x64.exe", "CreationKit.exe", "Wrye Bash.exe", "NifSkope.exe", "FNIS.exe",
                     "Cathedral Assets Optimizer.exe", "Synthesis.exe", "TexGenx64.exe", "OutfitStudio x64.exe"):
            self.assertFalse(active(self.mo2(wine(90, 20, tool))), tool)

    def test_game_under_launcher_is_active(self):
        self.assertTrue(active(self.mo2(wine(90, 20, "SkyrimSE.exe"))))
        self.assertTrue(active(self.mo2(wine(90, 20, "SkyrimSE.exe"), wine(91, 90, "crashhandler.exe"))))

    def test_names_are_case_insensitive_and_split_on_both_separators(self):
        p = proc(90, 20, "x", ["Z:/home/u/Games/SKYRIM.EXE"], "/w")
        self.assertTrue(active(self.mo2(p)))
        p = proc(90, 20, "x", ["Z:\\tools\\sseedit.EXE"], "/w")
        self.assertFalse(active(self.mo2(p)))
        self.assertFalse(active(tree(proc(20, 10, "x", ["c:\\MODORGANIZER.EXE"], "/w"))))

    def test_comm_cut_to_15_characters(self):
        # launcher known only by its cut comm
        self.assertFalse(active(tree(proc(20, 10, "ModOrganizer.ex", ["wine"], "/w"))))
        # a long tool name known only by comm, cut
        cut = proc(90, 20, "usvfs_proxy_x64", ["wine"], "/w")
        self.assertFalse(active(self.mo2(cut)))
        # a long game name: argv[0] has the full name, comm is cut
        self.assertTrue(active(self.mo2(proc(90, 20, "VeryLongGameNam", ["C:\\g\\VeryLongGameName.exe"], "/w"))))

    def test_user_additions_and_corrupt_files(self):
        with tempfile.TemporaryDirectory() as d:
            f = d + "/launchers.json"
            with open(f, "w") as fh:
                json.dump({"launchers": ["MyManager.exe"], "ignore": ["MyHelper*.exe", 5, None]}, fh)
            lau, ign = gp.load_launchers(f)
            procs = tree(wine(20, 10, "mymanager.exe"), wine(21, 20, "MyHelperTool.exe"))
            self.assertFalse(gp.tree_active(procs, 10, lau, ign))
            procs[22] = wine(22, 20, "Other.exe")
            self.assertTrue(gp.tree_active(procs, 10, lau, ign))
            for text in ("not json", "[1,2]", '{"launchers": 5}', ""):
                with open(f, "w") as fh:
                    fh.write(text)
                self.assertEqual(gp.load_launchers(f), (gp.LAUNCHERS, gp.IGNORE), text)
            self.assertEqual(gp.load_launchers(d + "/missing.json"), (gp.LAUNCHERS, gp.IGNORE))


class WatcherLaunchers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sig = self.tmp.name + "/run/norn/game-active"
        self.calls = []
        self.procs = {}
        self.saved = (gp.session_bus, gp.gm_call, gp.scan, gp.load, gp.load_launchers, gp.cgroup_path)
        self.cgroup = "/user.slice/user-1.slice/user@1.service/gaming.slice/app.scope"
        gp.cgroup_path = lambda pid: self.cgroup
        gp.session_bus = lambda: object()
        self.sig_at_call = []
        gp.gm_call = lambda bus, m, sig, args, timeout=5: (self.calls.append((m, args[0])) or
                                                           self.sig_at_call.append(os.path.lexists(self.sig)) or
                                                           (1 if m == "QueryStatusByPID" else 0))
        gp.scan = lambda uid=None: self.procs
        gp.load = lambda path=None: ([], "ok")
        gp.load_launchers = lambda path=None: (LAU, IGN)
        self.w = watch.Watcher(False, self.tmp.name + "/run/registered.json", self.sig)

    def tearDown(self):
        gp.session_bus, gp.gm_call, gp.scan, gp.load, gp.load_launchers, gp.cgroup_path = self.saved
        self.tmp.cleanup()

    def regs(self):
        return [c for c in self.calls if c[0] == "RegisterGameByPID"]

    def test_launcher_alone_registers_nothing_and_signals_nothing(self):
        self.procs = tree(wine(20, 10, "ModOrganizer.exe"))
        self.w.tick()
        self.assertEqual(self.regs(), [])
        self.assertFalse(os.path.lexists(self.sig))

    def test_plain_game_registers_and_signals_then_cleans_up(self):
        self.procs = tree(wine(20, 10, "Game.exe"))
        self.w.tick()
        self.assertEqual(self.regs(), [("RegisterGameByPID", 10)])
        self.assertTrue(os.path.isfile(self.sig))
        self.w.tick()
        self.assertEqual(len(self.regs()), 1)
        self.w.shutdown()
        self.assertFalse(os.path.lexists(self.sig))
        self.assertIn(("UnregisterGameByPID", 10), self.calls)

    def test_handover_does_not_flap_but_a_real_end_does(self):
        game = tree(wine(20, 10, "ModOrganizer.exe"), wine(21, 20, "SkyrimSE.exe"))
        self.procs = game
        self.w.tick()
        self.assertTrue(os.path.isfile(self.sig))
        self.procs = tree(wine(20, 10, "ModOrganizer.exe"))          # the game exits; launcher alone
        self.w.tick()                                                # first inactive tick: still active
        self.assertTrue(os.path.isfile(self.sig))
        self.assertNotIn(("UnregisterGameByPID", 10), self.calls)
        self.procs = tree(wine(20, 10, "ModOrganizer.exe"), wine(22, 20, "SkyrimSE.exe", ))   # a new game: counter resets
        self.w.tick()
        self.procs = tree(wine(20, 10, "ModOrganizer.exe"))
        self.w.tick()
        self.assertTrue(os.path.isfile(self.sig))
        self.w.tick()                                                # second in a row: leaves
        self.assertFalse(os.path.lexists(self.sig))
        self.assertIn(("UnregisterGameByPID", 10), self.calls)

    def test_launcher_first_then_game_is_registered_once_it_runs(self):
        self.procs = tree(wine(20, 10, "ModOrganizer.exe"))
        self.w.tick()
        self.procs = tree(wine(20, 10, "ModOrganizer.exe"), wine(21, 20, "SkyrimSE.exe"))
        self.w.tick()
        self.assertEqual(self.regs(), [("RegisterGameByPID", 10)])
        self.assertTrue(os.path.isfile(self.sig))

    def test_game_exit_removes_the_signal_at_once(self):
        self.procs = tree(wine(20, 10, "Game.exe"))
        self.w.tick()
        self.procs = {1: proc(1, 0, "init")}
        self.w.tick()
        self.assertFalse(os.path.lexists(self.sig))

    def test_a_crash_leftover_is_removed_at_start(self):
        os.makedirs(os.path.dirname(self.sig))
        open(self.sig, "w").close()
        self.w.recover()
        self.assertFalse(os.path.lexists(self.sig))

    def test_a_crashed_watcher_cannot_leave_the_reaper_registered(self):
        self.procs = tree(wine(20, 10, "Game.exe"))
        self.w.tick()
        w2 = watch.Watcher(False, self.tmp.name + "/run/registered.json", self.sig)     # restart after a kill
        self.calls.clear()
        w2.recover()
        self.assertIn(("UnregisterGameByPID", 10), self.calls)


class WatcherSignalRules(WatcherLaunchers):
    def test_a_game_outside_gaming_slice_is_registered_but_gets_no_game_mode(self):
        self.cgroup = "/user.slice/user-1.slice/user@1.service/app.slice/app-x.scope"
        lines = []
        saved, watch.log = watch.log, lines.append
        try:
            self.procs = tree(wine(20, 10, "Game.exe"))
            self.w.tick()
            self.w.tick()
        finally:
            watch.log = saved
        self.assertEqual(self.regs(), [("RegisterGameByPID", 10)])
        self.assertFalse(os.path.lexists(self.sig))
        self.assertEqual(len([l for l in lines if "outside gaming.slice" in l]), 1)

    def test_the_reapers_own_group_decides_not_the_launcher_or_game_process(self):
        # the launcher sits in gaming.slice, the game process does not; the reaper's own group decides
        gp.cgroup_path = lambda pid: (self.cgroup if pid in (10, 20) else "/user.slice/other.scope")
        self.procs = tree(wine(20, 10, "ModOrganizer.exe"), wine(21, 20, "SkyrimSE.exe"))
        self.w.tick()
        self.assertTrue(os.path.lexists(self.sig))

    def test_a_companion_in_gaming_slice_does_not_make_the_game_eligible(self):
        gp.cgroup_path = lambda pid: (self.cgroup if pid == 99 else "/user.slice/other.scope")   # only a companion
        self.procs = tree(wine(20, 10, "Game.exe"), proc(99, 20, "overlay", ["overlay"], "/o"))
        self.w.tick()
        self.assertFalse(os.path.lexists(self.sig))
        self.assertEqual(self.regs(), [("RegisterGameByPID", 10)])

    def test_the_signal_is_written_before_any_gamemode_call(self):
        self.procs = tree(wine(20, 10, "Game.exe"))
        self.w.tick()
        self.assertTrue(self.sig_at_call and all(self.sig_at_call))

    def test_a_launcher_named_in_the_reaper_arguments_is_a_launcher_from_the_first_tick(self):
        procs = tree()
        procs[10].argv += ["--", "proton", "waitforexitandrun", "/games/mods/ModOrganizer.exe"]
        self.assertFalse(gp.tree_active(procs, 10, LAU, IGN))
        procs[21] = wine(21, 10, "SkyrimSE.exe")
        self.assertTrue(gp.tree_active(procs, 10, LAU, IGN))
        self.procs = tree()
        self.procs[10].argv += ["--", "C:\\mods\\ModOrganizer.exe"]
        self.w.tick()
        self.assertEqual(self.regs(), [])


class IgnoreAdditions(unittest.TestCase):
    def test_more_tools_and_plumbing(self):
        for n in ("SSEEdit 4.exe", "SSEEdit 4.1.5.exe", "FO4Edit64 4.exe", "winedbg.exe", "werfault.exe",
                  "rundll32.exe", "cmd.exe", "msiexec.exe", "winemenubuilder.exe", "msedgewebview2.exe",
                  "regedit.exe", "xLODGen.exe", "SSELODGen.exe", "zEdit.exe", "PGPatcher.exe", "ParallaxGen.exe"):
            procs = tree(wine(20, 10, "ModOrganizer.exe"), wine(21, 20, n))
            self.assertFalse(gp.tree_active(procs, 10, LAU, IGN), n)

    def test_a_long_game_name_starting_like_a_tool_is_not_ignored(self):
        procs = tree(wine(20, 10, "ModOrganizer.exe"),
                     proc(21, 20, "TestDriveUnlimi", ["C:\\g\\TestDriveUnlimited2.exe"], "/w"))
        self.assertTrue(gp.tree_active(procs, 10, LAU, IGN))


class LauncherRows(unittest.TestCase):
    def test_a_launcher_only_tree_is_shown_as_launcher(self):
        with tempfile.TemporaryDirectory() as d:
            saved = os.environ.get("NORN_CONFIG")
            os.environ["NORN_CONFIG"] = d + "/c.json"
            try:
                procs = tree(wine(20, 10, "ModOrganizer.exe"))
                c = gp.Collector(gp.GameNames(d))
                c.scan = lambda: procs
                c.cgroup_of = lambda pid: "/user.slice/gaming.slice/x"
                c.service_active = lambda user, unit: True
                c.gamemode = lambda: (True, set(), 0)
                rows = {r[1]: r for r in c.collect()["rows"]}
                self.assertEqual(rows[10][2], "Launcher")
                procs[21] = wine(21, 20, "SkyrimSE.exe")
                rows = {r[1]: r for r in c.collect()["rows"]}
                self.assertEqual(rows[10][2], "Game")
            finally:
                if saved is None:
                    del os.environ["NORN_CONFIG"]
                else:
                    os.environ["NORN_CONFIG"] = saved


class Signal(unittest.TestCase):
    def test_fresh_stale_future_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            f = d + "/game-active"
            open(f, "w").close()
            now = time.time()
            for age, want in ((0, True), (14, True), (16, False), (-4, True), (-6, False)):
                os.utime(f, (now - age, now - age))
                self.assertIs(gp.signal_fresh(f, now), want, age)
            os.unlink(f)
            open(d + "/real", "w").close()
            os.symlink(d + "/real", f)
            self.assertFalse(gp.signal_fresh(f))
            self.assertFalse(gp.signal_fresh(d + "/missing"))
            self.assertFalse(gp.signal_fresh(None))


def entry(idx, appid, name, key_app=b"AppName", key_id=b"appid"):
    return (b"\x00" + str(idx).encode() + b"\x00" + b"\x02" + key_id + b"\x00" + struct.pack("<i", appid)
            + b"\x01" + key_app + b"\x00" + name.encode() + b"\x00" + b"\x01Exe\x00/x\x00" + b"\x08")


def vdf(*entries):
    return b"\x00shortcuts\x00" + b"".join(entries) + b"\x08\x08"


class Shortcuts(unittest.TestCase):
    A = 3000000000 - (1 << 32)       # as a signed int32

    def test_parse_and_unsigned_ids(self):
        got = gp.shortcut_names(vdf(entry(0, self.A, "My Game"), entry(1, 7, "Small")))
        self.assertEqual(got, {3000000000: "My Game", 7: "Small"})

    def test_keys_are_case_insensitive(self):
        got = gp.shortcut_names(vdf(entry(0, self.A, "Loud", key_app=b"APPNAME", key_id=b"AppId")))
        self.assertEqual(got, {3000000000: "Loud"})

    def test_every_truncation_is_tolerated(self):
        data = vdf(entry(0, self.A, "My Game"), entry(1, 5, "Second"))
        for n in range(len(data) + 1):
            got = gp.shortcut_names(data[:n])
            self.assertTrue(set(got.values()) <= {"My Game", "Second"})
        self.assertEqual(len(gp.shortcut_names(data[:-3])), 2)       # only the closing bytes are missing

    def test_garbage_does_not_loop_or_raise(self):
        rnd = random.Random(7)
        for _ in range(300):
            gp.shortcut_names(bytes(rnd.randrange(256) for _ in range(rnd.randrange(0, 200))))
        gp.shortcut_names(b"\x00a\x00" * 5000)                         # deep nesting
        gp.shortcut_names(b"\x02appid\x00\x01")
        gp.shortcut_names(b"\x01" * 1000)
        gp.shortcut_names(b"")

    def test_names_for_both_id_forms_and_fallbacks(self):
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(home + "/.local/share/Steam/userdata/123/config")
            os.makedirs(home + "/.local/share/Steam/userdata/456/config")
            path = home + "/.local/share/Steam/userdata/123/config/shortcuts.vdf"
            with open(path, "wb") as f:
                f.write(vdf(entry(0, self.A, "My Game")))
            names = gp.GameNames(home)
            self.assertEqual(names.name("3000000000"), "My Game")
            self.assertEqual(names.name(str((3000000000 << 32) | 0x02000000)), "My Game")        # 64-bit id
            self.assertEqual(names.name("3000000001"), "Non-Steam game (AppId 3000000001)")
            self.assertEqual(names.name("42"), "Steam game (AppId 42)")
            # cached by mtime: unchanged file is not parsed again
            cached = names.shortcuts[path]
            names.name("3000000000")
            self.assertIs(names.shortcuts[path], cached)
            with open(path, "wb") as f:
                f.write(vdf(entry(0, self.A, "Renamed")))
            os.utime(path, (time.time() + 5, time.time() + 5))
            self.assertEqual(names.name("3000000000"), "Renamed")

    def test_a_manifest_wins(self):
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(home + "/.local/share/Steam/steamapps")
            with open(home + "/.local/share/Steam/steamapps/appmanifest_77.acf", "w") as f:
                f.write('"AppState"\n{\n"name" "From Manifest"\n}\n')
            self.assertEqual(gp.GameNames(home).name("77"), "From Manifest")


if __name__ == "__main__":
    unittest.main()
