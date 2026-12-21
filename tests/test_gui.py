"""Window behaviour that needs PyQt6 (skipped without it). Run with QT_QPA_PLATFORM=offscreen."""
import importlib.util
import json
import os
import tempfile
import threading
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import _path
import norn_common as gp
import norn_switches as sw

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


class FakeGames:
    """Fake collector with the light call the tray tooltip uses."""
    names = ()

    def collect(self):
        return Fake().collect()

    def active_games(self):
        return list(self.names)


class FakeHealth:
    def collect(self):
        return [{"id": "ntsync", "item": "NT synchronisation", "status": "Attention", "found": "missing",
                 "todo": "load it", "marked": False},
                {"id": "gov", "item": "CPU governor", "status": "Info", "found": "performance", "todo": "",
                 "marked": False}]


def feature(**kw):
    f = {"configured": False, "supported": True, "applied": False, "reason": "", "switch": None, "stored": None,
         "pending": False}
    f.update(kw)
    return f


def gm_status(helper="ok", **feats):
    return {"uid": 1000, "helper": helper, "conf": "ok", "game_active": False, "switches_error": "",
            "features": {k: feats.get(k, feature()) for k in sw.FEATURES}}


class FakeControl:
    """Stands in for the root service: status() and set() are called from the window's worker threads."""

    def __init__(self, status=None, error=None, hold=None, fail=None):
        self.st, self.error, self.hold, self.fail = status or gm_status(), error, hold, fail
        self.polls, self.sets, self.lock = 0, [], threading.Lock()

    gate = None                                  # armed: the next status() read blocks, with the state it saw first

    def status(self):
        with self.lock:
            self.polls += 1
        if self.error:
            raise self.error
        gate, self.gate = self.gate, None
        if gate:
            snap = json.loads(json.dumps(self.st))
            gate.wait(10)
            return snap
        return self.st

    def set(self, name, on):
        self.sets.append((name, on))
        if self.hold:
            self.hold.wait(10)
        if self.fail:
            raise self.fail
        f = self.st["features"][name]
        f.update(configured=on, stored="on" if on else "off", switch="on" if on else "off")


def wait_until(fn, ms=3000):
    end = time.monotonic() + ms / 1000
    while time.monotonic() < end:
        if fn():
            return True
        pump(20)
    return fn()


def fake_scan(*specs):
    out = {}
    for i, (comm, exe) in enumerate(specs, 100):
        p = gp.Proc()
        p.pid, p.ppid, p.start, p.comm, p.argv, p.exe, p.nice, p.rss = i, 1, 1, comm, [exe], exe, 0, 1
        out[i] = p
    return out


class Fixture:
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        spec = importlib.util.spec_from_file_location("gui", os.path.join(_path.ROOT, "src", "norn-gui.py"))
        cls.gui = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.gui)
        cls.gui.norn_health.Health = FakeHealth          # never read the real host from a test
        cls.gui.norn_switches.Client = lambda: FakeControl(error=sw.ControlError("missing", sw.NOT_INSTALLED))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["NORN_CONFIG"] = self.tmp.name + "/c.json"
        os.environ["NORN_HEALTH"] = self.tmp.name + "/health.json"

    def tearDown(self):
        del os.environ["NORN_CONFIG"]
        del os.environ["NORN_HEALTH"]
        self.tmp.cleanup()


