"""Window behaviour that needs PyQt6 (skipped without it). Run with QT_QPA_PLATFORM=offscreen."""
import importlib.util
import os
import tempfile
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import _path
import norn_common as gp

try:
    from PyQt6.QtCore import QEventLoop, QTimer
    from PyQt6.QtWidgets import QApplication
    HAVE_QT = True
except ImportError:
    HAVE_QT = False


def pump(ms):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


class Fake:
    delay = 0

    def __init__(self, delay=0):
        self.delay = delay

    def collect(self):
        time.sleep(self.delay)
        comps, st = gp.load()
        return {"comps": comps, "cstat": st, "gm": None, "gm_clients": 0, "governor": None, "svc_root": None,
                "svc_user": None, "slice_ram": None, "slice_vram": None, "protect": None, "running": set(), "rows": []}


class FakeHealth:
    def collect(self):
        return [{"id": "ntsync", "item": "NT synchronisation", "status": "Attention", "found": "missing",
                 "todo": "load it", "marked": False},
                {"id": "gov", "item": "CPU governor", "status": "Info", "found": "performance", "todo": "",
                 "marked": False}]


def fake_scan(*specs):
    out = {}
    for i, (comm, exe) in enumerate(specs, 100):
        p = gp.Proc()
        p.pid, p.ppid, p.start, p.comm, p.argv, p.exe, p.nice, p.rss = i, 1, 1, comm, [exe], exe, 0, 1
        out[i] = p
    return out


