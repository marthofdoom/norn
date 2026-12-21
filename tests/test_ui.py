"""Window settings without Qt: the first-close hint file, the autostart entry and the icon files."""
import os
import tempfile
import unittest

import _path
import norn_ui

ASSETS = os.path.join(_path.ROOT, "assets")


class Ui(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = {k: os.environ.get(k) for k in ("XDG_CONFIG_HOME", "NORN_UI", "XDG_RUNTIME_DIR")}
        os.environ["XDG_CONFIG_HOME"] = self.tmp.name + "/cfg"
        os.environ["NORN_UI"] = self.tmp.name + "/cfg/norn/ui.json"
        os.environ["XDG_RUNTIME_DIR"] = self.tmp.name + "/run"

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_ui_json_round_trip_and_garbage(self):
        self.assertEqual(norn_ui.load_ui(), {})
        norn_ui.save_ui({"tray_hint_shown": True})
        self.assertEqual(norn_ui.load_ui(), {"tray_hint_shown": True})
        with open(norn_ui.ui_path(), "w") as f:
            f.write("[1, 2")
        self.assertEqual(norn_ui.load_ui(), {})

    def test_autostart_on_off_and_the_marker(self):
        p = norn_ui.autostart_path()
        self.assertEqual(p, self.tmp.name + "/cfg/autostart/io.github.marthofdoom.norn.desktop")
        self.assertEqual(norn_ui.autostart_state(), "off")
        self.assertEqual(norn_ui.set_autostart(True, "/opt/x y/norn-gui.py"), "")
        self.assertEqual(norn_ui.autostart_state(), "on")
        with open(p) as f:
            t = f.read()
        self.assertIn("norn-managed-file", t)
        self.assertIn("--tray", t)
        self.assertIn("Icon=io.github.marthofdoom.norn\n", t)
        self.assertEqual(norn_ui.set_autostart(True, "/x"), "")            # again: fine
        self.assertEqual(norn_ui.set_autostart(False, "/x"), "")
        self.assertFalse(os.path.exists(p))
        self.assertEqual(norn_ui.set_autostart(False, "/x"), "")            # nothing there: fine

    def test_autostart_file_content_is_exact(self):
        norn_ui.launcher_command, was = lambda script: ["/usr/bin/python3", script], norn_ui.launcher_command   # not the host's wrapper
        try:
            self.assertEqual(norn_ui.set_autostart(True, "/opt/x y/norn-gui.py"), "")
        finally:
            norn_ui.launcher_command = was
        with open(norn_ui.autostart_path()) as f:
            self.assertEqual(f.read(), "[Desktop Entry]\nType=Application\nName=Norn\nComment=Norn in the tray\n"
                             "Exec=/usr/bin/python3 \"/opt/x y/norn-gui.py\" --tray\nIcon=io.github.marthofdoom.norn\nTerminal=false\n"
                             "StartupNotify=false\nX-GNOME-Autostart-enabled=true\nX-KDE-autostart-after=panel\n# norn-managed-file\n")

    def test_an_old_entry_of_ours_is_rewritten_a_current_or_foreign_one_is_not(self):
        p = norn_ui.autostart_path()
        os.makedirs(os.path.dirname(p))
        old = ("[Desktop Entry]\nType=Application\nName=Norn\nComment=Norn in the tray\nExec=/x --tray\n"
               "Icon=io.github.marthofdoom.norn\nTerminal=false\nX-GNOME-Autostart-enabled=true\n# norn-managed-file\n")
        with open(p, "w") as f:
            f.write(old)
        self.assertTrue(norn_ui.refresh_autostart("/x"))
        with open(p) as f:
            t = f.read()
        for line in norn_ui.AUTOSTART_LINES:
            self.assertIn(line + "\n", t)
        self.assertFalse(norn_ui.refresh_autostart("/x"))                   # current: nothing to do
        with open(p, "w") as f:
            f.write("[Desktop Entry]\nName=mine\n")
        self.assertFalse(norn_ui.refresh_autostart("/x"))                   # foreign: untouched
        with open(p) as f:
            self.assertEqual(f.read(), "[Desktop Entry]\nName=mine\n")
        os.unlink(p)
        self.assertFalse(norn_ui.refresh_autostart("/x"))                   # none: not created

    def test_an_entry_the_user_turned_off_stays_off_until_the_window_turns_it_on(self):
        p = norn_ui.autostart_path()
        os.makedirs(os.path.dirname(p))
        for line in ("X-GNOME-Autostart-enabled=false", "Hidden=true"):
            text = ("[Desktop Entry]\nType=Application\nName=Norn\nExec=/x --tray\n%s\n# norn-managed-file\n" % line)
            with open(p, "w") as f:
                f.write(text)
            self.assertEqual(norn_ui.autostart_state(), "off", line)
            self.assertFalse(norn_ui.refresh_autostart("/x"))                   # not rewritten at startup
            with open(p) as f:
                self.assertEqual(f.read(), text)
            self.assertEqual(norn_ui.set_autostart(True, "/x"), "")             # the window's switch rewrites it
            self.assertEqual(norn_ui.autostart_state(), "on")
            with open(p) as f:
                self.assertIn("X-GNOME-Autostart-enabled=true\n", f.read())

    def test_a_file_that_is_not_ours_is_never_touched(self):
        p = norn_ui.autostart_path()
        os.makedirs(os.path.dirname(p))
        with open(p, "w") as f:
            f.write("[Desktop Entry]\nName=mine\n")
        self.assertEqual(norn_ui.autostart_state(), "foreign")
        for on in (True, False):
            self.assertIn("left alone", norn_ui.set_autostart(on, "/x"))
        with open(p) as f:
            self.assertEqual(f.read(), "[Desktop Entry]\nName=mine\n")
        os.unlink(p)
        os.symlink("/etc/hostname", p)                                      # a symlink is never followed or removed
        self.assertEqual(norn_ui.autostart_state(), "foreign")
        self.assertIn("left alone", norn_ui.set_autostart(False, "/x"))
        self.assertTrue(os.path.islink(p))

    def test_exec_line_is_quoted(self):
        self.assertEqual(norn_ui.quote_arg("/a/b"), "/a/b")
        self.assertEqual(norn_ui.quote_arg("/a b/c"), '"/a b/c"')
        self.assertEqual(norn_ui.quote_arg('/a"$b'), '"/a\\"\\$b"')

    def test_tray_mark_follows_the_panel_brightness(self):
        self.assertEqual(norn_ui.tray_icon_name(220), "io.github.marthofdoom.norn-tray-light")     # light text, dark panel
        self.assertEqual(norn_ui.tray_icon_name(30), "io.github.marthofdoom.norn-tray-dark")

    def test_socket_is_in_a_private_directory(self):
        p = norn_ui.socket_path()
        self.assertEqual(p, self.tmp.name + "/run/norn/gui.sock")
        self.assertEqual(os.stat(os.path.dirname(p)).st_mode & 0o777, 0o700)

    def test_icon_files_are_marked_and_found_next_to_a_checkout(self):
        names = ("io.github.marthofdoom.norn", "io.github.marthofdoom.norn-tray-dark", "io.github.marthofdoom.norn-tray-light")
        for n in names:
            with open(os.path.join(ASSETS, n + ".svg")) as f:
                t = f.read()
            self.assertIn("norn-managed-file", t, n)
            self.assertIn("GPL-3.0-or-later", t, n)
            self.assertTrue(t.lstrip().startswith("<!--") or t.lstrip().startswith("<?xml"), n)
            self.assertTrue(any(os.path.isfile(c) for c in norn_ui.icon_files(n, os.path.join(_path.ROOT, "src", "norn-gui.py"))), n)

    def test_desktop_file_uses_the_app_id_icon(self):
        with open(os.path.join(_path.ROOT, "user", "io.github.marthofdoom.norn.desktop")) as f:
            t = f.read()
        self.assertIn("Icon=io.github.marthofdoom.norn\n", t)
        self.assertIn("norn-managed-file", t)
        self.assertFalse(os.path.exists(os.path.join(_path.ROOT, "user", "norn-gui.desktop")))


if __name__ == "__main__":
    unittest.main()
