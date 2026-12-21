import json
import os
import tempfile
import unittest

import _path  # noqa: F401
import norn_common as gp


def proc(comm="app", argv=None, exe="", pid=100, ppid=1):
    p = gp.Proc()
    p.pid, p.ppid, p.start, p.comm = pid, ppid, 1, comm
    p.argv, p.exe, p.nice, p.rss = argv if argv is not None else [exe or comm], exe, 0, 4096
    return p


class MatchRules(unittest.TestCase):
    def test_name_rule_is_case_insensitive_and_exact(self):
        p = proc("x", ["/opt/SimHub/SimHubWPF.exe"], "/usr/bin/wine64")
        self.assertTrue(gp.matches("simhubwpf.exe", p))
        self.assertFalse(gp.matches("simhub", p))        # no substring matching

    def test_name_rule_uses_comm_and_wine_backslash_paths(self):
        self.assertTrue(gp.matches("Discord", proc("discord")))
        p = proc("x", ["C:\\Games\\Tool.exe"], "/usr/bin/wine")
        self.assertTrue(gp.matches("tool.exe", p))

    def test_path_rule_needs_exact_exe_or_argv0(self):
        p = proc("obs", ["/usr/bin/obs", "--x"], "/usr/bin/obs")
        self.assertTrue(gp.matches("/usr/bin/obs", p))
        self.assertFalse(gp.matches("/usr/bin/obs2", p))
        self.assertFalse(gp.matches("/usr/bin", p))

    def test_empty_rule_matches_nothing(self):
        self.assertFalse(gp.matches("", proc("a")))

    def test_protected(self):
        self.assertTrue(gp.is_protected(proc("systemd")))
        self.assertTrue(gp.is_protected(proc("python3", ["python3", "/x/norn-gui.py"])))
        self.assertFalse(gp.is_protected(proc("discord")))

    def test_reaper(self):
        argv = ["/x/reaper", "SteamLaunch", "AppId=730", "--", "game"]
        self.assertTrue(gp.is_reaper(proc("reaper", argv)))
        self.assertEqual(gp.appid(proc("reaper", argv)), "730")
        self.assertFalse(gp.is_reaper(proc("reaper", ["/x/reaper", "other"])))

    def test_slug_and_gaming_slice(self):
        self.assertEqual(gp.slug("My App!"), "my-app")
        self.assertEqual(gp.slug("!!!"), "app")
        self.assertTrue(gp.in_gaming_slice("/user.slice/x/gaming.slice/a.scope"))
        self.assertFalse(gp.in_gaming_slice("/user.slice/x/mygaming.slice/a"))
        self.assertFalse(gp.in_gaming_slice(None))


class Interpreters(unittest.TestCase):
    def test_bare_interpreters_are_recognised(self):
        for n in ("python3", "python3.13", "/usr/bin/bash", "sh", "dash", "zsh", "perl", "ruby", "node", "java",
                  "wine64-preloader", "wine", "C:\\x\\Python3"):
            self.assertTrue(gp.is_interpreter(n), n)
        for n in ("discord", "/opt/tool/run.sh", "SimHub.exe", "pythonista", "obs"):
            self.assertFalse(gp.is_interpreter(n), n)

    def test_interpreter_rules_never_match(self):
        p = proc("python3", ["python3", "/opt/app/main.py"], "/usr/bin/python3")
        self.assertFalse(gp.matches("python3", p))
        self.assertFalse(gp.matches("/usr/bin/python3", p))

    def test_script_apps_match_by_script(self):
        p = proc("python3", ["/usr/bin/python3", "-u", "/opt/app/main.py", "x"], "/usr/bin/python3")
        self.assertEqual(gp.script_arg(p), "/opt/app/main.py")
        self.assertTrue(gp.matches("/opt/app/main.py", p))
        self.assertTrue(gp.matches("main.py", p))
        self.assertFalse(gp.matches("/opt/app/other.py", p))

    def test_code_flags_give_no_script(self):
        for argv in (["python3", "-c", "print(1)"], ["bash", "-lc", "x.sh"], ["perl", "-e", "1"],
                     ["python3", "-m", "http.server"], ["ruby", "-e", "1"]):
            p = proc("x", argv, "/usr/bin/" + argv[0])
            self.assertIsNone(gp.script_arg(p), argv)
            self.assertFalse(gp.matches("http.server", p))
        j = proc("java", ["java", "-Xmx2g", "-jar", "/opt/a.jar"], "/usr/bin/java")
        self.assertEqual(gp.script_arg(j), "/opt/a.jar")

    def test_relative_script_resolved_against_cwd(self):
        p = proc("python3", ["python3", "tool.py"], "/usr/bin/python3", pid=77)
        saved = gp.proc_cwd
        gp.proc_cwd = lambda pid: "/opt/work"
        try:
            name, match = gp.suggest(p)
            self.assertEqual((name, match), ("tool.py", "/opt/work/tool.py"))
            self.assertTrue(gp.matches(match, p))               # the offered rule matches its own process
        finally:
            gp.proc_cwd = saved

    def test_suggest(self):
        p = proc("python3", ["python3", "/opt/app/main.py"], "/usr/bin/python3", pid=11)
        self.assertEqual(gp.suggest(p), ("main.py", "/opt/app/main.py"))
        self.assertEqual(gp.suggest(proc("python3", ["python3"], "/usr/bin/python3")), ("", ""))
        self.assertEqual(gp.suggest(proc("w", ["wine64-preloader"], "/usr/bin/wine64-preloader")), ("", ""))
        self.assertEqual(gp.suggest(proc("w", ["C:\\Tools\\SimHub.exe"], "/usr/bin/wine64-preloader")),
                         ("SimHub.exe", "SimHub.exe"))
        self.assertEqual(gp.suggest(proc("obs", ["/usr/bin/obs"], "/usr/bin/obs")), ("obs", "/usr/bin/obs"))


