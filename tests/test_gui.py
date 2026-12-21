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


@unittest.skipUnless(HAVE_QT, "PyQt6 not installed")
class Gui(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        spec = importlib.util.spec_from_file_location("gui", os.path.join(_path.ROOT, "src", "norn-gui.py"))
        cls.gui = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.gui)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["NORN_CONFIG"] = self.tmp.name + "/c.json"

    def tearDown(self):
        del os.environ["NORN_CONFIG"]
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

    def test_hidden_window_does_not_refresh(self):
        w = self.gui.Win(Fake())
        w.show()
        pump(100)
        w.hide()
        self.assertFalse(w.timer.isActive())
        w.close()


if __name__ == "__main__":
    unittest.main()
