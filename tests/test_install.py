"""install.sh against a fake root (ROOT_PREFIX) and a temp HOME, with stubbed systemctl/sysctl on PATH."""
import os
import subprocess
import tempfile
import unittest

import _path

INSTALL = os.path.join(_path.ROOT, "install.sh")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.prefix, self.home, self.stub, self.log = t + "/root", t + "/home", t + "/stub", t + "/log"
        for d in (self.prefix, self.home, self.stub):
            os.makedirs(d)
        self.stub_script("systemctl", "")
        self.stub_script("sysctl", "")
        with open(t + "/swaps", "w") as f:
            f.write("Filename Type Size Used Priority\n/dev/zram0 partition 100 0 100\n")
        self.swaps = t + "/swaps"
        self.drm = t + "/drm"
        os.makedirs(self.drm)

    def tearDown(self):
        self.tmp.cleanup()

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
                 PROC_SWAPS=self.swaps, DRM_DIR=self.drm, SUDO_UID="4242")
        e.pop("XDG_CONFIG_HOME", None)
        e.pop("XDG_DATA_HOME", None)
        e.update(env)
        return subprocess.run(["bash", INSTALL] + list(args), env=e, capture_output=True, text=True, timeout=60)

    def calls(self):
        try:
            with open(self.log) as f:
                return f.read().splitlines()
        except OSError:
            return []

    def p(self, *parts):
        return os.path.join(self.prefix, *parts)


class RootInstall(Base):
    def test_clean_install_rerun_and_uninstall(self):
        self.card(0, 100)
        self.card(1, 5000)
        r = self.sh()
        self.assertEqual(r.returncode, 0, r.stderr)
        for f in ("usr/local/sbin/norn", "etc/systemd/system/norn@.service",
                  "etc/sysctl.d/90-norn.conf", "etc/gamemode.ini"):
            self.assertTrue(os.path.exists(self.p(f)), f)
        with open(self.p("etc/gamemode.ini")) as f:
            self.assertIn("gpu_device=1", f.read())               # the card with the most VRAM
        with open(self.p("etc/sysctl.d/90-norn.conf")) as f:
            self.assertIn("vm.swappiness", f.read())              # zram is active
        c = self.calls()
        self.assertIn("systemctl enable norn@4242.service", c)
        self.assertLess(c.index("systemctl enable norn@4242.service"),
                        c.index("systemctl restart norn@4242.service"))
        # rerun: still fine, restarts again so new code loads
        self.assertEqual(self.sh().returncode, 0)
        self.assertEqual(self.calls().count("systemctl restart norn@4242.service"), 2)
        # uninstall stops every instance it can find
        self.stub_script("systemctl", 'case "$1" in list-units) echo "norn@1000.service loaded active";; '
                                      'list-unit-files) echo "norn@77.service enabled";; esac')
        r = self.sh("uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        c = self.calls()
        for u in ("1000", "77", "4242"):
            self.assertIn("systemctl disable --now norn@%s.service" % u, c)
        for f in ("usr/local/sbin/norn", "etc/systemd/system/norn@.service", "etc/gamemode.ini", "etc/norn.conf"):
            self.assertFalse(os.path.exists(self.p(f)), f)

    def test_no_zram_installs_only_the_watermark(self):
        with open(self.swaps, "w") as f:
            f.write("Filename Type Size Used Priority\n/dev/sda2 partition 100 0 -2\n")
        self.assertEqual(self.sh().returncode, 0)
        with open(self.p("etc/sysctl.d/90-norn.conf")) as f:
            t = f.read()
        self.assertIn("vm.watermark_scale_factor", t)
        self.assertNotIn("swappiness", t)
        self.assertNotIn("page-cluster", t)

    def test_no_amdgpu_card_skips_gamemode_ini(self):
        self.card(0, 1, driver="nvidia")
        r = self.sh()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(self.p("etc/gamemode.ini")))

    def test_foreign_gamemode_ini_is_kept(self):
        self.card(0, 1)
        os.makedirs(self.p("etc"))
        with open(self.p("etc/gamemode.ini"), "w") as f:
            f.write("[general]\n")
        r = self.sh()
        self.assertEqual(r.returncode, 1)
        with open(self.p("etc/gamemode.ini")) as f:
            self.assertEqual(f.read(), "[general]\n")
        self.assertIn("gamemode.ini", r.stderr)

    def test_midway_failure_is_named_and_nothing_is_called_installed_after_it(self):
        self.stub_script("sysctl", "exit 1")
        self.stub_script("systemctl", 'case "$1" in enable) exit 1;; esac')
        # sysctl is not run under a prefix, so force a failure by making the unit directory unwritable
        os.makedirs(self.p("etc/sysctl.d"))
        os.chmod(self.p("etc/sysctl.d"), 0o555)
        try:
            r = self.sh()
        finally:
            os.chmod(self.p("etc/sysctl.d"), 0o755)
        if os.geteuid() != 0:
            self.assertEqual(r.returncode, 1)
            self.assertIn("install %s" % self.p("etc/sysctl.d/90-norn.conf"), r.stderr)
            self.assertIn("enable norn@4242", r.stderr)
            self.assertNotIn("installed " + self.p("etc/sysctl.d"), r.stdout)
            self.assertNotIn("root part installed", r.stdout)
            self.assertNotIn("systemctl restart norn@4242.service", self.calls())   # enable failed first

    def test_foreign_helper_blocks_enabling(self):
        os.makedirs(self.p("usr/local/sbin"))
        with open(self.p("usr/local/sbin/norn"), "w") as f:
            f.write("#!/bin/sh\nmine\n")
        r = self.sh()
        self.assertEqual(r.returncode, 1)
        self.assertFalse([c for c in self.calls() if "enable" in c or "restart" in c])
        with open(self.p("usr/local/sbin/norn")) as f:
            self.assertEqual(f.read(), "#!/bin/sh\nmine\n")

    def test_missing_or_zero_sudo_uid_refused(self):
        for v in ("", "0", "abc"):
            self.assertEqual(self.sh(SUDO_UID=v).returncode, 1, v)
        self.assertEqual(self.calls(), [])


