"""The window in Flatpak mode (PyQt6, offscreen) against a fake watcher service and a fake Background portal on a PRIVATE
session bus: data arrives through the service, nothing is read from the host, the missing-background message, the executable
chooser keeps only the file name, autostart goes through the portal. Skipped without PyQt6 or the bus tools."""
import json
import os
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import _path
import norn_data
import norn_ui
import privbus
from test_gui import HAVE_QT, Fixture, FakeControl, pump, wait_until

if HAVE_QT:
    from PyQt6.QtWidgets import QFileDialog, QPushButton

BUS = None


def setUpModule():
    global BUS
    if HAVE_QT and privbus.HAVE:
        BUS = privbus.PrivateBus()
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = BUS.address        # Qt's session bus connection is made on first use


def tearDownModule():
    if BUS:
        BUS.close()


class Detection(unittest.TestCase):
    def test_flatpak_is_the_info_file_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as t:
            os.environ["NORN_FLATPAK_INFO"] = t + "/.flatpak-info"
            try:
                self.assertFalse(norn_ui.in_flatpak())
                open(t + "/.flatpak-info", "w").close()
                self.assertTrue(norn_ui.in_flatpak())
                os.environ["XDG_CONFIG_HOME"] = t + "/cfg"
                os.environ.pop("NORN_UI", None)
                self.assertEqual(norn_ui.ui_path(), t + "/cfg/norn/ui.json")           # the sandbox's own config directory
                self.assertEqual(norn_ui.autostart_state({"autostart": True}), "on")
                self.assertEqual(norn_ui.autostart_state({}), "off")
            finally:
                del os.environ["NORN_FLATPAK_INFO"]
                os.environ.pop("XDG_CONFIG_HOME", None)