@unittest.skipUnless(HAVE_QT, "PyQt6 not installed")
class Gui(Fixture, unittest.TestCase):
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

    def test_try_again_is_retried_once_after_a_second_and_stays_pending(self):
        class Quick(FakeControl):
            def set(self, name, on):
                self.sets.append((name, on, time.monotonic()))
                if len(self.sets) <= self.refuse:
                    raise sw.ControlError("tryagain", "a change was just stored; try again in a second")
                f = self.st["features"][name]
                f.update(configured=on, stored="on" if on else "off", switch="on" if on else "off")
        self.assertEqual(self.gui.TRY_AGAIN_MS, 1000)
        ctl = Quick(gm_status(pause=feature(supported=True)))
        ctl.refuse = 1
        w = self.gui.Win(Fake(), None, ctl)
        w.sworker.retry_ms = 150
        w.show()
        pump(200)
        w.on_gm_clicked("pause", True)
        self.assertTrue(wait_until(lambda: len(ctl.sets) >= 1))
        self.assertIn("pause", w.gm_pending)                          # still waiting while the retry is due
        self.assertEqual(w.gm_msg.text(), "")
        self.assertTrue(wait_until(lambda: len(ctl.sets) == 2))
        self.assertGreaterEqual(ctl.sets[1][2] - ctl.sets[0][2], 0.14)
        self.assertTrue(wait_until(lambda: "pause" not in w.gm_pending and w.gm_boxes["pause"].isChecked()))
        self.assertEqual(w.gm_msg.text(), "")
        w.close()

    def test_a_second_try_again_is_shown_as_a_message_and_not_retried_again(self):
        class Always(FakeControl):
            def set(self, name, on):
                self.sets.append((name, on))
                raise sw.ControlError("tryagain", "a change was just stored; try again in a second")
        ctl = Always(gm_status(pause=feature(supported=True)))
        w = self.gui.Win(Fake(), None, ctl)
        w.sworker.retry_ms = 50
        w.show()
        pump(200)
        w.on_gm_clicked("pause", True)
        self.assertTrue(wait_until(lambda: "try again" in w.gm_msg.text()))
        self.assertEqual(len(ctl.sets), 2)                            # one try and exactly one retry
        self.assertNotIn("pause", w.gm_pending)
        w.close()

    def test_try_again_is_classified_on_its_own(self):
        e = sw.classify("io.github.marthofdoom.norn.Control.Error.TryAgain", "try again in a second")
        self.assertEqual(e.kind, "tryagain")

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
        w.data.scan = lambda: scan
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


