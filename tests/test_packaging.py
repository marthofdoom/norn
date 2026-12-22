"""The packaging files agree with each other: one version everywhere, units point at programs the package installs, the
metainfo and desktop file validate where the tools exist, the Flatpak asks for what it should and nothing more."""
import os
import re
import shutil
import subprocess
import unittest

import _path
from norn_version import VERSION

R = _path.ROOT


def read(*p):
    with open(os.path.join(R, *p)) as f:
        return f.read()


class Versions(unittest.TestCase):
    def test_one_version_everywhere(self):
        self.assertRegex(VERSION, r"^\d+\.\d+\.\d+$")
        self.assertTrue(read("packaging/debian/changelog").startswith("norn (%s-1) " % VERSION))
        self.assertRegex(read("packaging/io.github.marthofdoom.norn.metainfo.xml"), r'<release version="%s"' % re.escape(VERSION))
        self.assertIn("tag: v%s" % VERSION, read("packaging/flatpak/io.github.marthofdoom.norn.yml"))
        self.assertIn("## %s" % VERSION, read("CHANGELOG.md"))
        pages = [n for n in os.listdir(os.path.join(R, "packaging/debian")) if n.endswith(".1")]
        self.assertEqual(sorted(read("packaging/debian/norn.manpages").split()), sorted("debian/" + n for n in pages))
        for n in pages:
            self.assertIn('"norn %s"' % VERSION, read("packaging/debian", n), n)
        debs = set(re.findall(r"norn_([0-9.]+)-1_all\.deb", read("README.md")))      # one, older after a Deck-only release
        self.assertEqual(len(debs), 1)
        self.assertLessEqual([int(n) for n in debs.pop().split(".")], [int(n) for n in VERSION.split(".")])


class Debian(unittest.TestCase):
    def test_rules_install_what_the_units_run(self):
        rules = read("packaging/debian/rules")
        units = {"root/norn@.service": "/usr/libexec/norn/norn", "root/norn-control.service": "/usr/libexec/norn/norn-control",
                 "user/norn-watch.service": "/usr/libexec/norn/norn-watch.py"}
        for src, target in units.items():
            self.assertIn(target, rules, src)
            self.assertIn("ExecStart=", read(src))
        for prog in ("root/norn", "root/norn-control", "src/norn-gui.py", "src/norn-watch.py"):
            self.assertIn(prog, rules)
        self.assertIn("override_dh_installsystemd:", rules)               # nothing is enabled by installing
        self.assertIn("override_dh_installsystemduser:", rules)

    def test_control_file(self):
        c = read("packaging/debian/control")
        self.assertIn("Architecture: all", c)
        self.assertIn("debhelper-compat (= 13)", c)
        for dep in ("python3-pyqt6", "python3-dbus", "python3-gi", "polkitd"):
            self.assertIn(dep, c)
        self.assertEqual(read("packaging/debian/source/format").strip(), "3.0 (quilt)")

    def test_both_install_methods_offer_the_same_commands(self):
        rules, installsh = read("packaging/debian/rules"), read("install.sh")
        for cmd, prog in (("norn-options", "norn_steamopts.py"),):
            self.assertIn("$(D)/usr/bin/%s\n" % cmd, rules)
            self.assertIn("/usr/libexec/norn/%s " % prog, rules)
            self.assertIn('"$bin/%s"' % cmd, installsh)
            self.assertIn("debian/%s.1\n" % cmd, read("packaging/debian/norn.manpages"))

    def test_the_package_ships_no_file_that_launch_options_name(self):
        rules = read("packaging/debian/rules")
        self.assertNotIn("norn-run", rules)                             # norn-setup --user writes it, per user
        self.assertIn("src/norn_*.py $(LIBEXEC)/", rules)
        self.assertIn("/usr/libexec/$APP_ID", read("packaging/norn-setup"))
        for f in ("norn.postinst", "norn.prerm", "norn.postrm"):
            self.assertNotRegex(read("packaging/debian/" + f), r"norn-run|\$HOME|/home/", f)

    def test_maintainer_scripts_never_restart_dbus(self):
        for f in ("norn.postinst", "norn.prerm", "norn.postrm"):
            t = read("packaging/debian/" + f)
            self.assertNotRegex(t, r"restart[^\n]*dbus|dbus[^\n]*restart", f)
            subprocess.run(["sh", "-n", os.path.join(R, "packaging/debian", f)], check=True)

    def test_prerm_undoes_only_on_remove_and_upgrades_reload_units_first(self):
        t = read("packaging/debian/norn.prerm")
        self.assertRegex(t, r"\n    remove\)")
        body = t.split("case", 1)[1]                                   # past the comment
        self.assertNotIn("deconfigure", body)
        self.assertNotIn("upgrade", body)
        post = read("packaging/debian/norn.postinst")
        self.assertLess(post.index("daemon-reload"), post.index("try-restart"))
        self.assertIn("systemctl --user restart norn-watch", post)
        self.assertIn("daemon-reload", read("packaging/debian/norn.postrm"))
        self.assertIn("norn-setup --user --undo", read("packaging/debian/norn.prerm"))
        self.assertIn("install.sh", read("packaging/debian/norn.postrm"))

    def test_maintainer_email_is_the_noreply_address(self):
        for f in ("control", "changelog"):
            emails = set(re.findall(r"<([^>]+@[^>]+)>", read("packaging/debian/" + f)))
            self.assertEqual(emails, {"42224588+marthofdoom@users.noreply.github.com"}, f)


