"""packaging/norn-setup against a fake root (ROOT_PREFIX) and a temp HOME, with stubbed systemctl/sysctl on PATH."""
import os
import shutil
import subprocess
import tempfile
import unittest

import _path

SETUP = os.path.join(_path.ROOT, "packaging", "norn-setup")
MARK = "norn-managed-file"


def slurp(path):
    with open(path) as f:
        return f.read()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.prefix, self.home, self.stub, self.log, self.share = t + "/root", t + "/home", t + "/stub", t + "/log", t + "/share"
        for d in (self.prefix, self.home, self.stub, self.share):
            os.makedirs(d)
        R = _path.ROOT
        for f in ("90-norn.conf", "gamemode-etc.ini.in", "norn.conf"):
            shutil.copy(os.path.join(R, "root", f), self.share)
        for d in ("gaming.slice.d", "session.slice.d", "app-steam@.service.d", "app-.service.d"):
            shutil.copytree(os.path.join(R, "user", d), os.path.join(self.share, "user", d))
        os.makedirs(self.p("usr/lib/systemd/system"))
        open(self.p("usr/lib/systemd/system/norn@.service"), "w").close()
        os.makedirs(self.p("etc"))
        shutil.copy(os.path.join(R, "root", "norn.conf"), self.p("etc/norn.conf"))      # the package's conffile
        self.stub_script("systemctl", "")
        self.stub_script("sysctl", "")
        with open(t + "/swaps", "w") as f:
            f.write("Filename Type Size Used Priority\n/dev/zram0 partition 100 0 100\n")
        self.swaps = t + "/swaps"
        self.drm = t + "/drm"
        os.makedirs(self.drm)

    def tearDown(self):
        self.tmp.cleanup()

    def p(self, *parts):
        return os.path.join(self.prefix, *parts)

    def stub_script(self, name, extra):
        p = "%s/%s" % (self.stub, name)
        with open(p, "w") as f:
            f.write('#!/bin/sh\necho "%s $*" >> "%s"\n%s\n' % (name, self.log, extra))
        os.chmod(p, 0o755)

    def card(self, n, vram, driver="amdgpu"):
        d = "%s/card%d/device" % (self.drm, n)
        os.makedirs(d)
        os.makedirs("%s/drivers/%s" % (self.tmp.name, driver), exist_ok=True)
        os.symlink("%s/drivers/%s" % (self.tmp.name, driver), d + "/driver")
        with open(d + "/mem_info_vram_total", "w") as f:
            f.write(str(vram))

    def sh(self, *args, **env):
        e = dict(os.environ, HOME=self.home, PATH=self.stub + ":" + os.environ["PATH"], ROOT_PREFIX=self.prefix,
                 NORN_SHARE=self.share, PROC_SWAPS=self.swaps, DRM_DIR=self.drm)
        e.pop("XDG_CONFIG_HOME", None)
        e.update(env)
        return subprocess.run(["bash", SETUP] + list(args), env=e, capture_output=True, text=True, timeout=60)

    def calls(self):
        try:
            with open(self.log) as f:
                return f.read().splitlines()
        except OSError:
            return []

    def read(self, *parts):
        with open(self.p(*parts)) as f:
            return f.read()

    def tree(self):
        out = []
        for base, _d, files in os.walk(self.prefix):
            out += [os.path.join(base, f) for f in files]
        return sorted(out)


