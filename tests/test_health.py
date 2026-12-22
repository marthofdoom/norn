"""Health rows against a fake file tree and stubbed commands. Read-only; no host access."""
import json
import os
import shutil
import socket
import tempfile
import time
import unittest
from unittest import mock

import _path
import norn_common as gp
import norn_framelog as fl
import norn_health as nh

GIB = 1 << 30


def put(root, path, text):
    p = root + path
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)


class HealthBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name + "/root"
        os.environ["NORN_HEALTH"] = self.tmp.name + "/health.json"
        self.h = nh.Health(self.root, usercg=self.tmp.name + "/usercg")
        self.h.which = lambda n: "/usr/bin/" + n
        self.h.run = lambda cmd: None
        self.h.groups = lambda: {"users"}
        self.h.group_exists = lambda n: n == "gamemode"
        self.h.service_active = lambda user, unit: True
        self.h.signal = self.tmp.name + "/game-active"
        self.h.display = lambda: True
        self.h.gaming_mode = lambda: False
        self.h.conf_owner = os.getuid()
        put(self.tmp.name, "/usercg/memory.low", "12884901888\n")
        put(self.tmp.name, "/usercg/gaming.slice/memory.current", "1\n")

    def tearDown(self):
        del os.environ["NORN_HEALTH"]
        self.tmp.cleanup()

    def gpu(self, total, vis, resource="0x0000000800000000 0x00000008ffffffff 0x0\n", resize=True):
        d = "/sys/class/drm/card1/device"
        put(self.root, d + "/mem_info_vram_total", str(total))
        put(self.root, d + "/mem_info_vis_vram_total", str(vis))
        put(self.root, d + "/resource", resource)
        if resize:
            put(self.root, d + "/resource0_resize", "3f00\n")

    def row(self, rid):
        return next(r for r in self.h.collect() if r["id"] == rid)