class Flatpak(unittest.TestCase):
    def test_permissions_are_the_short_list(self):
        t = read("packaging/flatpak/io.github.marthofdoom.norn.yml")
        args = re.findall(r"^  - (--\S+)", t, re.M)
        self.assertEqual(sorted(args), sorted([
            "--socket=wayland", "--socket=fallback-x11", "--share=ipc",
            "--talk-name=org.kde.StatusNotifierWatcher", "--talk-name=org.freedesktop.Notifications",
            "--system-talk-name=io.github.marthofdoom.norn.Control"]))
        self.assertNotIn("--filesystem", t)
        self.assertNotIn("--device", t)
        self.assertIn("app-id: io.github.marthofdoom.norn", t)

    def test_everything_reachable_from_the_window_is_installed(self):
        t = read("packaging/flatpak/io.github.marthofdoom.norn.yml")
        todo, seen = ["norn-gui"], set()
        while todo:
            name = todo.pop()
            self.assertIn("src/%s.py" % name, t)
            for a, b in re.findall(r"^\s*(?:import (norn_\w+)|from (norn_\w+) import)", read("src/%s.py" % name), re.M):
                if (a or b) not in seen:
                    seen.add(a or b)
                    todo.append(a or b)

    def test_every_module_the_window_imports_is_installed(self):
        t = read("packaging/flatpak/io.github.marthofdoom.norn.yml")
        mods = set(re.findall(r"^import (norn_\w+)|^from (norn_\w+) import", read("src/norn-gui.py"), re.M))
        names = {a or b for a, b in mods}
        for n in names:
            self.assertIn("src/%s.py" % n, t, n)
        for n in list(names):                                   # and what those import
            for m in re.findall(r"^import (norn_\w+)|^from (norn_\w+) import", read("src/%s.py" % n), re.M):
                self.assertIn("src/%s.py" % (m[0] or m[1]), t, n)