class Config(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "sub", "c.json")

    def tearDown(self):
        self.dir.cleanup()

    def test_missing(self):
        self.assertEqual(gp.load(self.path), ([], "missing"))

    def test_roundtrip_creates_directory(self):
        comps = [{"name": "A", "match": "a", "enabled": False}, {"name": "B", "match": "/b", "enabled": True}]
        gp.save(comps, self.path)
        self.assertEqual(gp.load(self.path), (comps, "ok"))

    def test_defaults_and_blank_matches(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            json.dump({"companions": [{"match": " x "}, {"match": "  "}]}, f)
        self.assertEqual(gp.load(self.path), ([{"name": "x", "match": "x", "enabled": True}], "ok"))

    def test_corrupt_variants(self):
        os.makedirs(os.path.dirname(self.path))
        for body in ("{not json", "[]", '{"companions": 5}', '{"companions": [{"name": "n"}]}', ""):
            with open(self.path, "w") as f:
                f.write(body)
            self.assertEqual(gp.load(self.path), ([], "corrupt"), body)

    def test_save_keeps_corrupt_file_as_bad(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            f.write("{oops")
        gp.save([{"name": "a", "match": "a", "enabled": True}], self.path)
        with open(self.path + ".bad") as f:
            self.assertEqual(f.read(), "{oops")
        self.assertEqual(gp.load(self.path)[1], "ok")

    def test_env_override(self):
        os.environ["NORN_CONFIG"] = self.path
        try:
            self.assertEqual(gp.config_path(), self.path)
        finally:
            del os.environ["NORN_CONFIG"]


LIBS = '''"libraryfolders"
{
	"0"
	{
		"path"		"%s"
		"apps" { "10" "1" }
	}
	"1"
	{
		"path"		"%s"
	}
}
'''
MANIFEST = '"AppState"\n{\n\t"appid"\t"%s"\n\t"name"\t"%s"\n}\n'


class Vdf(unittest.TestCase):
    def test_parse_nested_and_escapes(self):
        d = gp.parse_vdf('"a" { "b" "c\\"d" "e" { "f" "1" } }')
        self.assertEqual(d, {"a": {"b": 'c"d', "e": {"f": "1"}}})

    def test_parse_garbage_does_not_raise(self):
        for t in ("", "{", '"a"', '"a" {', "}}}", '"unterminated'):
            self.assertIsInstance(gp.parse_vdf(t), dict)

    def test_libraries_and_names(self):
        with tempfile.TemporaryDirectory() as home:
            native = home + "/.local/share/Steam"
            extra = home + "/second"
            flat = home + "/.var/app/com.valvesoftware.Steam/.local/share/Steam"
            for d in (native, extra, flat):
                os.makedirs(d + "/steamapps")
            with open(native + "/steamapps/libraryfolders.vdf", "w") as f:
                f.write(LIBS % (native, extra))
            with open(extra + "/steamapps/appmanifest_20.acf", "w") as f:
                f.write(MANIFEST % (20, "Second Library Game"))
            with open(flat + "/steamapps/appmanifest_30.acf", "w") as f:
                f.write(MANIFEST % (30, "Flatpak Game"))
            os.makedirs(home + "/.steam")
            os.symlink(native, home + "/.steam/steam")        # same folder twice
            libs = gp.steam_libraries(home)
            self.assertEqual(sorted(libs), sorted([native, extra, flat]))
            names = gp.GameNames(home)
            self.assertEqual(names.name("20"), "Second Library Game")
            self.assertEqual(names.name("30"), "Flatpak Game")
            self.assertEqual(names.name("3000000000"), "Non-Steam game (AppId 3000000000)")
            self.assertEqual(names.name(str((3000000000 << 32) | 0x02000000)), "Non-Steam game (AppId %d)" % ((3000000000 << 32) | 0x02000000))
            self.assertEqual(names.name("999"), "Steam game (AppId 999)")

    def test_old_format_library_list(self):
        with tempfile.TemporaryDirectory() as home:
            native = home + "/.steam/steam"
            extra = home + "/old"
            os.makedirs(native + "/steamapps")
            os.makedirs(extra)
            with open(native + "/steamapps/libraryfolders.vdf", "w") as f:
                f.write('"LibraryFolders" { "TimeNextStatsReport" "1" "1" "%s" }' % extra)
            self.assertIn(extra, gp.steam_libraries(home))

    def test_no_steam_at_all(self):
        with tempfile.TemporaryDirectory() as home:
            self.assertEqual(gp.steam_libraries(home), [])


def procs_of(*ps):
    return {p.pid: p for p in ps}


class Similar(unittest.TestCase):
    def setUp(self):
        self.pw = proc("overlay-pw", exe="/opt/m/overlay-pw", pid=11)
        self.tray = proc("overlay-tray", exe="/opt/m/overlay-tray", pid=12)
        self.exact = proc("overlay", exe="/opt/m/overlay", pid=13)
        self.other = proc("voice", exe="/usr/bin/voice", pid=14)
        self.py = proc("python3", argv=["python3", "/opt/m/overlay-ui.py"], exe="/usr/bin/python3", pid=15)

    def test_contains_sorted_and_exact_first(self):
        r = gp.similar("Overlay", procs_of(self.tray, self.pw, self.exact, self.other))
        self.assertEqual([n for n, _m in r], ["overlay", "overlay-pw", "overlay-tray"])

    def test_dedup_script_interpreter_and_protected(self):
        dup = proc("overlay-pw", exe="/opt/m/overlay-pw", pid=16)
        r = gp.similar("overlay", procs_of(self.pw, dup, self.py))
        self.assertEqual(r, [("overlay-pw", "/opt/m/overlay-pw"), ("overlay-ui.py", "/opt/m/overlay-ui.py")])
        self.assertEqual(gp.similar("python", procs_of(self.py)), [])
        prot = proc("systemd", exe="/usr/lib/systemd/systemd", pid=17)
        self.assertEqual(gp.similar("systemd", procs_of(prot)), [])
        self.assertEqual(gp.similar("", procs_of(self.pw)), [])

    def test_collector_state_hint_limited_to_two(self):
        cfg = tempfile.TemporaryDirectory()
        os.environ["NORN_CONFIG"] = os.path.join(cfg.name, "c.json")
        try:
            gp.save([{"name": "Overlay", "match": "Overlay", "enabled": True},
                     {"name": "Voice", "match": "voice", "enabled": True}])
            more = proc("overlay-zz", exe="/opt/m/overlay-zz", pid=8)
            c = gp.Collector(gp.GameNames(cfg.name))
            c.scan = lambda: procs_of(self.pw, self.tray, more, self.other)
            c.cgroup_of = lambda pid: "/user.slice/other"
            c.service_active = lambda user, unit: True
            c.gamemode = lambda: (True, set(), 0)
            d = c.collect()
            self.assertEqual(d["running"], {"voice"})
            self.assertEqual(d["similar"], {"Overlay": ["overlay-pw", "overlay-tray"]})
        finally:
            del os.environ["NORN_CONFIG"]
            cfg.cleanup()


class CollectorGrouping(unittest.TestCase):
    def test_game_companion_and_steam_rows_without_real_system(self):
        cfg = tempfile.TemporaryDirectory()
        os.environ["NORN_CONFIG"] = os.path.join(cfg.name, "c.json")
        try:
            gp.save([{"name": "Tool", "match": "tool", "enabled": True}])
            reaper = proc("reaper", ["/x/reaper", "SteamLaunch", "AppId=3000000000"], "/x/reaper", 10, 1)
            child = proc("game.exe", ["game.exe"], "/x/wine", 11, 10)
            tool = proc("tool", ["tool"], "/usr/bin/tool", 20, 1)
            steam = proc("steam", ["steam"], "/usr/bin/steam", 30, 1)
            c = gp.Collector(gp.GameNames(cfg.name))
            c.scan = lambda: {p.pid: p for p in (reaper, child, tool, steam)}
            gs = "/user.slice/gaming.slice/app.scope"
            c.cgroup_of = lambda pid: gs if pid in (10, 11, 30) else "/user.slice/other"
            c.service_active = lambda user, unit: True
            c.gamemode = lambda: (True, {10}, 1)
            d = c.collect()
            rows = {r[1]: r for r in d["rows"]}
            self.assertEqual(rows[10][0], "Non-Steam game (AppId 3000000000)")
            self.assertEqual((rows[10][2], rows[10][3]), ("Game", "yes"))
            self.assertEqual(rows[20][2], "Companion")
            self.assertEqual(rows[30][2], "Steam")
            self.assertNotIn(11, rows)                 # child belongs to the game row
            self.assertEqual(d["running"], {"tool"})
        finally:
            del os.environ["NORN_CONFIG"]
            cfg.cleanup()


if __name__ == "__main__":
    unittest.main()
