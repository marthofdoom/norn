"""norn-run and the core layout: fake sysfs, fake Proton folders, real exec of a small printing command."""
import json
import os
import shutil
import signal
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
        cpus = self.plan(6, cores=16, ccds=2)[0]            # equal caches: the die without the background cores
        self.assertEqual({c for c in cpus if c < 16}, set(range(8, 14)))
        cpus = self.plan(10, cores=16, ccds=2)[0]           # does not fit in one die: order as before
        self.assertEqual({c for c in cpus if c < 16}, set(range(2, 8)) | {0, 1, 8, 9})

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


class AppId(unittest.TestCase):
    def test_a_shortcut_id_is_shifted_to_the_32_bit_one(self):
        long = str((3000000000 << 32) | 0x02000000).encode()
        self.assertEqual(nlr.appid_of([], {b"SteamAppId": b"0", b"SteamGameId": long}), "3000000000")
        self.assertEqual(nlr.appid_of([], {b"SteamGameId": b"42"}), "42")
        self.assertEqual(nlr.appid_of(["AppId=7"], {b"SteamGameId": long}), "7")
        self.assertIsNone(nlr.appid_of([], {b"SteamAppId": b"0"}))


class Plan(Base):
    def setUp(self):
        super().setUp()
        self.sys = sysfs(self.tmp + "/sys", cores=max(2, (os.cpu_count() or 4) // 2))
        self.cfg = self.tmp + "/launch.json"
        os.environ["XDG_CACHE_HOME"] = self.tmp + "/cache"
        self.addCleanup(os.environ.pop, "XDG_CACHE_HOME", None)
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
        self.assertEqual(p["env"][b"WINEDEBUG"], b"-all,+microsecs,+pid,+fps")
        self.assertEqual(p["frames"], (self.tmp + "/run/norn/wine-fps/42.log", (b":trace:fps:", b":trace:frametime:")))

    def test_frametime_only_when_the_build_has_the_channel(self):
        argv = self.proton("GE-Proton11-1")
        so = os.path.dirname(argv[4]) + "/files/lib/wine/x86_64-unix/win32u.so"
        put(so, "target_frametime\0")
        self.assertNotIn(b"frametime", self.make(argv)["env"][b"WINEDEBUG"])
        with open(so, "wb") as f:
            f.write(b"x\xfffps\0\xffframetime\0x")
        self.assertEqual(self.make(argv)["env"][b"WINEDEBUG"], b"-all,+microsecs,+pid,+fps,+frametime")
        st = os.stat(so)
        with open(so, "r+b") as f:
            f.write(b"\0" * st.st_size)
        os.utime(so, ns=(st.st_atime_ns, st.st_mtime_ns))       # same size and time: the cached answer is used
        self.assertIn(b"+frametime", self.make(argv)["env"][b"WINEDEBUG"])

    def test_a_build_with_the_interface_gets_no_winedebug(self):
        for n, arch in enumerate(("x86_64", "i386")):
            argv = self.proton("GE-Proton11-1", name="ft%d" % n)
            so = "%s/files/lib/wine/%s-unix/win32u.so" % (os.path.dirname(argv[4]), arch)
            put(so, "\0PROTONFT\0")                        # the magic alone does not tell
            self.assertIn(b"WINEDEBUG", self.make(argv)["env"], arch)
            put(so, "\0PROTON_FRAMETIME_DIR\0frametime, but no channel\0")
            p = self.make(argv)
            self.assertNotIn(b"WINEDEBUG", p["env"], arch)
            self.assertIsNone(p["frames"])
            self.assertEqual(p["stale"], self.tmp + "/run/norn/wine-fps/42.log")     # an earlier start's lines go
            self.assertIn(b"WINE_CPU_TOPOLOGY", p["env"])
            self.assertTrue(nlr.has_interface(os.path.dirname(argv[4])))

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
        for val in ("-all", "fixme-all", "-all,err-ntdll,warn-seh"):
            p = self.make(argv, WINEDEBUG=val)
            self.assertEqual((p["env"][b"WINEDEBUG"], p["frames"][1]),
                             (val.encode() + b",+microsecs,+pid,+fps", nlr.MARKERS), val)
        for val in ("+loaddll", "-all,+fps", "warn+seh", "-all,trace+x", "relay", "fixme-all,game.exe:+tid"):
            p = self.make(argv, WINEDEBUG=val)
            self.assertNotIn(b"WINEDEBUG", p["env"], val)
            self.assertIsNone(p["frames"], val)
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

    def test_filter_keeps_raw_lines_and_passes_the_rest(self):
        r, w = os.pipe()
        r2, w2 = os.pipe()
        fps = b"12.000001:0020:0024:trace:fps:f 0x1 @ approx 59.94fps, total 60.01fps\n"
        ft = b"12.000002:0020:0024:trace:frametime:f 16683\n"
        os.write(w, b"hello\n" + fps + b"game:fps: 60 trace:frametime\n" + ft + b"bye no newline")
        os.close(w)
        os.mkdir(self.tmp + "/frames")
        path = self.tmp + "/frames/frames.log"
        nlr.pump(r, w2, path, nlr.MARKERS)
        self.assertEqual(os.read(r2, 1000), b"hello\ngame:fps: 60 trace:frametime\nbye no newline")
        with open(path, "rb") as f:
            self.assertEqual(f.read(), fps + ft)
        for _ in range(3):
            nlr.write_frames(path, b"x" * (nlr.FRAMES_MAX // 2 + 1))
        self.assertEqual(sorted(os.listdir(self.tmp + "/frames")), ["frames.log", "frames.log.1"])
        nlr.write_frames(path, b"x" * (nlr.FRAMES_MAX + 1))
        self.assertEqual(os.path.getsize(path), 0)                             # rotated: the new file is there
        self.assertLess(os.path.getsize(path), nlr.FRAMES_MAX + 1)
        for fd in (r, r2, w2):
            os.close(fd)


SHOW = [sys.executable, "-c", "import os,sys,json;print(json.dumps([sys.argv[1:], os.environ.get('WINEDEBUG'),"
        "os.environ.get('MY'), os.environ.get('NORN_RUN_ACTIVE')]))"]


class Exec(Base):
    """The real program: whatever happens, the command runs with its arguments as they were."""
    ARGS = ["a b", "$HOME", "`x`", ";", "", "--", "%command%", "ü\"'"]

    def run_it(self, cmd, **env):
        e = dict(os.environ, NORN_LAUNCH_CONFIG=self.tmp + "/launch.json", XDG_RUNTIME_DIR=self.tmp + "/run", MY="kept",
                 XDG_CACHE_HOME=self.tmp + "/cache")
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
        self.assertEqual((r.stdout, r.stderr), ("-all,+microsecs,+pid,+fps\n", "err line\n"))
        with open(self.tmp + "/run/norn/wine-fps/7.log") as f:
            self.assertEqual(f.read(), "1:trace:fps:x 0x1 @ approx 30.00fps, total 31.00fps\n")

    def measuring_game(self):
        put(self.tmp + "/launch.json", '{"measure_frames": true}')
        put(self.tmp + "/GE/version", "1 GE-Proton10-34\n")
        put(self.tmp + "/GE/proton", "import os,sys\n"
            "open(sys.argv[2],'w').write(os.environ.get('WINEDEBUG','unset'))\n")
        return self.launcher(sys.executable, self.tmp + "/GE/proton", "run", self.tmp + "/seen")

    def test_no_measuring_with_a_closed_standard_stream(self):
        cmd = self.measuring_game()
        for closed in ("<&-", ">&-", "2>&-"):
            self.run_it(["sh", "-c", 'exec "$@" ' + closed, "sh"] + cmd, SteamAppId="7")
            with open(self.tmp + "/seen") as f:
                self.assertEqual(f.read(), "unset", closed)
            os.unlink(self.tmp + "/seen")

    def script(self, body, **env):
        """Run norn_launch inside a helper that breaks something first."""
        return self.run_it([sys.executable, "-I", "-B", "-c", "import os, signal, sys\nsys.path.insert(0, %r)\n"
                            "import norn_launch as n\n" % SRC + body], **env)

    def test_second_fork_failing_leaves_stderr_alone(self):
        r = self.script("real, calls = os.fork, []\n"
                        "def fork():\n"
                        "    calls.append(1)\n"
                        "    if len(calls) > 1: raise OSError('no more processes')\n"
                        "    return real()\n"
                        "os.fork = fork\n"
                        "try:\n    n.start_filter(%r, n.MARKERS)\n"
                        "except OSError:\n    print('raised')\n"
                        "os.write(2, b'still here\\n')\n" % (self.tmp + "/f.log"))
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "raised\n", "still here\n"))

    def test_time_limit_striking_late(self):
        """At the disarm, after the affinity was set: the command still runs, unchanged and unrestricted."""
        cpus = sorted(os.sched_getaffinity(0))
        r = self.script("n.make_plan = lambda a, e: {'env': {b'MY': b'changed'}, 'cpus': {%d}, 'frames': None, 'stale': None}\n"
                        "real = signal.setitimer\n"
                        "def timer(which, value, *a):\n"
                        "    if value == 0 and not timer.hit:\n"
                        "        timer.hit = True\n"
                        "        raise n._Late()\n"
                        "    return real(which, value, *a)\n"
                        "timer.hit = False\n"
                        "signal.setitimer = timer\n"
                        "n.main([sys.executable, '-c', 'import os;print(os.environ[\"MY\"], "
                        "len(os.sched_getaffinity(0)))'])\n" % cpus[0])
        self.assertEqual(r.stdout, "kept %d\n" % len(cpus), r.stderr)

    def test_slow_frametime_search_costs_only_the_channel(self):
        """A win32u.so that never answers: the real time limit strikes inside the search."""
        root = sysfs(self.tmp + "/sys", cores=4)
        put(self.tmp + "/launch.json", '{"layout": "physical", "measure_frames": true}')
        put(self.tmp + "/GE/version", "1 GE-Proton10-34\n")
        put(self.tmp + "/GE/proton", "")
        so = self.tmp + "/GE/files/lib/wine/x86_64-unix/win32u.so"
        os.makedirs(os.path.dirname(so))
        os.mkfifo(so)
        r = self.script("real = n.make_plan\n"
                        "n.make_plan = lambda a, e: real(a, e, %r, %r)\n"
                        "os.sched_getaffinity = lambda pid: set(range(8))\n"
                        "os.sched_setaffinity = lambda pid, cpus: None\n"
                        "n.start_filter = lambda *a: None\n"
                        "new = n.prepare([%r, 'run'], {b'SteamAppId': b'7', b'XDG_RUNTIME_DIR': %r})\n"
                        "print(new[b'WINE_CPU_TOPOLOGY'].decode(), new[b'WINEDEBUG'].decode())\n"
                        % (root, self.tmp + "/launch.json", self.tmp + "/GE/proton", os.fsencode(self.tmp + "/run")))
        self.assertEqual(r.stdout, "4:0,1,2,3 -all,+microsecs,+pid,+fps\n", r.stderr)
        self.assertFalse(os.path.exists(self.tmp + "/cache/norn/wine-channels.json"))

    # The stub as first shipped. Installed copies are never refreshed by upgrades: never edit this text.
    STUB_V1 = """#!/bin/sh
# norn-managed-file
norn_p=/usr/bin/python3 norn_l="@LIB@/norn_launch.py" norn_s=0
while read -r norn_k norn_v; do [ "$norn_k" = SigIgn: ] && norn_s=$norn_v; done </proc/$$/status
"$norn_p" -I -B "$norn_l" --check >/dev/null 2>&1 && exec "$norn_p" -I -B "$norn_l" --sigign "$norn_s" "$@"
exec "$@"
"""

    def test_first_stub_still_drives_the_current_program(self):
        put(self.tmp + "/v1", self.STUB_V1.replace("@LIB@", SRC))
        show = ["grep", "^SigIgn", "/proc/self/status"]
        def run(cmd):
            return self.run_it(["sh", "-c", "trap '' PIPE; exec \"$@\"", "sh"] + cmd)
        self.assertEqual(run(["sh", self.tmp + "/v1"] + show).stdout, run(show).stdout)
        r = self.run_it(["sh", self.tmp + "/v1"] + SHOW + self.ARGS)
        args, _debug, _my, mark = json.loads(r.stdout)
        self.assertEqual((args, mark), (self.ARGS, "1"), r.stderr)            # "1": through the program, not around it

    def test_exec_error_falls_back_to_the_shell(self):
        path = self.tmp + "/no shebang"
        put(path, 'echo "ran $1 $MY"\n')
        os.chmod(path, 0o755)
        r = self.run_it(self.launcher(path, "a b"))
        self.assertEqual((r.returncode, r.stdout), (0, "ran a b kept\n"), r.stderr)

    def stub(self, lib):
        """The shell stub exactly as install.sh writes it."""
        with open(os.path.join(_path.ROOT, "install.sh")) as f:
            script = f.read()
        block = script[script.index("        { printf '#!/bin/sh"):]
        block = block[:block.index('> "$tmp"')]
        stub = self.tmp + "/norn-run"
        subprocess.run(["bash", "-c", 'MARK=m lib="$1"\n%s > "$2"' % block, "x", lib, stub], check=True)
        return stub

    def test_installed_stub_survives_missing_files(self):
        put(self.tmp + "/broken/norn_launch.py", "def (\n")
        for lib in (SRC, self.tmp + "/gone", self.tmp + "/broken"):
            r = self.run_it(["sh", self.stub(lib)] + SHOW + self.ARGS)
            self.assertEqual(json.loads(r.stdout)[0], self.ARGS, lib)

    def test_signals_are_left_as_inherited(self):
        stub = self.stub(SRC)
        show = ["grep", "-E", "^Sig(Ign|Blk)", "/proc/self/status"]
        for trap in ("", "trap '' PIPE; ", "trap '' XFSZ ALRM; ", "trap '' PIPE XFSZ ALRM INT HUP; "):
            def run(cmd):                   # the control goes through a shell too, as Steam's line does
                return self.run_it(["sh", "-c", trap + 'exec "$@"', "sh"] + cmd).stdout
            self.assertEqual(run(["sh", stub] + show), run(show), trap)
        def block():
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM, signal.SIGUSR1})
        # norn-run itself keeps a blocked mask. (Some shells, Debian's dash among them, clear it when they start,
        # so this is checked without the stub.)
        r, c = (subprocess.run(cmd, capture_output=True, text=True, preexec_fn=block, timeout=20).stdout
                for cmd in (self.launcher(*show), show))
        self.assertEqual(r, c)

    def test_stub_keeps_the_games_own_variables(self):
        r = self.run_it(["sh", self.stub(SRC), "sh", "-c", 'echo "$k $v $s $p $l"'], k="1", v="2", s="3", p="4", l="5")
        self.assertEqual(r.stdout, "1 2 3 4 5\n")


if __name__ == "__main__":
    unittest.main()