class NextToInstallSh(Base):
    """Files of an install.sh installation: setup refuses with the steps, undo touches nothing."""

    def installsh_root(self):
        os.makedirs(self.p("usr/local/sbin"))
        open(self.p("usr/local/sbin/norn"), "w").write("#!/bin/sh\n# norn-managed-file\n")

    def test_the_root_part_refuses_and_changes_nothing(self):
        self.installsh_root()
        before = self.tree()
        r = self.sh("4242")
        self.assertEqual(r.returncode, 1)
        self.assertIn("sudo ./install.sh uninstall", r.stderr)
        self.assertIn("usr/local/sbin/norn", r.stderr)
        self.assertEqual((self.tree(), self.calls()), (before, []))

    def test_a_leftover_pycache_directory_is_not_an_installation(self):
        os.makedirs(self.home + "/.local/lib/norn/__pycache__")
        open(self.home + "/.local/lib/norn/__pycache__/norn_common.cpython-313.pyc", "w").close()
        r = self.sh("--user")
        self.assertNotIn("still present", r.stderr)
        self.assertTrue(any("daemon-reload" in c for c in self.calls()), r.stderr)

    def test_the_watcher_file_of_an_installation_is_found(self):
        os.makedirs(self.home + "/.local/lib/norn")
        open(self.home + "/.local/lib/norn/norn-watch.py", "w").close()
        self.assertIn("still present", self.sh("--user").stderr)

    def test_the_user_part_refuses_and_changes_nothing(self):
        os.makedirs(self.home + "/.local/lib/norn")
        open(self.home + "/.local/lib/norn/norn-watch.py", "w").close()
        r = self.sh("--user")
        self.assertEqual(r.returncode, 1)
        self.assertIn("./install.sh --user uninstall", r.stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse(os.path.exists(self.home + "/.config"))

    def test_undo_leaves_everything_alone(self):
        self.installsh_root()
        os.makedirs(self.p("etc/sysctl.d"))
        open(self.p("etc/sysctl.d/90-norn.conf"), "w").write("# norn-managed-file\n")
        before = self.tree()
        r = self.sh("--undo")
        self.assertEqual(r.returncode, 0)
        self.assertEqual((self.tree(), self.calls()), (before, []))
        os.makedirs(self.home + "/.config/systemd/user")
        open(self.home + "/.config/systemd/user/norn-watch.service", "w").write("# norn-managed-file\n")
        self.assertEqual(self.sh("--user", "--undo").returncode, 0)
        self.assertTrue(os.path.exists(self.home + "/.config/systemd/user/norn-watch.service"))
        self.assertEqual(self.calls(), [])


class RootPart(Base):
    def test_setup_then_undo_leaves_the_tree_as_it_was(self):
        self.card(0, 100)
        self.card(1, 5000)
        before = self.tree()
        r = self.sh("4242")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("gpu_device=1", self.read("etc/gamemode.ini"))             # the card with the most VRAM
        self.assertIn("vm.swappiness", self.read("etc/sysctl.d/90-norn.conf"))   # zram is active
        self.assertIn("CORE_SPLIT=off", self.read("etc/norn.conf"))              # no --game-mode: untouched
        c = self.calls()
        self.assertLess(c.index("systemctl enable norn@4242.service"), c.index("systemctl restart norn@4242.service"))
        self.stub_script("systemctl", 'case "$1" in list-units) echo "norn@1000.service loaded active";; '
                                      'list-unit-files) echo "norn@77.service enabled";; esac')
        r = self.sh("--undo")
        self.assertEqual(r.returncode, 0, r.stderr)
        c = self.calls()
        for u in ("1000", "77"):
            self.assertIn("systemctl disable --now norn@%s.service" % u, c)
        self.assertEqual(self.tree(), before)

    def test_a_login_name_is_resolved_and_root_is_refused(self):
        r = self.sh("root")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not root", r.stderr)
        self.assertEqual(self.sh("0").returncode, 1)
        r = self.sh("no-such-user-xyz")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.calls(), [])

    def test_game_mode_is_recorded_and_undone_without_touching_other_lines(self):
        conf = self.read("etc/norn.conf").replace("SPLIT_GUESTS=off", "SPLIT_GUESTS=on")
        with open(self.p("etc/norn.conf"), "w") as f:
            f.write(conf)
        self.assertEqual(self.sh("4242", "--game-mode").returncode, 0)
        t = self.read("etc/norn.conf")
        self.assertIn("CORE_SPLIT=on", t)
        self.assertIn("CACHE_SPLIT=on", t)
        self.assertIn("SPLIT_GUESTS=on", t)
        self.assertEqual(self.sh("4242", "--game-mode").returncode, 0)           # again: one marker line only
        self.assertEqual(self.read("etc/norn.conf").count("norn-setup: game mode"), 1)
        self.assertEqual(self.sh("--undo").returncode, 0)
        t = self.read("etc/norn.conf")
        self.assertIn("CORE_SPLIT=off", t)
        self.assertIn("CACHE_SPLIT=off", t)
        self.assertIn("SPLIT_GUESTS=on", t)
        self.assertNotIn("norn-setup:", t)

    def test_a_conf_we_did_not_write_is_not_edited(self):
        with open(self.p("etc/norn.conf"), "w") as f:
            f.write("CORE_SPLIT=off\n")
        r = self.sh("4242", "--game-mode")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.read("etc/norn.conf"), "CORE_SPLIT=off\n")
        self.assertIn("norn.conf", r.stderr)

    def test_a_missing_conf_is_recreated_all_off(self):
        os.unlink(self.p("etc/norn.conf"))
        self.assertEqual(self.sh("4242").returncode, 0)
        self.assertIn("CORE_SPLIT=off", self.read("etc/norn.conf"))

    def test_no_zram_installs_only_the_watermark(self):
        with open(self.swaps, "w") as f:
            f.write("Filename Type Size Used Priority\n/dev/sda2 partition 100 0 -2\n")
        self.assertEqual(self.sh("4242").returncode, 0)
        t = self.read("etc/sysctl.d/90-norn.conf")
        self.assertIn("vm.watermark_scale_factor", t)
        self.assertNotIn("swappiness", t)

    def test_foreign_files_are_kept_and_reported(self):
        self.card(0, 1)
        os.makedirs(self.p("etc/sysctl.d"))
        for f, text in (("etc/gamemode.ini", "[general]\n"), ("etc/sysctl.d/90-norn.conf", "vm.swappiness=1\n")):
            with open(self.p(f), "w") as g:
                g.write(text)
        r = self.sh("4242")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.read("etc/gamemode.ini"), "[general]\n")
        self.assertEqual(self.read("etc/sysctl.d/90-norn.conf"), "vm.swappiness=1\n")
        r = self.sh("--undo")
        self.assertEqual(r.returncode, 1)                                          # reported, not removed
        self.assertEqual(self.read("etc/gamemode.ini"), "[general]\n")

    def test_undo_finds_enabled_instances_without_a_running_systemd(self):
        os.makedirs(self.p("etc/systemd/system/multi-user.target.wants"))
        open(self.p("etc/systemd/system/multi-user.target.wants/norn@555.service"), "w").close()
        self.assertEqual(self.sh("--undo").returncode, 0)
        self.assertTrue(any(c.startswith("systemctl disable") and "norn@555.service" in c for c in self.calls()))

    def test_installed_package_missing_is_an_error(self):
        os.unlink(self.p("usr/lib/systemd/system/norn@.service"))
        self.assertEqual(self.sh("4242").returncode, 1)