@unittest.skipUnless(HAVE_QT and privbus.HAVE, "PyQt6 or the bus tools are missing")
class FlatpakWindow(Fixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        t = self.tmp.name
        self.ui = t + "/ui.json"
        os.environ["NORN_UI"] = self.ui
        self.env = dict(NORN_CONFIG=t + "/companions.json", NORN_CACHE_CONFIG=t + "/cache.json", NORN_CACHE_DIR=t + "/cache",
                        NORN_HEALTH=t + "/h.json")
        os.environ["NORN_CONFIG"] = self.env["NORN_CONFIG"]
        self.watch = None
        self.wins = []

    def tearDown(self):
        for w in self.wins:
            w.quit_app = lambda: None
            w.close()
        if self.watch:
            self.watch.terminate()
            self.watch.wait(5)
            self.watch.stdout.close()
            self.watch.stderr.close()
            BUS.procs.remove(self.watch)
        os.environ.pop("NORN_UI", None)
        super().tearDown()

    def start_watcher(self, **extra):
        self.watch = BUS.spawn("fake_watch.py", **dict(self.env, **extra))

    def win(self, **kw):
        w = self.gui.Win(None, None, FakeControl(error=None), tray=False, flatpak=True,
                         data=norn_data.WatchData(BUS.conn), **kw)
        self.wins.append(w)
        w.single = None
        return w

    def test_data_arrives_through_the_service_and_edits_go_back_through_it(self):
        self.start_watcher()
        w = self.win()
        w.show()
        self.assertTrue(wait_until(lambda: w.active.topLevelItemCount() == 1), "no rows")
        self.assertEqual(w.active.topLevelItem(0).text(0), "Example Game")
        self.assertIn("performance", w.status.text())
        self.assertTrue(w.flatpak and not w.missing)
        # health rows come from the service; the "intentional" tick is not offered in the sandbox
        self.assertTrue(wait_until(lambda: w.health.topLevelItemCount() == 1))
        self.assertIsNone(w.health.topLevelItem(0).data(4, self.gui.Qt.ItemDataRole.CheckStateRole))
        # a companion typed in the window is saved by the service, on the host side
        w.entry.setText("/opt/x/tool")
        w.on_typed()
        with open(self.env["NORN_CONFIG"]) as f:
            self.assertEqual(json.load(f)["companions"], [{"name": "/opt/x/tool", "match": "/opt/x/tool", "enabled": True}])
        self.assertTrue(wait_until(lambda: w.list.topLevelItemCount() == 1))
        w.list.topLevelItem(0).setCheckState(0, self.gui.Qt.CheckState.Unchecked)
        with open(self.env["NORN_CONFIG"]) as f:
            self.assertFalse(json.load(f)["companions"][0]["enabled"])
        # an interpreter is refused before it leaves the window, and a refusal by the service is shown
        w.add_companion("py", "python3")
        self.assertIn("runs other programs", w.note.text())
        w.data.set_companions = lambda items: (_ for _ in ()).throw(norn_data.DataError("invalid", "service says no"))
        w.add_companion("b", "b")
        self.assertIn("service says no", w.note.text())

    def test_the_picker_lists_what_the_service_sees(self):
        self.start_watcher()
        w = self.win()
        seen = []
        orig = self.gui.PickerDialog.exec
        self.gui.PickerDialog.exec = lambda dlg: (seen.append([dlg.view.topLevelItem(i).text(1) for i in range(dlg.view.topLevelItemCount())]), 0)[1]
        try:
            w.on_pick()
        finally:
            self.gui.PickerDialog.exec = orig
        self.assertEqual(seen, [["/opt/simhub/SimHub"]])

    def test_cache_tab_settings_and_forget_go_through_the_service(self):
        self.start_watcher()
        w = self.win()
        w.tabs.setCurrentIndex(2)
        w.show()
        self.assertTrue(wait_until(lambda: w.cache_data is not None))
        w.cache_cb.setChecked(False)
        w.on_cache_setting()
        with open(self.env["NORN_CACHE_CONFIG"]) as f:
            self.assertFalse(json.load(f)["enabled"])
        self.assertEqual(w.cache_note, "")

    def test_without_the_watcher_the_window_says_so_and_changes_nothing(self):
        w = self.win()
        w.tabs.setCurrentIndex(2)
        w.show()
        self.assertTrue(wait_until(lambda: w.missing), "never noticed")
        self.assertIn("background part is missing", w.status.text())
        self.assertIn(".deb", w.status.text())
        self.assertFalse(w.entry.isEnabled())
        self.assertFalse(any(b.isEnabled() for b in w.findChildren(QPushButton) if b.text() in ("Add", "Remove selected", "Choose executable...")))
        self.assertTrue(wait_until(lambda: w.health.topLevelItemCount() == 1))
        self.assertIn("background part is missing", w.health.topLevelItem(0).text(3))
        self.assertTrue(wait_until(lambda: w.cache_data is not None))
        self.assertIn("background part is missing", w.cache_msg.text())
        self.assertFalse(w.cache_cb.isEnabled())
        # editing is refused with the same words, and no file appears
        w.add_companion("a", "a")
        self.assertIn("background part is missing", w.note.text())
        self.assertFalse(os.path.exists(self.env["NORN_CONFIG"]))
        # and it recovers by itself when the watcher appears
        self.start_watcher()
        self.assertTrue(wait_until(lambda: not w.missing and w.entry.isEnabled(), 6000))

    def host_list(self, names):
        with open(self.env["NORN_CONFIG"], "w") as f:
            json.dump({"companions": [{"name": n, "match": n, "enabled": True} for n in names]}, f)

    def test_a_slow_first_answer_never_lets_the_window_overwrite_the_host_list(self):
        self.host_list(["Existing"])
        self.start_watcher(FAKE_GAMES_DELAY="2")
        w = self.win()
        w.show()
        self.assertEqual(w.cstat, "pending")
        self.assertFalse(w.entry.isEnabled())
        w.add_companion("New", "New")                                   # refused: its save would replace the host's list
        self.assertIn("has not arrived", w.note.text())
        w.persist()
        with open(self.env["NORN_CONFIG"]) as f:
            self.assertEqual([c["match"] for c in json.load(f)["companions"]], ["Existing"])
        self.assertTrue(wait_until(lambda: w.cstat == "ok", 8000), "the list never arrived")
        self.assertEqual([c["match"] for c in w.comps], ["Existing"])
        self.assertTrue(w.entry.isEnabled())
        w.add_companion("New", "New")
        with open(self.env["NORN_CONFIG"]) as f:
            self.assertEqual([c["match"] for c in json.load(f)["companions"]], ["Existing", "New"])

    def test_a_failing_first_answer_keeps_editing_off_until_one_succeeds(self):
        self.host_list(["Existing"])
        self.start_watcher(FAKE_GAMES_FAIL_FIRST="1")
        w = self.win()
        w.show()
        self.assertTrue(wait_until(lambda: "Could not read status" in w.status.text(), 6000), w.status.text())
        self.assertEqual(w.cstat, "pending")
        w.add_companion("New", "New")
        with open(self.env["NORN_CONFIG"]) as f:
            self.assertEqual([c["match"] for c in json.load(f)["companions"]], ["Existing"])
        w.refresh()
        self.assertTrue(wait_until(lambda: w.cstat == "ok", 6000))
        self.assertEqual([c["match"] for c in w.comps], ["Existing"])

    def test_no_file_on_the_host_is_a_good_answer_too(self):
        self.start_watcher()
        w = self.win()
        w.show()
        self.assertTrue(wait_until(lambda: w.cstat == "missing", 6000), w.cstat)
        self.assertTrue(w.entry.isEnabled())
        w.add_companion("First", "First")
        with open(self.env["NORN_CONFIG"]) as f:
            self.assertEqual([c["match"] for c in json.load(f)["companions"]], ["First"])

    def test_choose_executable_uses_only_the_file_name(self):
        self.start_watcher()
        w = self.win()
        w.show()
        self.assertTrue(wait_until(lambda: w.cstat != "pending", 6000))
        orig = QFileDialog.getOpenFileName
        QFileDialog.getOpenFileName = staticmethod(lambda *a, **k: ("/run/user/1000/doc/3f2a9c/SimTool", ""))
        try:
            w.on_file()
        finally:
            QFileDialog.getOpenFileName = orig
        with open(self.env["NORN_CONFIG"]) as f:
            self.assertEqual(json.load(f)["companions"], [{"name": "SimTool", "match": "SimTool", "enabled": True}])

    def portal(self, code="0", autostart=""):
        log = self.tmp.name + "/portal.log"
        p = BUS.spawn("fake_portal.py", PORTAL_LOG=log, PORTAL_CODE=code, PORTAL_AUTOSTART=autostart)
        self.addCleanup(lambda: (p.terminate(), p.wait(5), p.stdout.close(), p.stderr.close(), BUS.procs.remove(p)))
        return log

    def test_autostart_goes_through_the_background_portal(self):
        self.start_watcher()
        log = self.portal("0")
        w = self.win()
        self.assertFalse(w.autostart_cb.isChecked())
        w.autostart_cb.setChecked(True)
        w.on_autostart(True)
        self.assertTrue(wait_until(lambda: w.autostart_cb.isEnabled() and w.autostart_cb.isChecked()), "no answer")
        with open(log) as f:
            call = json.loads(f.readline())
        self.assertEqual(call["options"]["autostart"], True)
        self.assertEqual(call["options"]["commandline"], ["norn", "--tray"])
        with open(self.ui) as f:
            self.assertTrue(json.load(f)["autostart"])                  # remembered: the sandbox cannot see the file
        # switching off asks again
        w.on_autostart(False)
        self.assertTrue(wait_until(lambda: not w.autostart_cb.isChecked() and w.autostart_cb.isEnabled()))
        with open(log) as f:
            self.assertEqual([json.loads(l)["options"]["autostart"] for l in f], [True, False])

    def test_a_refused_autostart_is_said_and_not_remembered(self):
        self.start_watcher()
        self.portal("1")
        w = self.win()
        w.on_autostart(True)
        self.assertTrue(wait_until(lambda: "declined" in w.note.text()))
        self.assertFalse(w.autostart_cb.isChecked())
        self.assertFalse(os.path.exists(self.ui))

    def test_an_answer_with_autostart_false_is_a_refusal(self):
        self.start_watcher()
        self.portal("0", autostart="0")
        w = self.win()
        w.on_autostart(True)
        self.assertTrue(wait_until(lambda: "refused" in w.note.text()), w.note.text())
        self.assertFalse(w.autostart_cb.isChecked())
        self.assertFalse(os.path.exists(self.ui))


if __name__ == "__main__":
    unittest.main()