class Rows(HealthBase):
    def test_rebar(self):
        self.assertEqual(self.row("rebar")["status"], nh.NA)                       # no amd gpu
        self.gpu(16 * GIB, 16 * GIB)
        self.assertEqual(self.row("rebar")["status"], nh.OK)
        self.gpu(16 * GIB, 256 << 20, resource="0x00000000d0000000 0x00000000dfffffff 0x0\n")
        r = self.row("rebar")
        self.assertEqual(r["status"], nh.ATTENTION)
        self.assertIn("Firmware", r["todo"])
        self.assertIn("below 4 GiB", r["found"])
        self.gpu(16 * GIB, 256 << 20)                                              # BAR above 4 GiB but small
        self.assertIn("can resize", self.row("rebar")["found"])
        os.unlink(self.root + "/sys/class/drm/card1/device/resource0_resize")
        self.assertIn("firmware is the likely blocker", self.row("rebar")["todo"].lower())

    def test_vrr(self):
        self.h.which = lambda n: None
        self.assertEqual(self.row("vrr")["status"], nh.NA)
        self.h.which = lambda n: "/x"
        for out, want in (("Output: 1 DP-1\n\x1b[1mVrr:\x1b[0m Automatic\n".replace("\x1b[1mVrr:\x1b[0m", "Vrr:"), nh.OK),
                          ("Vrr: Never\n", nh.ATTENTION), ("Vrr: incapable\n", nh.INFO), ("nothing\n", nh.NA)):
            self.h.run = lambda cmd, o=out: o
            self.assertEqual(self.row("vrr")["status"], want, out)

    def test_vrr_never_starts_kscreen_doctor_without_a_desktop(self):
        ran = []
        self.h.run = ran.append
        for gaming, display, word in ((True, True, "Gaming Mode"), (False, False, "no Wayland or X display")):
            self.h.gaming_mode, self.h.display = lambda g=gaming: g, lambda d=display: d
            r = self.row("vrr")
            self.assertEqual(r["status"], nh.NA)
            self.assertIn(word, r["found"])
        self.assertEqual(ran, [])

    def test_usable_display(self):
        self.assertFalse(nh.usable_display({}))
        self.assertFalse(nh.usable_display({"DISPLAY": "somewhere:10.0"}))
        self.assertFalse(nh.usable_display({"DISPLAY": ":987"}))
        self.assertFalse(nh.usable_display({"WAYLAND_DISPLAY": "wayland-0", "XDG_RUNTIME_DIR": self.tmp.name}))
        with socket.socket(socket.AF_UNIX) as s:
            s.bind(self.tmp.name + "/wayland-0")
            self.assertTrue(nh.usable_display({"WAYLAND_DISPLAY": "wayland-0", "XDG_RUNTIME_DIR": self.tmp.name}))
            self.assertTrue(nh.usable_display({"WAYLAND_DISPLAY": self.tmp.name + "/wayland-0"}))

    def scopes_game(self, started=None):
        """A Deck with one running game, in a scope of its own."""
        put(self.root, "/etc/norn.conf", "LAYOUT=scopes\n")
        os.chmod(self.root + "/etc/norn.conf", 0o644)
        ticks = 5 if started is None else int(started * os.sysconf("SC_CLK_TCK"))
        for pid, ppid, argv in ((100, 1, "/x/reaper\0SteamLaunch\0AppId=12345\0"), (101, 100, "game.exe\0")):
            put(self.root, "/proc/%d/stat" % pid, "%d (%s) S %d %s %d 0 0\n"
                % (pid, "reaper" if pid == 100 else "game.exe", ppid, " ".join("0" * 17), ticks))
            put(self.root, "/proc/%d/cmdline" % pid, argv)
        self.h.names.name = lambda app: "Example Game"
        self.h.scope_of = lambda pid: "/x/app.slice/app-steam-app12345-101.scope" if pid == 101 else None
        self.h.helper = lambda: None

    def low(self, value):
        put(self.root, gp.CG + "/x/app.slice/app-steam-app12345-101.scope/memory.low", value + "\n")

    def test_game_now_in_the_scopes_layout_is_what_is_in_force(self):
        self.scopes_game()
        for value in ("max", "4096"):                       # protected, whatever the signal says
            self.low(value)
            r = self.row("game")
            self.assertEqual((r["status"], r["found"]), (nh.INFO, "A game is active. Protected: Example Game."))
        self.low("0")
        with open(self.h.signal, "w"):                      # a fresh signal is not protection
            pass
        r = self.row("game")
        self.assertEqual((r["status"], r["found"]), (nh.ATTENTION, "Not protected: Example Game."))

    def test_game_now_takes_the_helpers_word_only_when_the_scope_cannot_be_read(self):
        self.scopes_game()
        self.assertEqual(self.row("game")["status"], nh.NA)
        self.h.helper = lambda: {"game_active": True, "scopes": {"games": 1}, "protect": {"on": True}}
        self.assertEqual(self.row("game")["found"], "A game is active. Protected: Example Game.")
        self.low("0")
        self.assertEqual(self.row("game")["status"], nh.ATTENTION)
        self.h.helper = lambda: {"game_active": False, "protect": {"on": False}}
        r = self.row("game")
        self.assertEqual(r["status"], nh.INFO)
        self.assertIn("Protection is off", r["found"])
        self.assertNotIn("Not protected", r["found"])

    def test_game_now_waits_for_a_game_that_just_started(self):
        self.scopes_game(started=time.clock_gettime(time.CLOCK_BOOTTIME) - 2)
        self.low("0")
        r = self.row("game")
        self.assertEqual((r["status"], r["found"]), (nh.INFO, "Just started, not protected yet: Example Game."))

    def test_the_runtime_directory_without_the_variable(self):
        with mock.patch.dict(os.environ):
            del os.environ["XDG_RUNTIME_DIR"]
            self.assertEqual(gp.signal_path(), "/run/user/%d/norn/game-active" % os.getuid())
            self.assertEqual(fl.live_path(), "/run/user/%d/norn/frames-now.json" % os.getuid())

    def test_services(self):
        self.assertEqual(self.row("services")["status"], nh.OK)
        put(self.tmp.name, "/usercg/memory.low", "0\n")                            # Steam running, nothing protected
        r = self.row("services")
        self.assertEqual(r["status"], nh.ATTENTION)
        shutil.rmtree(self.tmp.name + "/usercg/gaming.slice")                      # Steam not running: just Info
        r = self.row("services")
        self.assertEqual(r["status"], nh.INFO)
        self.assertIn("Steam is not running", r["found"])
        put(self.tmp.name, "/usercg/gaming.slice/memory.current", "1\n")
        put(self.tmp.name, "/usercg/memory.low", "5\n")
        self.h.service_active = lambda user, unit: user
        r = self.row("services")
        self.assertEqual(r["status"], nh.ATTENTION)
        self.assertIn("install.sh", r["todo"])
        was, nh.packaged = nh.packaged, lambda: True                                                  # from the .deb: norn-setup, never install.sh
        try:
            r = self.row("services")
            self.assertIn("norn-setup", r["todo"])
            self.assertNotIn("install.sh", r["todo"])
        finally:
            nh.packaged = was

    def test_gamemode(self):
        self.assertEqual(self.row("gamemode")["status"], nh.ATTENTION)               # not in the group
        self.h.groups = lambda: {"gamemode"}
        self.assertEqual(self.row("gamemode")["status"], nh.OK)
        self.h.which = lambda n: None
        self.assertEqual(self.row("gamemode")["status"], nh.ATTENTION)

    def test_ntsync_map_count_swap_l3(self):
        self.assertEqual(self.row("ntsync")["status"], nh.ATTENTION)
        put(self.root, "/dev/ntsync", "")
        self.assertEqual(self.row("ntsync")["status"], nh.OK)
        put(self.root, "/proc/sys/vm/max_map_count", "65530\n")
        self.assertEqual(self.row("map_count")["status"], nh.ATTENTION)
        put(self.root, "/proc/sys/vm/max_map_count", "1048576\n")
        self.assertEqual(self.row("map_count")["status"], nh.OK)
        put(self.root, "/proc/swaps", "Filename Type Size Used Priority\n")
        self.assertEqual(self.row("swap")["status"], nh.ATTENTION)
        put(self.root, "/proc/swaps", "Filename Type Size Used Priority\n/dev/zram0 partition 1 0 100\n")
        self.assertEqual(self.row("swap")["status"], nh.OK)
        put(self.root, "/proc/cpuinfo", "flags\t\t: fpu sse cat_l3 cdp_l3\n")
        self.assertEqual(self.row("l3")["status"], nh.OK)
        put(self.root, "/proc/cpuinfo", "flags\t\t: fpu sse\n")
        self.assertEqual(self.row("l3")["status"], nh.NA)

    def test_conf_and_game_now(self):
        self.assertIn("off", self.row("conf")["found"])
        self.assertEqual(self.row("conf")["status"], nh.INFO)
        put(self.root, "/etc/norn.conf", 'CORE_SPLIT=on\nCACHE_SPLIT=off\nPAUSE="system:a.service user:b.service"\n')
        os.chmod(self.root + "/etc/norn.conf", 0o644)
        self.assertEqual(self.row("conf")["found"], "Core split on, cache split off, 2 paused unit(s).")
        os.chmod(self.root + "/etc/norn.conf", 0o666)
        self.assertEqual(self.row("conf")["status"], nh.ATTENTION)
        os.chmod(self.root + "/etc/norn.conf", 0o644)
        self.assertEqual(self.row("conf")["status"], nh.INFO)
        self.h.conf_owner = os.getuid() + 1                                      # not owned by root: refused
        r = self.row("conf")
        self.assertEqual(r["status"], nh.ATTENTION)
        self.assertIn("would refuse", r["found"])
        self.h.conf_owner = os.getuid()
        self.assertIn("No game", self.row("game")["found"])
        open(self.h.signal, "w").close()
        self.assertIn("A game is active", self.row("game")["found"])
        old = time.time() - 60
        os.utime(self.h.signal, (old, old))
        self.assertIn("No game", self.row("game")["found"])

    def test_cpu_items_are_info_only(self):
        put(self.root, "/sys/devices/system/cpu/cpufreq/boost", "0\n")
        put(self.root, "/sys/devices/system/cpu/cpu0/cpuidle/state0/name", "POLL\n")
        put(self.root, "/sys/devices/system/cpu/cpu0/cpuidle/state0/disable", "0\n")
        put(self.root, "/sys/devices/system/cpu/cpu0/cpuidle/state1/name", "C6\n")
        put(self.root, "/sys/devices/system/cpu/cpu0/cpuidle/state1/disable", "1\n")
        put(self.root, "/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor", "performance\n")
        put(self.root, "/sys/block/nvme0n1/queue/scheduler", "[none] mq-deadline\n")
        put(self.root, "/sys/block/loop0/queue/scheduler", "[none]\n")
        rows = {r["id"]: r for r in self.h.collect()}
        for rid in ("boost", "idle", "governor", "sched"):
            self.assertEqual(rows[rid]["status"], nh.INFO, rid)
        self.assertIn("off", rows["boost"]["found"])
        self.assertIn("1 of 2 enabled", rows["idle"]["found"])
        self.assertEqual(rows["governor"]["found"], "performance")
        self.assertEqual(rows["sched"]["found"], "nvme0n1: none")
        self.assertFalse([r for r in rows.values() if r["id"] in ("boost", "idle", "governor", "sched")
                          and r["status"] == nh.ATTENTION])

    def test_a_failing_check_does_not_hide_the_others(self):
        self.h.rebar = lambda: 1 / 0
        rows = self.h.collect()
        self.assertEqual(len(rows), 16)
        self.assertEqual(rows[0]["status"], nh.NA)

    def test_rows_are_plain_json(self):
        rows = self.h.collect()
        self.assertEqual(json.loads(json.dumps(rows)), rows)
        for r in rows:
            self.assertIn(r["status"], (nh.OK, nh.ATTENTION, nh.INFO, nh.NA, nh.INTENTIONAL))
            self.assertEqual(set(r), {"id", "item", "status", "found", "todo", "marked"})

    def test_nothing_is_written_under_the_root(self):
        self.gpu(16 * GIB, 1 << 28)
        before = sorted(os.walk(self.root))
        self.h.collect()
        self.assertEqual(sorted(os.walk(self.root)), before)


class Intentional(HealthBase):
    def test_marked_attention_row_becomes_ok_intentional(self):
        self.assertEqual(self.row("ntsync")["status"], nh.ATTENTION)
        nh.save_intentional({"ntsync"})
        r = self.row("ntsync")
        self.assertEqual(r["status"], "OK (intentional)")
        self.assertTrue(r["marked"])
        put(self.root, "/dev/ntsync", "")                                          # fixed: plain OK again
        self.assertEqual(self.row("ntsync")["status"], nh.OK)
        nh.save_intentional(set())
        self.assertEqual(self.row("map_count")["status"], nh.NA)                   # file missing

    def test_corrupt_file_means_none(self):
        with open(os.environ["NORN_HEALTH"], "w") as f:
            f.write("{oops")
        self.assertEqual(nh.load_intentional(), set())
        self.assertEqual(self.row("ntsync")["status"], nh.ATTENTION)


if __name__ == "__main__":
    unittest.main()
