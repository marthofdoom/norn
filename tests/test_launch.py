"""norn-run and the core layout: fake sysfs, fake Proton folders, real exec of a small printing command."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

import _path
import norn_launch as nlr
import norn_layout as nl

SRC = os.path.join(_path.ROOT, "src")


def put(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def sysfs(root, cores, smt=True, ccds=1, pcores=None, l3=None):
    """A fake /sys: cores physical cores; with SMT, thread n+cores is the sibling of n (AMD numbering), or on a
    hybrid (pcores given) pairs 2n,2n+1 for the first pcores and single E cores after them. l3: size per die."""
    if pcores is None:
        sibs = [[c, c + cores] if smt else [c] for c in range(cores)]
    else:
        sibs = [[2 * c, 2 * c + 1] for c in range(pcores)] + [[2 * pcores + c] for c in range(cores - pcores)]
    n = sum(len(s) for s in sibs)
    base = root + "/devices/system/cpu"
    put(base + "/online", "0-%d\n" % (n - 1))
    per = cores // ccds
    for i, s in enumerate(sibs):
        die = i // per
        members = sorted(x for j, t in enumerate(sibs) if j // per == die for x in t)
        for c in s:
            d = "%s/cpu%d" % (base, c)
            put(d + "/topology/thread_siblings_list", ",".join(map(str, s)) + "\n")
            put(d + "/cache/index3/level", "3\n")
            put(d + "/cache/index3/shared_cpu_list", ",".join(map(str, members)) + "\n")
            put(d + "/cache/index3/size", "%dK\n" % (l3[die] if l3 else 32768))
    if pcores is not None:
        put(root + "/devices/cpu_core/cpus", "0-%d\n" % (2 * pcores - 1))
    return root


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="norn-launch-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def plan(self, layout, **kw):
        online, cores = nl.topology(sysfs(self.tmp + "/sys%d" % len(os.listdir(self.tmp)), **kw))
        return nl.plan(layout, online, cores, online)


class Layout(Base):
    def test_8c16t(self):
        self.assertIsNone(self.plan("all", cores=8))
        self.assertEqual(self.plan("physical", cores=8), (set(range(8)), "8:0,1,2,3,4,5,6,7"))
        cpus, topo = self.plan(6, cores=8)
        self.assertEqual(cpus, set(range(2, 8)) | set(range(10, 16)))          # the split's two cores are left out
        self.assertEqual(topo, "6s:2,10,3,11,4,12,5,13,6,14,7,15")
        self.assertIsNone(self.plan(8, cores=8))

    def test_no_smt(self):
        self.assertIsNone(self.plan("physical", cores=8, smt=False))
        self.assertEqual(self.plan(4, cores=8, smt=False)[1], "4:2,3,4,5")

    def test_two_ccds_takes_the_larger_cache_first(self):
        kw = {"cores": 16, "ccds": 2, "l3": [32768, 98304]}
        cpus = self.plan(6, **kw)[0]
        self.assertEqual({c for c in cpus if c < 16}, set(range(8, 14)))
        cpus = self.plan(6, cores=16, ccds=2)[0]                                # equal caches: inside one die
        self.assertEqual({c for c in cpus if c < 16}, set(range(2, 8)))

    def test_hybrid(self):
        kw = {"cores": 12, "pcores": 4}
        self.assertEqual(self.plan("physical", **kw)[1], "12:0,2,4,6,8,9,10,11,12,13,14,15")
        self.assertEqual(self.plan(4, **kw), (set(range(8)), "4s:0,1,2,3,4,5,6,7"))
        self.assertEqual(self.plan(5, **kw)[1].split(":")[0], "9")              # mixed: no "s"

    def test_restricted_or_unknown_changes_nothing(self):
        online, cores = nl.topology(sysfs(self.tmp + "/s", cores=8))
        self.assertIsNone(nl.plan("physical", online, cores, {0, 1}))
        self.assertEqual(nl.topology(self.tmp + "/none"), (set(), []))
        self.assertIsNone(nl.plan("physical", set(), [], None))
        self.assertEqual(nl.choose_layout("1", online, cores), "all")


class Plan(Base):
    def setUp(self):
        super().setUp()
        self.sys = sysfs(self.tmp + "/sys", cores=max(2, (os.cpu_count() or 4) // 2))
        self.cfg = self.tmp + "/launch.json"
        self.set_config(layout="physical", measure_frames=True)
        online = nl.topology(self.sys)[0]
        self.real = os.sched_getaffinity
        os.sched_getaffinity = lambda pid: online
        self.addCleanup(setattr, os, "sched_getaffinity", self.real)
        self.env = {b"SteamAppId": b"42", b"XDG_RUNTIME_DIR": os.fsencode(self.tmp + "/run")}

    def set_config(self, **kw):
        put(self.cfg, json.dumps(kw))

    def proton(self, version, script="", name="p"):
        d = "%s/%s %s" % (self.tmp, name, version)                              # a space in the path
        put(d + "/proton", script)
        put(d + "/version", "123 %s\n" % version)
        return ["/x/reaper", "SteamLaunch", "AppId=42", "--", d + "/proton", "waitforexitandrun", "a game.exe"]

    def make(self, argv, **env):
        e = dict(self.env)
        e.update({k.encode(): v.encode() for k, v in env.items()})
        return nlr.make_plan(argv, e, self.sys, self.cfg)

    def test_families(self):
        for v, fam in (("GE-Proton10-34", "ge"), ("cachyos-11.0-20260602-slr", "cachyos"), ("UMU-Proton-9.0-4e", "umu"),
                       ("proton-11.0-3-x86_64", "valve"), ("experimental-11.0-20261209-x86_64", "valve"),
                       ("GE-Proton99-1", "unknown"), ("my-build-3", "unknown"), ("GE-Proton10-34-custom", "unknown")):
            self.assertEqual(nlr.proton_info(os.path.dirname(self.proton(v)[4]))["family"], fam, v)

    def test_known_build_gets_topology_and_fps(self):
        p = self.make(self.proton("GE-Proton10-34"))
        self.assertIn(b"WINE_CPU_TOPOLOGY", p["env"])
        self.assertEqual(p["env"][b"WINEDEBUG"], b"-all,+fps")
        self.assertEqual(p["frames"], (self.tmp + "/run/norn/frames/42.log", False))

    def test_unknown_build_and_native_game_get_affinity_only(self):
        for argv in (self.proton("my-build-3"), ["/games/native game", "--x"]):
            p = self.make(argv)
            self.assertEqual(p["env"], {}, argv)
            self.assertIsNone(p["frames"])
            self.assertTrue(p["cpus"])

    def test_user_variables_win(self):
        argv = self.proton("GE-Proton10-34")
        for var in ("WINE_CPU_TOPOLOGY", "PROTON_CPU_TOPOLOGY"):
            p = self.make(argv, **{var: "2:0,1"})
            self.assertIsNone(p["cpus"])
            self.assertNotIn(b"WINE_CPU_TOPOLOGY", p["env"])
        self.assertEqual(self.make(argv, WINEDEBUG="+loaddll")["env"][b"WINEDEBUG"], b"+loaddll,+fps")
        p = self.make(argv, WINEDEBUG="-all,+fps")
        self.assertEqual((p["env"][b"WINEDEBUG"], p["frames"][1]), (b"-all,+fps", True))
        for var, val in (("WINEDEBUG", "-fps"), ("PROTON_LOG", "1")):
            self.assertIsNone(self.make(argv, **{var: val})["frames"], var)
        self.assertEqual(self.make(argv, NORN_DISABLE="1")["cpus"], None)
        os.sched_getaffinity = lambda pid: {0}                                  # taskset before norn-run
        self.assertIsNone(self.make(argv)["cpus"])

    def test_user_settings_file_and_proton_cpu_limit(self):
        argv = self.proton("GE-Proton10-34", 'default_cpu_limit = {\n    "42"  :  16,  # x\n}\n')
        self.assertIsNone(self.make(argv)["cpus"])
        argv = self.proton("GE-Proton10-33")
        put(os.path.dirname(argv[4]) + "/user_settings.py", 'user_settings = {"WINEDEBUG": "+seh"}\n')
        self.assertIsNone(self.make(argv)["frames"])

    def test_protonfixes_cpu_fix_is_left_in_charge(self):
        argv = self.proton("GE-Proton11-1")
        fix = os.path.dirname(argv[4]) + "/protonfixes/gamefixes-steam/42.py"
        put(fix, "def main():\n    util.set_cpu_topology_limit(8)\n")
        self.assertIsNone(self.make(argv)["cpus"])
        put(fix, "def main():\n    util.protontricks('x')\n")
        self.assertTrue(self.make(argv)["cpus"])

    def test_per_game_layout_and_defaults(self):
        self.set_config(games={"42": {"layout": "physical"}})
        self.assertTrue(self.make(self.proton("GE-Proton10-34"))["cpus"])
        self.set_config()
        p = self.make(self.proton("GE-Proton10-34"))
        self.assertEqual((p["env"], p["cpus"], p["frames"]), ({}, None, None))
        os.unlink(self.cfg)
        self.assertEqual(self.make(self.proton("GE-Proton10-34"))["env"], {})

    def test_bad_config_raises(self):
        for text in ("{oops", "[]", '{"layout": "half"}', '{"measure_frames": 1}', '{"games": []}',
                     '{"games": {"1": {"layout": -2}}}'):
            put(self.cfg, text)
            with self.assertRaises(ValueError, msg=text):
                self.make(["x"])

    def test_filter_passes_everything_else_through(self):
        r, w = os.pipe()
        r2, w2 = os.pipe()
        fps = b"0024:trace:fps:win32u_vkQueuePresentKHR 0x1 @ approx 59.94fps, total 60.01fps\n"
        os.write(w, b"hello\n" + fps + b"bye no newline")
        os.close(w)
        path = self.tmp + "/frames.log"
        nlr.pump(r, w2, path, False)
        self.assertEqual(os.read(r2, 1000), b"hello\nbye no newline")
        with open(path, "rb") as f:
            self.assertEqual(f.read().split()[1:], [b"59.94", b"60.01"])
        for _ in range(3000):
            nlr.write_frame(path, fps)
        self.assertLess(os.path.getsize(path), nlr.FRAMES_MAX + 100)
        for fd in (r, r2, w2):
            os.close(fd)


SHOW = [sys.executable, "-c", "import os,sys,json;print(json.dumps([sys.argv[1:], os.environ.get('WINEDEBUG'),"
        "os.environ.get('MY'), os.environ.get('NORN_RUN_ACTIVE')]))"]


class Exec(Base):
    """The real program: whatever happens, the command runs with its arguments as they were."""
    ARGS = ["a b", "$HOME", "`x`", ";", "", "--", "%command%", "ü\"'"]

    def run_it(self, cmd, **env):
        e = dict(os.environ, NORN_LAUNCH_CONFIG=self.tmp + "/launch.json", XDG_RUNTIME_DIR=self.tmp + "/run", MY="kept")
        e.pop("WINEDEBUG", None)
        e.update(env)
        return subprocess.run(cmd, capture_output=True, text=True, env=e, timeout=20)

    def launcher(self, *args):
        return [sys.executable, "-I", "-B", SRC + "/norn_launch.py"] + list(args)

    def test_passthrough_and_bad_config(self):
        for text in (None, "{broken"):
            if text:
                put(self.tmp + "/launch.json", text)
            r = self.run_it(self.launcher(*SHOW, *self.ARGS))
            args, debug, my, mark = json.loads(r.stdout)
            self.assertEqual((args, debug, my), (self.ARGS, None, "kept"))
            self.assertEqual("unchanged" in r.stderr, bool(text))
            self.assertEqual(mark, None if text else "1")

    def test_wrapper_chain_and_double_wrap(self):
        r = self.run_it(["env", "MY=wrapped"] + self.launcher("env", "A=1", *self.launcher(*SHOW, "x y")))
        self.assertEqual(json.loads(r.stdout)[:3], [["x y"], None, "wrapped"])
        self.assertEqual(self.run_it(self.launcher("/no/such/game")).returncode, 127)

    def test_time_limit(self):
        os.mkfifo(self.tmp + "/launch.json")                                    # opening it blocks for ever
        t = time.monotonic()
        r = self.run_it(self.launcher(*SHOW, "late"))
        self.assertEqual(json.loads(r.stdout)[0], ["late"])
        self.assertLess(time.monotonic() - t, 5)

    def test_frames_end_to_end(self):
        put(self.tmp + "/launch.json", '{"measure_frames": true}')
        put(self.tmp + "/GE/version", "1 GE-Proton10-34\n")
        put(self.tmp + "/GE/proton", "import os,sys\nsys.stderr.write('err line\\n')\n"
            "sys.stderr.write('1:trace:fps:x 0x1 @ approx 30.00fps, total 31.00fps\\n')\nprint(os.environ['WINEDEBUG'])\n")
        r = self.run_it(self.launcher(sys.executable, self.tmp + "/GE/proton", "run"), SteamAppId="7")
        self.assertEqual((r.stdout, r.stderr), ("-all,+fps\n", "err line\n"))
        with open(self.tmp + "/run/norn/frames/7.log") as f:
            self.assertEqual(f.read().split()[1:], ["30.00", "31.00"])

    def test_installed_stub_survives_missing_files(self):
        """The shell stub as install.sh writes it, with and without the program behind it."""
        with open(os.path.join(_path.ROOT, "install.sh")) as f:
            script = f.read()
        block = script[script.index("        { printf '#!/bin/sh"):]
        block = block[:block.index('> "$tmp"')]
        for lib in (SRC, self.tmp + "/gone", self.tmp + "/broken"):
            put(self.tmp + "/broken/norn_launch.py", "def (\n")
            stub = self.tmp + "/norn-run"
            subprocess.run(["bash", "-c", 'MARK=m lib="$1"\n%s > "$2"' % block, "x", lib, stub], check=True)
            r = self.run_it(["sh", stub] + SHOW + self.ARGS)
            self.assertEqual(json.loads(r.stdout)[0], self.ARGS, lib)


if __name__ == "__main__":
    unittest.main()
