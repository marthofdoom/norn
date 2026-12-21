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
        for f in ("usr/local/sbin/norn", "etc/systemd/system/norn@.service", "etc/gamemode.ini"):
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
        r = self.sh("--user", "uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        left = [os.path.join(d, f) for d, _, fs in os.walk(self.home) for f in fs]
        self.assertEqual(left, [])

    def test_failed_install_step_is_reported(self):
        self.stub_script("systemctl", 'case "$2" in daemon-reload) exit 1;; esac')
        r = self.sh("--user")
        self.assertEqual(r.returncode, 1)
        self.assertIn("daemon-reload", r.stderr)
        self.assertNotIn("per-user part installed", r.stdout)


if __name__ == "__main__":
    unittest.main()