class ConfInstall(Base):
    def conf(self):
        with open(self.p("etc/norn.conf")) as f:
            return f.read()

    def put_conf(self, text):
        os.makedirs(self.p("etc"), exist_ok=True)
        with open(self.p("etc/norn.conf"), "w") as f:
            f.write(text)

    def test_plain_install_writes_the_all_off_file(self):
        r = self.sh()
        self.assertEqual(r.returncode, 0, r.stderr)
        t = self.conf()
        self.assertIn("norn-managed-file", t)
        for line in ("CORE_SPLIT=off", "CACHE_SPLIT=off", "SPLIT_GUESTS=off", 'PAUSE=""'):
            self.assertIn(line + "\n", t)
        self.assertEqual(os.stat(self.p("etc/norn.conf")).st_mode & 0o022, 0)

    def test_plain_install_never_changes_an_existing_file(self):
        for text in ("CORE_SPLIT=on\n", "# norn-managed-file\nCORE_SPLIT=on\nPAUSE=\"x\"\n"):
            self.put_conf(text)
            r = self.sh()
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self.conf(), text)

    def test_game_mode_installs_core_and_cache_split_on_and_pause_empty(self):
        r = self.sh("--game-mode")
        self.assertEqual(r.returncode, 0, r.stderr)
        t = self.conf()
        self.assertIn("CORE_SPLIT=on\n", t)
        self.assertIn("CACHE_SPLIT=on\n", t)
        self.assertIn("SPLIT_GUESTS=off\n", t)
        self.assertIn('PAUSE=""\n', t)
        self.assertIn("systemctl restart norn@4242.service", self.calls())

    def test_game_mode_edits_only_the_two_keys_of_a_marked_file(self):
        self.put_conf("# norn-managed-file\n# my note\nCORE_SPLIT=off\nBACKGROUND_CPUS=0-3\nSPLIT_GUESTS=on\n"
                      "CACHE_SPLIT=off\nPAUSE=\"system:a.service\"\n")
        self.assertEqual(self.sh("--game-mode").returncode, 0)
        self.assertEqual(self.conf(), "# norn-managed-file\n# my note\nCORE_SPLIT=on\nBACKGROUND_CPUS=0-3\n"
                         "SPLIT_GUESTS=on\nCACHE_SPLIT=on\nPAUSE=\"system:a.service\"\n")
        self.put_conf("# norn-managed-file\nPAUSE=\"x\"\n")                 # keys missing: added
        self.assertEqual(self.sh("--game-mode").returncode, 0)
        t = self.conf()
        self.assertIn('PAUSE="x"\n', t)
        self.assertIn("CORE_SPLIT=on\n", t)
        self.assertIn("CACHE_SPLIT=on\n", t)

    def test_a_marked_file_without_a_final_newline_gets_a_clean_appended_key(self):
        self.put_conf("# norn-managed-file\nCORE_SPLIT=off\nPAUSE=\"x\"")
        self.assertEqual(self.sh("--game-mode").returncode, 0)
        self.assertEqual(self.conf(), '# norn-managed-file\nCORE_SPLIT=on\nPAUSE="x"\nCACHE_SPLIT=on\n')

    def test_game_mode_never_replaces_a_foreign_file(self):
        self.put_conf("CORE_SPLIT=off\n")
        r = self.sh("--game-mode")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.conf(), "CORE_SPLIT=off\n")
        self.assertIn("norn.conf", r.stderr)

    def test_uninstall_removes_a_marked_file_only(self):
        self.sh("--game-mode")
        self.assertEqual(self.sh("uninstall").returncode, 0)
        self.assertFalse(os.path.exists(self.p("etc/norn.conf")))
        self.put_conf("CORE_SPLIT=on\n")
        r = self.sh("uninstall")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.conf(), "CORE_SPLIT=on\n")