@unittest.skipUnless(HAVE_QT, "PyQt6 not installed")
class Gui(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        spec = importlib.util.spec_from_file_location("gui", os.path.join(_path.ROOT, "src", "norn-gui.py"))
        cls.gui = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.gui)
        cls.gui.norn_health.Health = FakeHealth          # never read the real host from a test

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["NORN_CONFIG"] = self.tmp.name + "/c.json"
        os.environ["NORN_HEALTH"] = self.tmp.name + "/health.json"

    def tearDown(self):
        del os.environ["NORN_CONFIG"]
        del os.environ["NORN_HEALTH"]
        self.tmp.cleanup()

    def test_stale_result_is_dropped(self):
        w = self.gui.Win(Fake())
        stale = Fake().collect()                     # empty list, "collected" before the save
        gen = w.generation
        w.add_companion("Tool", "tool")
        self.assertEqual(len(w.comps), 1)
        w.apply(gen, stale)                          # must not wipe the new entry
        self.assertEqual(len(w.comps), 1)
        w.apply(w.generation, Fake().collect())
        self.assertEqual(len(w.comps), 1)
        w.close()

    def test_interpreter_is_refused(self):
        w = self.gui.Win(Fake())
        w.add_companion("py", "python3")
        self.assertEqual(w.comps, [])
        self.assertIn("python3", w.note.text())
        self.assertEqual(gp.load()[1], "missing")
        w.close()

    def test_close_with_slow_collection_does_not_freeze_or_abort(self):
        w = self.gui.Win(Fake(delay=2.5))
        w.show()
        pump(200)                                    # a collection is now in flight
        t = time.monotonic()
        w.close()
        self.assertLess(time.monotonic() - t, 2.5)   # returned promptly
        self.assertFalse(w.isVisible())
        pump(3500)                                   # the thread finishes and the close completes
        self.assertTrue(w.thread.isFinished())

    def test_app_quits_after_deferred_close(self):
        w = self.gui.Win(Fake(delay=2.5))
        quits = []
        w.quit_app = lambda: quits.append(1)
        w.show()
        pump(200)
        w.close()
        self.assertEqual(quits, [])
        pump(3500)
        self.assertEqual(quits, [1])

    def test_health_tab_is_collected_once_at_start_and_on_demand(self):
        w = self.gui.Win(Fake())
        w.show()
        pump(300)
        self.assertEqual(w.health.topLevelItemCount(), 2)
        att, info = w.health.topLevelItem(0), w.health.topLevelItem(1)
        self.assertEqual(att.text(1), "Attention")
        self.assertIsNotNone(att.data(4, self.gui.Qt.ItemDataRole.CheckStateRole))
        self.assertIsNone(info.data(4, self.gui.Qt.ItemDataRole.CheckStateRole))      # Info rows have no checkbox
        att.setCheckState(4, self.gui.Qt.CheckState.Checked)
        self.assertEqual(att.text(1), "OK (intentional)")
        with open(self.tmp.name + "/health.json") as f:
            self.assertIn("ntsync", f.read())
        att.setCheckState(4, self.gui.Qt.CheckState.Unchecked)
        self.assertEqual(att.text(1), "Attention")
        w.close()

    def test_hidden_window_does_not_refresh(self):
        w = self.gui.Win(Fake())
        w.show()
        pump(100)
        w.hide()
        self.assertFalse(w.timer.isActive())
        w.close()


    def typed(self, text, scan, action):
        """Type text with the picker replaced by a scripted answer: action(dlg) runs instead of exec()."""
        w = self.gui.Win(Fake())
        w.scan = lambda: scan
        seen = []
        orig = self.gui.PickerDialog.exec

        def fake_exec(dlg):
            seen.append(dlg)
            return action(dlg)
        self.gui.PickerDialog.exec = fake_exec
        try:
            w.entry.setText(text)
            w.on_typed()
        finally:
            self.gui.PickerDialog.exec = orig
        return w, seen

    SIM = (("overlay-pw", "/opt/m/overlay-pw"), ("overlay-tray", "/opt/m/overlay-tray"))

    def test_typed_similar_found_and_chosen(self):
        def choose(dlg):
            self.assertEqual(dlg.search.text(), "Overlay")
            dlg.view.setCurrentItem(dlg.view.topLevelItem(0))
            return self.gui.QDialog.DialogCode.Accepted
        w, seen = self.typed("Overlay", fake_scan(*self.SIM), choose)
        self.assertEqual(len(seen), 1)
        self.assertEqual([c["match"] for c in w.comps], ["/opt/m/overlay-pw"])
        w.close()

    def test_typed_similar_kept_as_typed(self):
        def keep(dlg):
            dlg.keep_typed()
            return self.gui.QDialog.DialogCode.Accepted
        w, _ = self.typed("Overlay", fake_scan(*self.SIM), keep)
        self.assertEqual([c["match"] for c in w.comps], ["Overlay"])
        w.close()

    def test_typed_similar_cancelled_adds_nothing(self):
        w, _ = self.typed("Overlay", fake_scan(*self.SIM), lambda d: self.gui.QDialog.DialogCode.Rejected)
        self.assertEqual(w.comps, [])
        self.assertEqual(w.entry.text(), "Overlay")
        w.close()

    def test_typed_none_similar_or_exact_adds_without_dialog(self):
        for text, scan in (("Zebra", fake_scan(*self.SIM)), ("overlay-pw", fake_scan(*self.SIM))):
            w, seen = self.typed(text, scan, lambda d: self.fail("dialog must not open"))
            self.assertEqual(seen, [])
            self.assertEqual([c["match"] for c in w.comps], [text])
            w.close()
            gp.save([])

    def test_state_text_names_at_most_two(self):
        w = self.gui.Win(Fake())
        w.add_companion("Overlay", "Overlay")
        w.add_companion("Tool", "tool")
        w.show_running({"tool"}, {"Overlay": ["overlay-pw", "overlay-tray", "overlay-zz"]})
        self.assertEqual(w.list.topLevelItem(0).text(2), "not running (similar: overlay-pw, overlay-tray)")
        self.assertEqual(w.list.topLevelItem(1).text(2), "running")
        w.show_running(set(), {})
        self.assertEqual(w.list.topLevelItem(0).text(2), "not running")
        w.close()


if __name__ == "__main__":
    unittest.main()