class Validators(unittest.TestCase):
    @unittest.skipUnless(shutil.which("appstreamcli"), "appstreamcli missing")
    def test_metainfo(self):
        r = subprocess.run(["appstreamcli", "validate", "--no-net", os.path.join(R, "packaging/io.github.marthofdoom.norn.metainfo.xml")],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    @unittest.skipUnless(shutil.which("desktop-file-validate"), "desktop-file-validate missing")
    def test_desktop_files(self):
        for f in ("user/io.github.marthofdoom.norn.desktop", "packaging/debian/io.github.marthofdoom.norn.desktop"):
            r = subprocess.run(["desktop-file-validate", os.path.join(R, f)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, f + r.stdout + r.stderr)
            self.assertEqual(r.stdout.strip(), "", f)


@unittest.skipUnless(os.environ.get("NORN_DEB"), "set NORN_DEB to a built package (packaging/build-deb.sh does)")
class BuiltDeb(unittest.TestCase):
    """The built package against the tree: the root programs keep -I, every program is the tree's file but for its first line."""

    @classmethod
    def setUpClass(cls):
        import tempfile
        cls.tmp = tempfile.TemporaryDirectory()
        subprocess.run(["dpkg-deb", "-x", os.environ["NORN_DEB"], cls.tmp.name], check=True)
        cls.lib = cls.tmp.name + "/usr/libexec/norn"

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def first(self, name):
        with open(os.path.join(self.lib, name)) as f:
            return f.readline().strip()

    def test_the_root_programs_keep_the_isolated_flag(self):
        for n in ("norn", "norn-control"):
            self.assertEqual(self.first(n), "#!/usr/bin/python3 -I", n)
        for n in ("norn-gui.py", "norn-watch.py"):
            self.assertRegex(self.first(n), r"^#! ?/usr/bin/python3$", n)

    def test_norn_run_from_the_package_and_after_its_removal(self):
        import tempfile
        with tempfile.TemporaryDirectory() as t:
            root = t + "/root"
            subprocess.run(["dpkg-deb", "-x", os.environ["NORN_DEB"], root], check=True)
            stubs = t + "/stubs"
            os.makedirs(stubs)
            with open(stubs + "/systemctl", "w") as f:
                f.write("#!/bin/sh\n")
            os.chmod(stubs + "/systemctl", 0o755)
            env = dict(os.environ, HOME=t + "/home", ROOT_PREFIX=root, NORN_SHARE=root + "/usr/share/norn",
                       PATH=stubs + ":" + os.environ["PATH"], XDG_CONFIG_HOME=t + "/home/.config",
                       XDG_CACHE_HOME=t + "/cache")
            r = subprocess.run([root + "/usr/bin/norn-setup", "--user"], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            game = [t + "/home/.local/bin/norn-run", "sh", "-c", 'echo "${NORN_RUN_ACTIVE:-no}"']
            r = subprocess.run(["sh", "-n", root + "/usr/bin/norn-options"])
            self.assertEqual(r.returncode, 0)
            self.assertTrue(os.access(root + "/usr/bin/norn-options", os.X_OK))
            self.assertTrue(os.path.exists(root + "/usr/share/man/man1/norn-options.1.gz"))
            run = lambda: subprocess.run(game, env=env, capture_output=True, text=True, timeout=30).stdout
            self.assertEqual(run(), "1\n")
            shutil.rmtree(root)
            self.assertEqual(run(), "no\n")

    def test_every_program_is_the_trees_file_but_for_the_first_line(self):
        pairs = [("root/norn", "norn"), ("root/norn-control", "norn-control")] + \
                [("src/" + f, f) for f in os.listdir(os.path.join(R, "src")) if f.endswith(".py")]
        for src, name in pairs:
            with open(os.path.join(R, src)) as a, open(os.path.join(self.lib, name)) as b:
                self.assertEqual(a.read().split("\n", 1)[1], b.read().split("\n", 1)[1], name)
        self.assertEqual(sorted(os.listdir(self.lib)), sorted(n for _s, n in pairs) + ["__pycache__"] if
                         os.path.isdir(self.lib + "/__pycache__") else sorted(n for _s, n in pairs))


if __name__ == "__main__":
    unittest.main()