class UserPart(Base):
    def setUp(self):
        super().setUp()
        if self._testMethodName in ("test_setup_and_undo", "test_a_foreign_dropin_is_kept_unless_it_has_the_same_settings"):
            self.program()

    def cfg(self, *parts):
        return os.path.join(self.home, ".config", "systemd", "user", *parts)

    def test_setup_and_undo(self):
        r = self.sh("--user")
        self.assertEqual(r.returncode, 0, r.stderr)
        for d, f in (("gaming.slice.d", "50-memory.conf"), ("session.slice.d", "50-memory.conf"),
                     ("app-steam@.service.d", "50-gaming.conf"), ("app-.service.d", "10-oom.conf")):
            self.assertIn(MARK, slurp(self.cfg(d, f)))
        c = self.calls()
        self.assertIn("systemctl --user enable norn-watch.service", c)
        os.makedirs(os.path.join(self.home, ".config", "autostart"))
        with open(os.path.join(self.home, ".config", "autostart", "io.github.marthofdoom.norn.desktop"), "w") as f:
            f.write("[Desktop Entry]\n# %s\n" % MARK)
        with open(self.cfg("app-.service.d", "mine.conf"), "w") as f:
            f.write("[Service]\nNice=1\n")                                        # not ours
        r = self.sh("--user", "--undo")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(self.cfg("gaming.slice.d")))
        self.assertTrue(os.path.exists(self.cfg("app-.service.d", "mine.conf")))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".config", "autostart", "io.github.marthofdoom.norn.desktop")))

    def program(self):
        """The package's program files under the fake root, as dpkg puts them."""
        lib = self.p("usr/libexec/norn")
        os.makedirs(lib, exist_ok=True)
        for n in os.listdir(os.path.join(_path.ROOT, "src")):
            if n.endswith(".py"):
                shutil.copy(os.path.join(_path.ROOT, "src", n), lib)
        return lib

    def game(self):
        """Start a "game" through the stub, as a launch line does; (exit, output, went through the program)."""
        r = subprocess.run([self.home + "/.local/bin/norn-run", "sh", "-c", 'echo "$1 ${NORN_RUN_ACTIVE:-no}"', "sh", "a b"],
                           env=dict(os.environ, HOME=self.home, XDG_CACHE_HOME=self.tmp.name + "/cache",
                                    NORN_LAUNCH_CONFIG=self.tmp.name + "/none.json"),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout[:4]), (0, "a b "), r.stderr)
        return r.stdout.split()[-1] == "1"

    def test_the_game_starts_through_upgrade_remove_and_purge(self):
        lib = self.program()
        self.assertEqual(self.sh("--user").returncode, 0)
        stub = slurp(self.home + "/.local/bin/norn-run")
        self.assertIn('norn_l="%s/norn_launch.py"' % lib, stub)
        self.assertTrue(self.game())
        with open(lib + "/norn_launch.py", "a") as f:                   # upgrade: a newer program, the same stub
            f.write("\n# newer\n")
        self.assertTrue(self.game())
        os.rename(lib + "/norn_layout.py", lib + "/away")               # half unpacked
        self.game()
        os.rename(lib + "/away", lib + "/norn_layout.py")
        with open(lib + "/norn_launch.py", "w") as f:                   # a broken upgrade
            f.write("def (")
        self.assertFalse(self.game())
        self.program()
        os.makedirs(lib + "/__pycache__", exist_ok=True)
        for n in os.listdir(lib):                                       # remove: the files go, caches may stay
            if n.endswith(".py"):
                os.unlink(os.path.join(lib, n))
        self.assertFalse(self.game())
        shutil.rmtree(self.prefix)                                      # purge: nothing of the package is left
        self.assertFalse(self.game())
        self.assertEqual(slurp(self.home + "/.local/bin/norn-run"), stub)

    def test_undo_keeps_a_passthrough_while_a_launch_line_names_norn_run(self):
        self.program()
        path = self.home + "/.local/bin/norn-run"
        passthrough = '#!/bin/sh\n# %s\nexec "$@"\n' % MARK
        flat = "/.var/app/com.valvesoftware.Steam/.local/share/Steam/userdata/1/config/shortcuts.vdf"
        for name in ("/.local/share/Steam/userdata/1/config/localconfig.vdf", "/.steam/steam/userdata/1/config/localconfig.vdf",
                     flat, "/.local/share/norn/launch-originals.json"):
            self.assertEqual(self.sh("--user").returncode, 0)
            os.makedirs(os.path.dirname(self.home + name), exist_ok=True)
            with open(self.home + name, "w") as f:
                f.write("x/norn-run %command%")
            r = self.sh("--user", "--undo")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(slurp(path), passthrough, name)
            self.assertFalse(self.game())
            os.unlink(self.home + name)
        self.assertEqual(self.sh("--user", "--undo").returncode, 0)     # nothing names it any more
        self.assertFalse(os.path.exists(path))

    def test_a_foreign_norn_run_is_left_alone_and_the_stub_needs_the_program(self):
        r = self.sh("--user")
        self.assertEqual(r.returncode, 1)                               # no program installed: no stub
        self.assertFalse(os.path.exists(self.home + "/.local/bin/norn-run"))
        self.program()
        os.makedirs(self.home + "/.local/bin", exist_ok=True)
        with open(self.home + "/.local/bin/norn-run", "w") as f:
            f.write("mine\n")
        self.assertEqual(self.sh("--user").returncode, 1)
        self.assertEqual(slurp(self.home + "/.local/bin/norn-run"), "mine\n")

    def test_setup_and_install_sh_write_the_same_stub(self):
        def block(path):
            s = slurp(os.path.join(_path.ROOT, path))
            s = s[s.index("{ printf '#!/bin/sh\\n# %s\\nnorn_p"):]
            return [l.strip() for l in s[:s.index('> "$tmp"')].splitlines()]
        self.assertEqual(block("install.sh"), block("packaging/norn-setup"))

    def test_a_foreign_dropin_is_kept_unless_it_has_the_same_settings(self):
        os.makedirs(self.cfg("gaming.slice.d"))
        with open(self.cfg("gaming.slice.d", "50-memory.conf"), "w") as f:
            f.write("[Slice]\nMemoryLow=0\n")
        r = self.sh("--user")
        self.assertEqual(r.returncode, 1)
        self.assertIn("MemoryLow=0", slurp(self.cfg("gaming.slice.d", "50-memory.conf")))
        with open(self.cfg("gaming.slice.d", "50-memory.conf"), "w") as f:
            f.write(slurp(os.path.join(self.share, "user", "gaming.slice.d", "50-memory.conf")).replace("# " + MARK, ""))
        self.assertEqual(self.sh("--user").returncode, 0)
        self.assertIn(MARK, slurp(self.cfg("gaming.slice.d", "50-memory.conf")))

    def test_help_and_bad_arguments(self):
        self.assertEqual(self.sh("--help").returncode, 0)
        self.assertEqual(self.sh("--bogus").returncode, 1)
        self.assertEqual(self.sh("--user", "x").returncode, 1)


if __name__ == "__main__":
    unittest.main()
