"""src/norn_cli.py as a program, on a temporary home, a private bus with the real norn-control, and stand-ins for
systemctl, journalctl, pkttyagent and the installer. Never touches the real system."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest

import _path
import test_control
import test_steamopts
from norn_version import VERSION

CLI = os.path.join(_path.ROOT, "src", "norn_cli.py")
MODULES = sorted(f[:-3] for f in os.listdir(os.path.join(_path.ROOT, "src")) if f.startswith("norn_cli"))


def put(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)


class Imports(unittest.TestCase):
    def test_the_cli_and_everything_it_imports_work_without_qt(self):
        code = ("import sys\nsys.modules['PyQt6'] = None\nsys.path.insert(0, %r)\nimport norn_cli\n"
                "bad = [m for m in sys.modules if m.startswith(('PyQt', 'norn_ui', 'norn_launch_page', 'norn_portal'))"
                " and sys.modules[m] is not None]\nassert not bad, bad\n" % os.path.join(_path.ROOT, "src"))
        r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


class CliBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.t = self.tmp.name
        self.home = t + "/home"
        os.makedirs(self.home)
        self.conf = t + "/norn.conf"
        put(self.conf, "LAYOUT=scopes\n")
        os.mkdir(t + "/proc")                   # no Steam running, whatever this machine runs
        put(t + "/bin/systemctl", "#!/bin/sh\necho active\n", 0o755)
        self.env = dict(os.environ, HOME=self.home, XDG_CONFIG_HOME=self.home + "/.config",
                        XDG_DATA_HOME=self.home + "/.local/share", XDG_CACHE_HOME=self.home + "/.cache",
                        PATH=t + "/bin:" + os.environ["PATH"], NORN_CONF=self.conf, NORN_CONF_OWNER=str(os.getuid()),
                        NORN_APP_DIR=t + "/app", NORN_PROC=t + "/proc", NORN_CONFIG=t + "/companions.json", NORN_LAUNCH_CONFIG=t + "/launch.json",
                        DBUS_SYSTEM_BUS_ADDRESS="unix:path=" + t + "/nobus")

    def tearDown(self):
        self.tmp.cleanup()

    def norn(self, *args, **env):
        return subprocess.run([sys.executable, "-I", CLI] + list(args), env=dict(self.env, **env), capture_output=True,
                              text=True, timeout=30, stdin=subprocess.DEVNULL)

    def ok(self, *args):
        r = self.norn(*args)
        self.assertEqual(r.returncode, 0, "%s: %s%s" % (args, r.stdout, r.stderr))
        return r.stdout

    def js(self, *args, code=0):
        r = self.norn(*args)
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        return json.loads(r.stdout)

    def steam(self):
        root = self.home + "/.local/share/Steam"
        put(root + "/steamapps/appmanifest_10.acf", '"AppState"\n{\n "appid" "10"\n "name" "Ten"\n}\n')
        put(root + "/steamapps/appmanifest_99.acf", '"AppState"\n{\n "appid" "99"\n "name" "Proton 9.0"\n}\n')
        self.local = root + "/userdata/5/config/localconfig.vdf"
        os.makedirs(os.path.dirname(self.local))
        with open(self.local, "wb") as f:
            f.write(test_steamopts.vdf({"10": ['"LaunchOptions"\t\t"-novid"']}))
        put(self.home + "/.local/bin/norn-run", "#!/bin/sh\n", 0o755)


class Basics(CliBase):
    def test_version_help_and_usage(self):
        self.assertEqual(self.ok("--version").strip(), "norn " + VERSION)
        self.assertIn("proton", self.ok("--help"))
        for bad in ((), ("nonsense",), ("set", "pause"), ("set", "pause", "maybe"), ("set", "nope", "on"),
                    ("game", "x"), ("game", "10", "--cores", "0"), ("options", "10", "--apply", "--undo"),
                    ("companion",), ("proton", "install", "--json")):
            r = self.norn(*bad)
            self.assertEqual(r.returncode, 2, "%s %s" % (bad, r.stderr))

    def test_no_colour_codes(self):
        self.assertNotIn("\033", self.norn("status").stdout)

    def test_without_the_root_service(self):
        d = self.js("status", "--json", code=3)
        self.assertEqual((d["helper"], d["protection"], d["layout"]), ("not installed", "unknown", "scopes"))
        self.assertEqual(self.norn("off").returncode, 3)

    def test_installer_commands(self):
        for args in (("proton", "status"), ("update",), ("uninstall",)):
            r = self.norn(*args)
            self.assertEqual(r.returncode, 3, args)
            self.assertIn("deck-install.sh", r.stderr)
        put(self.t + "/app/deck-install.sh", 'echo "$@"\nexit 7\n', 0o755)
        for args, want in ((("proton", "status"), "proton status"), (("proton", "status", "--json"), "proton status --json"),
                           (("proton", "install"), "proton install"), (("proton", "default"), "proton default"),
                           (("proton", "undo"), "proton undo"), (("update",), "update"), (("uninstall",), "--uninstall"),
                           (("proton", "default", "--yes"), "proton default --yes"), (("update", "--yes"), "update --yes"),
                           (("uninstall", "--yes"), "--uninstall --yes")):
            r = self.norn(*args)
            self.assertEqual((r.returncode, r.stdout.strip()), (7, want), args)

    def test_user_features(self):
        self.ok("set", "frame-times", "on")
        with open(self.t + "/launch.json") as f:
            self.assertTrue(json.load(f)["measure_frames"])
        self.ok("set", "frame_times", "off")
        r = self.norn("set", "ram_cache", "on")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not available on the Steam Deck yet", r.stderr)
        for name in ("core_split", "cache_split", "pause"):
            self.assertEqual(self.norn("set", name, "on").returncode, 1, name)

    def test_companions(self):
        self.assertEqual(self.js("companion", "list", "--json"), {"companions": [], "file": "missing"})
        self.ok("companion", "add", "discord", "--name", "Chat")
        self.assertEqual(self.js("companion", "list", "--json")["companions"],
                         [{"name": "Chat", "match": "discord", "enabled": True}])
        self.assertIn("Chat", self.ok("companion", "list"))
        self.assertEqual(self.norn("companion", "add", "discord").returncode, 1)
        self.assertEqual(self.norn("companion", "add", "python3").returncode, 1)
        self.assertEqual(self.norn("companion", "remove", "nothing").returncode, 1)
        self.ok("companion", "remove", "Chat")
        self.assertEqual(self.js("companion", "list", "--json")["companions"], [])


class Games(CliBase):
    def test_without_steam(self):
        self.assertEqual(self.norn("games").returncode, 3)

    def test_games_and_cores(self):
        self.steam()
        d = self.js("games", "--json")
        self.assertEqual(d, {"default_cores": "all", "games": [
            {"appid": "10", "name": "Ten", "shortcut": False, "cores": "default", "running": False}]})
        self.ok("game", "10", "--cores", "3")
        d = self.js("game", "10", "--json")
        self.assertEqual(d, {"appid": "10", "name": "Ten", "cores": 3, "default_cores": "all", "norn_run": False})
        self.ok("game", "10", "--cores", "physical")
        self.assertIn("physical", self.ok("games"))
        self.assertEqual(self.norn("game", "11").returncode, 1)
        put(self.t + "/launch.json", "{broken")
        self.assertEqual(self.norn("game", "10", "--cores", "all").returncode, 1)
        with open(self.t + "/launch.json") as f:
            self.assertEqual(f.read(), "{broken")

    def test_launch_options_apply_and_undo(self):
        self.steam()
        with open(self.local, "rb") as f:
            before = f.read()
        d = self.js("options", "10", "--json")
        self.assertEqual(d["entries"][0]["current"], "-novid")
        self.assertIn("norn-run %command% -novid", d["entries"][0]["proposed"])
        self.assertNotIn("userdata", json.dumps(d))
        self.assertEqual(self.norn("options", "10", "--undo").returncode, 1)
        out = self.ok("options", "10", "--apply")
        self.assertIn("Backup: ~/", out)
        self.assertTrue(self.js("game", "10", "--json")["norn_run"])
        self.ok("options", "10", "--undo")
        with open(self.local, "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(self.norn("options", "11").returncode, 1)

    def test_apply_is_refused_while_steam_runs(self):
        self.steam()
        put(self.t + "/proc/1234/comm", "steam\n")
        r = self.norn("options", "10", "--apply")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Steam is running", r.stderr)


class Plain(unittest.TestCase):
    def test_no_parser_colours_its_output(self):
        import argparse
        sys.path.insert(0, os.path.join(_path.ROOT, "src"))
        import norn_cli
        todo, seen = [norn_cli.parser()], 0
        while todo:
            p = todo.pop()
            seen += 1
            self.assertIs(getattr(p, "color", None), False, p.prog)
            for a in p._actions:
                if isinstance(a, argparse._SubParsersAction):
                    todo.extend(a.choices.values())
        self.assertGreater(seen, 15)


class Doctor(CliBase):
    def test_doctor_does_not_advise_switching_on_when_the_state_is_unknown(self):
        row = {r["id"]: r for r in self.js("doctor", "--json")["rows"]}["protection"]
        self.assertEqual((row["todo"], row["status"]), ("", "Info"))

    def test_doctor_names_no_user_host_or_home(self):
        import pwd
        d = self.js("doctor", "--json")
        rows = {r["id"]: r for r in d["rows"]}
        self.assertEqual(rows["layout"]["found"], "scopes")
        self.assertIn("applies while a game runs", rows["services"]["found"])
        text = json.dumps(d) + self.ok("doctor")
        self.assertNotIn(self.home, text)
        for word in (pwd.getpwuid(os.getuid()).pw_name, socket.gethostname()):
            self.assertNotRegex(text, r"(?i)(?<![\w-])%s(?![\w-])" % word)

    def test_logs_are_scrubbed(self):
        put(self.t + "/bin/journalctl", '#!/bin/sh\necho "line $HOME/x /home/someone/y on %s"\n' % socket.gethostname(), 0o755)
        d = self.js("logs", "--json")
        self.assertEqual(d["helper"], ["line ~/x ~/y on <host>"])
        self.assertEqual(sorted(d), ["helper", "watcher"])
        self.assertIn("== watcher", self.ok("logs", "-n", "5"))
        put(self.t + "/bin/journalctl", "#!/bin/sh\nexit 1\n", 0o755)
        self.assertEqual(self.norn("logs").returncode, 3)


@unittest.skipUnless(test_control.HAVE, "python3-dbus, python3-gi or dbus-daemon missing")
class OnBus(CliBase):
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
        self.env.update(DBUS_SYSTEM_BUS_ADDRESS=self.bus.address, NORN_SETTLE="0.3")

    def helper_status(self, **extra):
        f = {"configured": False, "supported": False, "applied": False, "reason": "not available on the Steam Deck yet",
             "switch": None}
        data = {"version": 1, "conf": "ok", "game_active": True, "layout": "scopes", "protect": {"on": True, "switch": None},
                "features": {k: f for k in ("core_split", "cache_split", "pause")},
                "scopes": {"games": 1, "companions": 0, "protected_mib": 512}}
        self.bus.status_file(text=json.dumps(dict(data, **extra)))

    def test_status(self):
        self.helper_status()
        d = self.js("status", "--json")
        self.assertEqual(sorted(d), sorted(
            ["version", "layout", "helper", "error", "watcher", "protection", "game_active", "games", "features",
             "protected_mib", "game_scopes", "companion_scopes"]))
        self.assertEqual((d["helper"], d["watcher"], d["protection"], d["game_active"], d["protected_mib"]),
                         ("ok", "running", "on", True, 512))
        self.assertEqual(sorted(d["features"]), ["cache_split", "core_split", "frame_times", "pause", "ram_cache",
                                                 "sd_preload", "sd_readahead", "sd_write_limit"])
        for f in d["features"].values():
            self.assertEqual(sorted(f), ["applied", "on", "reason", "supported"])
        text = self.ok("status")
        self.assertIn("not available on the Steam Deck yet", text)
        self.assertIn("512 MiB", text)

    def test_status_and_games_show_frame_times_of_a_running_game(self):
        self.helper_status()
        self.steam()
        # the CLI scans the real /proc for running games, so this one is stated to it
        code = ("import sys\nsys.path.insert(0, %r)\nimport norn_cli\nnorn_cli.running_games = lambda: {'10': 'Ten'}\n"
                "sys.exit(norn_cli.main(sys.argv[1:]))\n" % os.path.join(_path.ROOT, "src"))

        def run(*args):
            r = subprocess.run([sys.executable, "-I", "-c", code] + list(args), env=dict(self.env, XDG_RUNTIME_DIR=run_dir),
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout

        run_dir = self.t + "/run"
        self.assertIn("Ten: frame times: off", run("status"))
        put(self.t + "/launch.json", '{"measure_frames": true}')
        put(run_dir + "/norn/frames-now.json", json.dumps(
            {"at": time.monotonic(), "games": {"10": {"state": "measured", "avg_fps": 60.0, "low1_fps": 48.0}}}))
        self.assertIn("Ten: 60.0 fps average, 1% low 48.0", run("status"))
        self.assertEqual(json.loads(run("status", "--json"))["games"][0]["frames"]["avg_fps"], 60.0)
        self.assertIn("(running)\n                      60.0 fps average", run("games"))
        self.assertEqual(json.loads(run("games", "--json"))["games"][0]["frames"]["state"], "measured")

    def test_status_with_the_helper_not_running(self):
        d = self.js("status", "--json", code=3)
        self.assertEqual((d["helper"], d["layout"]), ("not running", "scopes"))

    def test_status_watch_repeats_until_interrupted(self):
        self.helper_status()
        p = subprocess.Popen([sys.executable, "-I", CLI, "status", "--watch", "--json"], env=self.env,
                             stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(json.loads(p.stdout.readline())["helper"], "ok")
            self.assertEqual(json.loads(p.stdout.readline())["helper"], "ok")
        finally:
            p.kill()
            p.wait()
            p.stdout.close()

    def test_on_off_and_set_go_through_the_service(self):
        self.ok("off")
        self.assertEqual(self.bus.switches_text(), "PROTECT=off\n")
        self.helper_status()
        self.assertEqual(self.js("status", "--json")["protection"], "off")
        self.ok("on")
        self.assertEqual(self.bus.switches_text(), "PROTECT=on\n")
        self.ok("set", "pause", "off")
        self.assertEqual(self.bus.switches_text(), "PAUSE=off\nPROTECT=on\n")

    def test_on_and_set_say_what_is_really_in_force(self):
        out = self.ok("on")
        self.assertIn("Stored: protection is on.", out)
        self.assertIn("Not in force: the root helper is not running.", out)
        row = {"configured": True, "supported": False, "applied": False, "reason": "no SD card", "switch": "on"}
        rows = {"core_split": row, "cache_split": row, "pause": row, "sd_readahead": row}
        self.helper_status(protect={"on": True, "switch": "on"}, features=rows)
        self.assertIn("In force: protection is on.", self.ok("on"))
        out = self.ok("set", "sd_readahead", "on")
        self.assertIn("Stored: sd_readahead is on.", out)
        self.assertIn("Not in force now: no SD card.", out)
        self.helper_status(protect={"on": True, "switch": "on"}, features=rows, layout="",
                           conf="/etc/norn.conf does not exist")
        self.assertIn("Not in force: /etc/norn.conf does not exist", self.ok("on"))
        self.helper_status(protect={"on": False, "switch": "off"}, features=rows)
        self.assertIn("has not picked it up yet", self.ok("on"))

    def test_denied_without_a_terminal_says_what_to_do(self):
        self.bus.write("polkit", "no")
        put(self.t + "/bin/pkttyagent", "#!/bin/sh\ntouch %s/agent\n" % self.t, 0o755)
        r = self.norn("off")
        self.assertEqual(r.returncode, 1)
        self.assertIn("administrator password", r.stderr)
        self.assertFalse(os.path.exists(self.t + "/agent"))          # no terminal: no agent
        self.assertIsNone(self.bus.switches_text())

    def test_with_a_terminal_an_agent_runs_for_the_call(self):
        put(self.t + "/bin/pkttyagent", '#!/bin/sh\necho "$@" > %s/agent\nsleep 20\n' % self.t, 0o755)
        master, slave = os.openpty()
        try:
            r = subprocess.run([sys.executable, "-I", CLI, "off"], env=self.env, stdin=slave, capture_output=True,
                               text=True, timeout=30)
        finally:
            os.close(master)
            os.close(slave)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.t + "/agent") as f:
            self.assertRegex(f.read(), r"^--process [0-9]+ --fallback --notify-fd [0-9]+")

    def test_a_user_without_the_unit_gets_exit_3(self):
        self.bus.write("enabled", "")
        self.assertEqual(self.norn("off").returncode, 3)
        self.assertEqual(self.js("status", "--json", code=3)["helper"], "not set up")


if __name__ == "__main__":
    unittest.main()