class ControlInstall(Base):
    FILES = ("usr/local/libexec/norn-control", "etc/systemd/system/norn-control.service",
             "usr/local/share/dbus-1/system-services/io.github.marthofdoom.norn.Control.service",
             "etc/dbus-1/system.d/io.github.marthofdoom.norn.Control.conf",
             "usr/local/share/polkit-1/actions/io.github.marthofdoom.norn.policy")

    def switches(self, name="4242.switches", text="CORE_SPLIT=on\nPAUSE=off\n"):
        d = self.p("var/lib/norn")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, name), "w") as f:
            f.write(text)
        return os.path.join(d, name)

    def test_install_rerun_and_uninstall(self):
        r = self.sh()
        self.assertEqual(r.returncode, 0, r.stderr)
        for f in self.FILES:
            self.assertTrue(os.path.exists(self.p(f)), f)
            with open(self.p(f)) as fh:
                self.assertIn("norn-managed-file", fh.read(), f)
        self.assertTrue(os.access(self.p(self.FILES[0]), os.X_OK))
        with open(self.p(self.FILES[0])) as fh:
            self.assertEqual(fh.readline(), "#!/usr/bin/python3 -I\n")
        c = self.calls()
        self.assertIn("systemctl reload dbus.service", c)
        self.assertFalse([x for x in c if "dbus" in x and ("restart" in x or "stop" in x or "disable" in x)])
        self.assertFalse([x for x in c if "norn-control" in x and ("enable" in x or "restart" in x)])   # D-Bus activated
        self.assertEqual(self.sh().returncode, 0)                                   # rerun is fine
        self.assertEqual(self.calls().count("systemctl reload dbus.service"), 2)
        self.switches()
        r = self.sh("uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        for f in self.FILES:
            self.assertFalse(os.path.exists(self.p(f)), f)
        self.assertFalse(os.path.exists(self.p("var/lib/norn")))                    # switches removed, then the empty dir
        c = self.calls()
        self.assertIn("systemctl stop norn-control.service", c)
        self.assertEqual(c.count("systemctl reload dbus.service"), 3)
        self.assertFalse([x for x in c if "dbus" in x and "restart" in x])

    def stub_with_marks(self):
        """systemctl that records, for the steps whose order matters, what was on disk at that moment."""
        m = self.tmp.name + "/marks"
        body = ('case "$*" in\n'
                '  "stop norn-control.service") [ -e "%(sw)s" ] && echo "stop:switches-present" >> "%(m)s" || echo "stop:switches-gone" >> "%(m)s";;\n'
                '  "reload dbus.service") [ -e "%(pol)s" ] && echo "dbus:files-present" >> "%(m)s" || echo "dbus:files-gone" >> "%(m)s";;\n'
                '  "reload polkit.service") [ -e "%(pol)s" ] && echo "polkit:files-present" >> "%(m)s" || echo "polkit:files-gone" >> "%(m)s";;\n'
                'esac' % dict(sw=self.p("var/lib/norn/4242.switches"), m=m, pol=self.p(self.FILES[4])))
        self.stub_script("systemctl", body)
        return m

    def test_polkit_is_reloaded_after_install_rerun_and_uninstall(self):
        self.assertEqual(self.sh().returncode, 0)
        self.assertEqual(self.calls().count("systemctl reload polkit.service"), 1)
        self.sh()
        self.assertEqual(self.calls().count("systemctl reload polkit.service"), 2)
        self.sh("uninstall")
        self.assertEqual(self.calls().count("systemctl reload polkit.service"), 3)
        self.assertFalse([c for c in self.calls() if "restart polkit" in c or "restart dbus" in c])

    def test_polkit_is_reloaded_only_when_it_is_active(self):
        self.stub_script("systemctl", 'case "$*" in "is-active --quiet polkit.service") exit 3;; esac')
        self.assertEqual(self.sh().returncode, 0)
        self.assertEqual(self.sh("uninstall").returncode, 0)
        c = self.calls()
        self.assertIn("systemctl is-active --quiet polkit.service", c)
        self.assertNotIn("systemctl reload polkit.service", c)

    def test_a_failed_polkit_reload_is_named_in_both_directions(self):
        self.stub_script("systemctl", 'case "$*" in "reload polkit.service") exit 1;; esac')
        r = self.sh()
        self.assertEqual(r.returncode, 1)
        self.assertIn("reload polkit", r.stderr)
        r = self.sh("uninstall")
        self.assertEqual(r.returncode, 1)
        self.assertIn("reload polkit", r.stderr)

    def test_a_running_control_service_is_stopped_after_daemon_reload_on_install(self):
        self.sh()
        c = self.calls()
        self.assertIn("systemctl stop norn-control.service", c)
        self.assertLess(c.index("systemctl daemon-reload"), c.index("systemctl stop norn-control.service"))
        self.assertEqual(c.count("systemctl daemon-reload"), 1)                     # once, not twice
        self.assertLess(c.index("systemctl stop norn-control.service"), c.index("systemctl enable norn@4242.service"))

    def test_uninstall_order_files_then_reloads_then_stop_then_switches(self):
        self.sh()
        self.switches()
        m = self.stub_with_marks()
        os.unlink(self.log)                                                         # only the uninstall's calls
        self.assertEqual(self.sh("uninstall").returncode, 0)
        with open(m) as f:
            marks = f.read().split()
        self.assertEqual(marks, ["dbus:files-gone", "polkit:files-gone", "stop:switches-present"])
        c = self.calls()
        order = [c.index("systemctl daemon-reload"), c.index("systemctl reload dbus.service"),
                 c.index("systemctl reload polkit.service"), c.index("systemctl stop norn-control.service")]
        self.assertEqual(order, sorted(order))
        self.assertFalse(os.path.exists(self.p("var/lib/norn")))

    def test_stale_temporary_files_are_removed_on_uninstall_but_other_files_stay(self):
        self.switches("4242.switches.tmp777", "x")
        keep = self.switches("odd.tmp", "keep")
        self.switches()
        self.assertEqual(self.sh("uninstall").returncode, 0)
        self.assertFalse(os.path.exists(self.p("var/lib/norn/4242.switches.tmp777")))
        self.assertTrue(os.path.exists(keep))

    def test_uninstall_removes_only_switches_files_we_wrote(self):
        mine = self.switches()
        odd = [self.switches("5.switches", "CORE_SPLIT=on\nother stuff\n"), self.switches("notes.txt", "keep\n"),
               self.switches("6.switches", "")]
        r = self.sh("uninstall")
        self.assertEqual(r.returncode, 1)                                            # something was left alone
        self.assertFalse(os.path.exists(mine))
        for f in odd:
            self.assertTrue(os.path.exists(f), f)
        self.assertIn("5.switches", r.stderr)

    def test_a_foreign_file_is_skipped_and_named(self):
        os.makedirs(self.p("etc/dbus-1/system.d"))
        with open(self.p(self.FILES[3]), "w") as f:
            f.write("<busconfig/>\n")
        r = self.sh()
        self.assertEqual(r.returncode, 1)
        self.assertIn(self.p(self.FILES[3]), r.stderr)
        with open(self.p(self.FILES[3])) as f:
            self.assertEqual(f.read(), "<busconfig/>\n")
        self.assertIn("incomplete", r.stderr)
        r = self.sh("uninstall")
        with open(self.p(self.FILES[3])) as f:
            self.assertEqual(f.read(), "<busconfig/>\n")
        self.assertFalse(os.path.exists(self.p(self.FILES[0])))

    def test_installed_files_match_the_sources(self):
        self.sh()
        for src, dest in zip(("norn-control", "norn-control.service", "io.github.marthofdoom.norn.Control.service",
                              "io.github.marthofdoom.norn.Control.conf", "io.github.marthofdoom.norn.policy"), self.FILES):
            with open(os.path.join(_path.ROOT, "root", src)) as a, open(self.p(dest)) as b:
                self.assertEqual(a.read(), b.read(), src)

    def test_unit_is_hardened(self):
        with open(os.path.join(_path.ROOT, "root", "norn-control.service")) as f:
            text = f.read()
        for line in ("Type=dbus", "BusName=io.github.marthofdoom.norn.Control", "ProtectSystem=strict",
                     "ReadWritePaths=/var/lib/norn", "ProtectHome=yes", "PrivateTmp=yes", "NoNewPrivileges=yes",
                     "RestrictAddressFamilies=AF_UNIX", "CapabilityBoundingSet=\n"):
            self.assertIn(line, text)
        self.assertNotIn("[Install]", text)                                          # started by D-Bus only


class UserInstall(Base):
    def dropin(self, text):
        p = self.home + "/.config/systemd/user/gaming.slice.d/50-memory.conf"
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        return p

    def test_same_directives_replaced_different_skipped(self):
        p = self.dropin("# my own comment\n\n[Slice]\nMemoryLow=infinity\nCPUWeight=1000\n")
        o = self.home + "/.config/systemd/user/app-.service.d/10-oom.conf"
        os.makedirs(os.path.dirname(o))
        with open(o, "w") as f:
            f.write("[Service]\nOOMScoreAdjust=300\n")
        r = self.sh("--user")
        self.assertEqual(r.returncode, 1)
        with open(p) as f:
            self.assertIn("norn-managed-file", f.read())
        with open(o) as f:
            self.assertEqual(f.read(), "[Service]\nOOMScoreAdjust=300\n")
        self.assertIn(o, r.stderr)

    def test_install_enable_restart_and_uninstall(self):
        r = self.sh("--user")
        self.assertEqual(r.returncode, 0, r.stderr)
        c = self.calls()
        self.assertEqual(c[-2:], ["systemctl --user enable norn-watch.service",
                                  "systemctl --user restart norn-watch.service"])
        self.assertTrue(os.path.exists(self.home + "/.local/lib/norn/norn_common.py"))
        for n in ("norn_framelog.py", "norn_launch.py", "norn-watch.py"):
            self.assertTrue(os.path.exists(self.home + "/.local/lib/norn/" + n), n)
        self.assertFalse(os.path.exists(self.home + "/.local/lib/norn/frame_capture.py"))
        r = self.sh("--user", "uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        left = [os.path.join(d, f) for d, _, fs in os.walk(self.home) for f in fs]
        self.assertEqual(left, [])

    def pyc(self, others=()):
        d = self.home + "/.local/lib/norn/__pycache__"
        os.makedirs(d, exist_ok=True)
        for n in ("norn_common.cpython-313.pyc", "norn-gui.cpython-313.pyc") + tuple(others):
            open(d + "/" + n, "w").close()
        return d

    def test_uninstall_removes_our_bytecode_and_then_the_directories(self):
        self.assertEqual(self.sh("--user").returncode, 0)
        self.pyc()
        self.assertEqual(self.sh("--user", "uninstall").returncode, 0)
        self.assertFalse(os.path.exists(self.home + "/.local/lib/norn"))

    def test_uninstall_leaves_bytecode_of_other_modules_and_the_directory(self):
        self.assertEqual(self.sh("--user").returncode, 0)
        d = self.pyc(["someone_else.cpython-313.pyc"])
        self.assertEqual(self.sh("--user", "uninstall").returncode, 0)
        self.assertEqual(os.listdir(d), ["someone_else.cpython-313.pyc"])

    def test_the_first_version_of_install_sh_leaves_a_directory_that_norn_setup_ignores(self):
        # the install.sh of the first commit does not know __pycache__: its uninstall leaves the directory behind
        import shutil
        import subprocess
        old = subprocess.run(["git", "-C", _path.ROOT, "show", "8318fc5:install.sh"], capture_output=True, text=True)
        if old.returncode != 0:
            self.skipTest("the first commit is not available")
        tree = self.tmp.name + "/old"
        os.makedirs(tree)
        for d in ("src", "user", "assets", "root"):
            shutil.copytree(os.path.join(_path.ROOT, d), tree + "/" + d)
        with open(tree + "/install.sh", "w") as f:
            f.write(old.stdout)
        env = dict(os.environ, HOME=self.home, PATH=self.stub + ":" + os.environ["PATH"], ROOT_PREFIX=self.prefix,
                   PROC_SWAPS=self.swaps, DRM_DIR=self.drm, SUDO_UID="4242")
        env.pop("XDG_CONFIG_HOME", None)
        env.pop("XDG_DATA_HOME", None)

        def run(*a):
            return subprocess.run(["bash", tree + "/install.sh"] + list(a), env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(run("--user").returncode, 0)
        self.pyc()
        run("--user", "uninstall")                                  # may name a desktop file it did not write: the exit code is not the point
        self.assertTrue(os.path.isdir(self.home + "/.local/lib/norn/__pycache__"))      # the trap
        setup = os.path.join(_path.ROOT, "packaging", "norn-setup")
        r = subprocess.run(["bash", setup, "--user"], env=dict(env, ROOT_PREFIX=self.prefix, NORN_SHARE=self.tmp.name + "/none"),
                           capture_output=True, text=True, timeout=60)
        self.assertNotIn("still present", r.stderr)

    def test_uninstall_keeps_a_passthrough_while_steam_names_norn_run(self):
        self.assertEqual(self.sh("--user").returncode, 0)
        cfg = self.home + "/.local/share/Steam/userdata/1/config/localconfig.vdf"
        os.makedirs(os.path.dirname(cfg))
        with open(cfg, "w") as f:
            f.write('"LaunchOptions" "/x/norn-run %command%"\n')
        self.assertEqual(self.sh("--user", "uninstall").returncode, 0)
        stub = self.home + "/.local/bin/norn-run"
        with open(stub) as f:
            self.assertEqual(f.read(), '#!/bin/sh\n# norn-managed-file\nexec "$@"\n')
        self.assertEqual(subprocess.run([stub, "echo", "a b"], capture_output=True, text=True).stdout, "a b\n")

    def test_uninstall_looks_in_every_steam_folder_and_never_loses_norn_run(self):
        stub = self.home + "/.local/bin/norn-run"
        passthrough = '#!/bin/sh\n# norn-managed-file\nexec "$@"\n'
        flat = "/.var/app/com.valvesoftware.Steam"
        for root, name in (("/.steam/steam", "localconfig.vdf"), (flat + "/.local/share/Steam", "localconfig.vdf"),
                           (flat + "/.steam/steam", "shortcuts.vdf"), ("/.steam/steam", "shortcuts.vdf")):
            cfg = self.home + root + "/userdata/1/config/" + name
            os.makedirs(os.path.dirname(cfg), exist_ok=True)
            with open(cfg, "w") as f:
                f.write("x/norn-run %command%")
            self.assertEqual(self.sh("--user").returncode, 0)
            self.assertEqual(self.sh("--user", "uninstall").returncode, 0)
            with open(stub) as f:
                self.assertEqual(f.read(), passthrough, root + name)
            os.unlink(cfg)
        with open(cfg, "w") as f:
            f.write("norn-run")
        self.assertEqual(self.sh("--user").returncode, 0)
        os.mkdir(stub + ".new")                             # the pass-through cannot be written
        r = self.sh("--user", "uninstall")
        self.assertNotEqual(r.returncode, 0)
        with open(stub) as f:
            self.assertIn("norn_launch.py", f.read())       # the old one, which falls back to the command
        self.assertEqual(subprocess.run([stub, "echo", "ok"], capture_output=True, text=True).stdout, "ok\n")

    def test_icons_desktop_file_rename_and_upgrade(self):
        d = self.home + "/.local/share"
        old = d + "/applications/norn-gui.desktop"
        os.makedirs(os.path.dirname(old))
        with open(old, "w") as f:
            f.write("[Desktop Entry]\nName=Norn\n# norn-managed-file\n")
        r = self.sh("--user")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(old))                                       # our old file is gone
        with open(d + "/applications/io.github.marthofdoom.norn.desktop") as f:
            t = f.read()
        self.assertIn("Icon=io.github.marthofdoom.norn\n", t)
        self.assertIn("Exec=%s/.local/bin/norn-gui" % self.home, t)
        for n in ("io.github.marthofdoom.norn", "io.github.marthofdoom.norn-tray-dark", "io.github.marthofdoom.norn-tray-light"):
            p = "%s/icons/hicolor/scalable/apps/%s.svg" % (d, n)
            with open(p) as f:
                self.assertIn("norn-managed-file", f.read())
        self.assertTrue(os.path.exists(self.home + "/.local/lib/norn/norn_ui.py"))
        self.assertTrue(os.path.exists(self.home + "/.local/lib/norn/norn_cache.py"))
        self.assertEqual(self.sh("--user").returncode, 0)                           # rerun
        self.assertEqual(self.sh("--user", "uninstall").returncode, 0)
        left = [os.path.join(a, b) for a, _, fs in os.walk(self.home) for b in fs]
        self.assertEqual(left, [])

    def test_a_foreign_old_desktop_file_and_autostart_file_are_left_alone(self):
        old = self.home + "/.local/share/applications/norn-gui.desktop"
        auto = self.home + "/.config/autostart/io.github.marthofdoom.norn.desktop"
        for p in (old, auto):
            os.makedirs(os.path.dirname(p))
            with open(p, "w") as f:
                f.write("mine\n")
        self.assertEqual(self.sh("--user").returncode, 0)
        self.assertEqual(self.sh("--user", "uninstall").returncode, 0)
        for p in (old, auto):
            with open(p) as f:
                self.assertEqual(f.read(), "mine\n")

    def test_our_autostart_file_goes_on_uninstall(self):
        auto = self.home + "/.config/autostart/io.github.marthofdoom.norn.desktop"
        os.makedirs(os.path.dirname(auto))
        with open(auto, "w") as f:
            f.write("[Desktop Entry]\n# norn-managed-file\n")
        self.assertEqual(self.sh("--user", "uninstall").returncode, 0)
        self.assertFalse(os.path.exists(auto))

    def test_failed_install_step_is_reported(self):
        self.stub_script("systemctl", 'case "$2" in daemon-reload) exit 1;; esac')
        r = self.sh("--user")
        self.assertEqual(r.returncode, 1)
        self.assertIn("daemon-reload", r.stderr)
        self.assertNotIn("per-user part installed", r.stdout)


if __name__ == "__main__":
    unittest.main()