@unittest.skipUnless(HAVE_QT, "PyQt6 not installed")
class GameModeGroup(Fixture, unittest.TestCase):
    """The three switches at the top of the Games tab."""

    def win(self, control):
        w = self.gui.Win(Fake(), None, control)
        w.show()
        return w

    def boxes(self, w):
        return [(w.gm_boxes[f].isChecked(), w.gm_boxes[f].isEnabled(), w.gm_labels[f].text()) for f in sw.FEATURES]

    def test_group_is_the_first_thing_on_the_games_tab_and_names_the_conf_file(self):
        w = self.win(FakeControl())
        box = w.centralWidget().widget(0).layout()
        grp = box.itemAt(0).widget()
        self.assertEqual(grp.title(), "Game mode")
        self.assertEqual(len(grp.findChildren(self.gui.QCheckBox)), 3)
        self.assertIn("/etc/norn.conf", " ".join(l.text() for l in grp.findChildren(self.gui.QLabel)))
        w.close()

    def test_states_and_texts(self):
        st = gm_status(core_split=feature(configured=True, applied=True, stored="on", switch="on"),
                       cache_split=feature(configured=True, reason="no game running", stored="on", switch="on"),
                       pause=feature(supported=False, reason="no jobs listed in /etc/norn.conf"))
        w = self.win(FakeControl(st))
        self.assertTrue(wait_until(lambda: w.gm_labels["core_split"].text() == "active now"))
        self.assertEqual(self.boxes(w), [(True, True, "active now"),
                                         (True, True, "on, applies when a game starts"),
                                         (False, False, "no jobs listed in /etc/norn.conf")])
        w.close()

    def test_off_but_available_and_other_reasons(self):
        st = gm_status(cache_split=feature(supported=False, reason="this CPU has no cache allocation"),
                       pause=feature(configured=True, reason="needs the core split"))
        w = self.win(FakeControl(st))
        self.assertTrue(wait_until(lambda: w.gm_labels["core_split"].text() == "off"))
        self.assertEqual(self.boxes(w), [(False, True, "off"), (False, False, "this CPU has no cache allocation"),
                                         (True, True, "on, but needs the core split")])
        w.close()

    def test_service_missing_refused_and_helper_down_disable_everything_with_the_reason(self):
        for err, text in ((sw.ControlError("missing", sw.NOT_INSTALLED), "root part not installed"),
                          (sw.ControlError("refused", "Norn's root service is not enabled for your user"),
                           "Norn's root service is not enabled for your user")):
            w = self.win(FakeControl(error=err))
            self.assertTrue(wait_until(lambda: w.gm_labels["pause"].text() == text))
            self.assertEqual(self.boxes(w), [(False, False, text)] * 3)
            w.close()
        down = gm_status(helper="not running", **{f: feature(supported=False, reason="the root service is not running")
                                                  for f in sw.FEATURES})
        w = self.win(FakeControl(down))
        self.assertTrue(wait_until(lambda: w.gm_labels["pause"].text() == "the root service is not running"))
        self.assertFalse(any(b[1] for b in self.boxes(w)))
        w.close()

    def test_a_change_is_never_optimistic_disables_only_its_box_and_status_keeps_flowing(self):
        hold = threading.Event()
        ctl = FakeControl(gm_status(pause=feature(configured=False)), hold=hold)
        w = self.win(ctl)
        self.assertTrue(wait_until(lambda: w.gm_boxes["pause"].isEnabled()))
        w.gm_boxes["pause"].click()                                   # the user ticks it
        self.assertFalse(w.gm_boxes["pause"].isChecked())             # still the real value
        self.assertFalse(w.gm_boxes["pause"].isEnabled())             # this one waits
        self.assertTrue(w.gm_boxes["core_split"].isEnabled())         # the others do not
        self.assertTrue(wait_until(lambda: ctl.sets == [("pause", True)]))
        polls = ctl.polls
        self.assertTrue(wait_until(lambda: ctl.polls > polls + 1, 6000))     # the status is read while it waits
        self.assertFalse(w.gm_boxes["pause"].isChecked())
        self.assertFalse(w.gm_boxes["pause"].isEnabled())
        hold.set()
        self.assertTrue(wait_until(lambda: w.gm_boxes["pause"].isChecked() and w.gm_boxes["pause"].isEnabled()))
        self.assertEqual(w.gm_msg.text(), "")
        w.close()

    def test_denial_and_errors_roll_back_and_show_one_line(self):
        for err, text in ((sw.ControlError("denied", "Not authorised"), "Not authorised"),
                          (RuntimeError("boom"), "Failed: RuntimeError('boom')")):
            ctl = FakeControl(gm_status(), fail=err)
            w = self.win(ctl)
            self.assertTrue(wait_until(lambda: w.gm_boxes["core_split"].isEnabled()))
            w.gm_boxes["core_split"].click()
            self.assertTrue(wait_until(lambda: w.gm_msg.text() != ""))
            self.assertEqual(w.gm_msg.text(), text)
            self.assertNotIn("\n", w.gm_msg.text())
            self.assertTrue(wait_until(lambda: w.gm_boxes["core_split"].isEnabled()))
            self.assertFalse(w.gm_boxes["core_split"].isChecked())     # back to the real value
            w.close()

    def test_a_pending_helper_shows_the_stored_value(self):
        st = gm_status(core_split=feature(configured=False, stored="on", pending=True, switch=None))
        w = self.win(FakeControl(st))
        self.assertTrue(wait_until(lambda: w.gm_labels["core_split"].text().startswith("changing")))
        self.assertTrue(w.gm_boxes["core_split"].isChecked())
        w.close()

    def test_a_change_stays_pending_until_a_status_read_that_started_after_it(self):
        gate = threading.Event()
        ctl = FakeControl(gm_status(pause=feature(configured=False)))
        w = self.win(ctl)
        self.assertTrue(wait_until(lambda: w.gm_boxes["pause"].isEnabled() and not w.control_busy))
        ctl.gate = gate
        w.refresh_control()                                        # a read is in flight, holding the old state
        self.assertTrue(wait_until(lambda: ctl.gate is None))
        w.gm_boxes["pause"].click()
        self.assertTrue(wait_until(lambda: ctl.sets == [("pause", True)]))
        self.assertTrue(wait_until(lambda: "pause" in w.gm_settle))
        pump(300)
        self.assertFalse(w.gm_boxes["pause"].isEnabled())          # the set is done, but the old read must not count
        self.assertFalse(w.gm_boxes["pause"].isChecked())
        self.assertIn("pause", w.gm_pending)
        gate.set()                                                 # the old read arrives, then a fresh one is made
        self.assertTrue(wait_until(lambda: w.gm_boxes["pause"].isEnabled()))
        self.assertTrue(w.gm_boxes["pause"].isChecked())
        self.assertEqual(w.gm_pending, set())
        w.close()

    def test_off_but_still_being_undone(self):
        st = gm_status(core_split=feature(configured=False, applied=True, stored="off", switch="off"))
        w = self.win(FakeControl(st))
        self.assertTrue(wait_until(lambda: w.gm_labels["core_split"].text() == "off, still being undone"))
        self.assertEqual(self.boxes(w)[0], (False, True, "off, still being undone"))
        w.close()

    def test_view_function_cases(self):
        v = sw.view
        self.assertEqual(v("pause", None, sw.ControlError("missing", sw.NOT_INSTALLED))["text"], "root part not installed")
        self.assertEqual(v("pause", None)["enabled"], False)


if __name__ == "__main__":
    unittest.main()
