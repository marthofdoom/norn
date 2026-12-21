"""Tray, single instance, icons and autostart option of the window (PyQt6, offscreen)."""
import os
import socket
import tempfile
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import _path
import norn_switches as sw
import norn_ui
from test_gui import (HAVE_QT, Fixture, FakeControl, FakeGames, feature, gm_status, pump, wait_until)

if HAVE_QT:
    from PyQt6.QtGui import QIcon
    from PyQt6.QtWidgets import QSystemTrayIcon


class TrayKit:
    def setUp(self):
        super().setUp()
        os.environ["NORN_UI"] = self.tmp.name + "/ui.json"
        os.environ["XDG_CONFIG_HOME"] = self.tmp.name + "/cfg"
        self.avail = True
        self.messages = []

    def tearDown(self):
        del os.environ["NORN_UI"]
        del os.environ["XDG_CONFIG_HOME"]
        super().tearDown()

    def win(self, control=None, tray=True):
        w = self.gui.Win(FakeGames(), None, control or FakeControl(), tray=tray)
        w.tray_probe = lambda: self.avail
        if w.tray is not None:
            w.tray.showMessage = lambda *a: self.messages.append(a)
        w.quits = []
        w.quit_app = lambda: w.quits.append(1)
        return w


@unittest.skipUnless(HAVE_QT, "PyQt6 not installed")
class Tray(TrayKit, Fixture, unittest.TestCase):
    def test_closing_hides_and_the_app_keeps_running(self):
        w = self.win()
        w.show()
        pump(100)
        w.close()
        self.assertFalse(w.isVisible())
        self.assertEqual(w.quits, [])
        self.assertTrue(w.thread.isRunning())                      # the workers are still there
        w.show()                                                    # and the window can come back
        self.assertTrue(w.isVisible())
        w.quit_all()
        self.assertEqual(w.quits, [1])

    def test_the_first_close_says_so_once_and_remembers_it(self):
        w = self.win()
        w.show()
        w.close()
        self.assertEqual(len(self.messages), 1)
        self.assertIn("Quit", self.messages[0][1])
        self.assertTrue(norn_ui.load_ui()["tray_hint_shown"])
        w.show()
        w.close()
        self.assertEqual(len(self.messages), 1)
        w2 = self.win()                                             # a new run: still remembered
        w2.show()
        w2.close()
        self.assertEqual(len(self.messages), 1)
        w.quit_all()
        w2.quit_all()

    def test_without_a_tray_closing_quits_as_before(self):
        w = self.win(tray=False)
        self.assertIsNone(w.tray)
        w.show()
        w.close()
        self.assertTrue(w.thread.isFinished() or wait_until(lambda: w.thread.isFinished()))
        self.assertEqual(self.messages, [])

    def test_a_tray_that_is_not_available_at_close_time_means_quit(self):
        w = self.win()
        self.avail = False
        w.show()
        w.close()
        self.assertTrue(wait_until(lambda: w.thread.isFinished()))

    def test_left_click_toggles_the_window(self):
        w = self.win()
        w.show()
        trig = QSystemTrayIcon.ActivationReason.Trigger
        w.on_tray_activated(trig)
        self.assertFalse(w.isVisible())
        w.on_tray_activated(trig)
        self.assertTrue(w.isVisible())
        w.on_tray_activated(QSystemTrayIcon.ActivationReason.Context)      # other buttons do nothing
        self.assertTrue(w.isVisible())
        w.quit_all()

    def test_the_tray_going_away_while_hidden_shows_the_window(self):
        w = self.win()
        w.show()
        w.close()
        self.assertFalse(w.isVisible())
        w.check_tray()
        self.assertFalse(w.isVisible())
        self.avail = False
        w.check_tray()
        self.assertTrue(w.isVisible())
        w.quit_all()

    def test_tooltip_names_the_games_and_defaults_to_no_game(self):
        games = FakeGames()
        w = self.gui.Win(games, None, FakeControl(), tray=True)
        w.tray_probe = lambda: True
        self.assertEqual(w.tray.toolTip(), "Norn: no game running")
        games.names = ("Example Racing Game", "Other Game")
        w.refresh_light()
        self.assertTrue(wait_until(lambda: w.tray.toolTip() == "Norn: Example Racing Game, Other Game"))
        games.names = ()
        w.refresh_light()
        self.assertTrue(wait_until(lambda: w.tray.toolTip() == "Norn: no game running"))
        w.quits = []
        w.quit_app = lambda: None
        w.quit_all()

    def test_hidden_refreshes_slowly_and_never_polls_the_root_service_until_the_menu_opens(self):
        ctl = FakeControl()
        games = FakeGames()
        w = self.gui.Win(games, None, ctl, tray=True)
        w.tray_probe = lambda: True
        w.quit_app = lambda: None
        w.tray_timer.stop()
        w.show()
        pump(300)
        w.close()                                                   # hides
        self.assertFalse(w.timer.isActive())                       # the 2 s refresh is off
        self.assertTrue(w.tip_timer.isActive())
        self.assertEqual(w.tip_timer.interval(), 15000)
        pump(100)
        polls = ctl.polls
        pump(2600)                                                  # longer than the 2 s window refresh
        self.assertEqual(ctl.polls, polls)
        w.tray_menu.aboutToShow.emit()                              # the menu opens: one read
        self.assertTrue(wait_until(lambda: ctl.polls == polls + 1))
        w.show()
        self.assertFalse(w.tip_timer.isActive())
        w.quit_all()

    def test_start_hidden_for_the_tray_option(self):
        w = self.win()
        w.start_hidden()
        self.assertFalse(w.isVisible())
        self.assertTrue(w.tip_timer.isActive())
        w.quit_all()

    def test_menu_mirrors_the_checkboxes_and_is_never_optimistic(self):
        st = gm_status(core_split=feature(configured=True, applied=True, stored="on", switch="on"),
                       cache_split=feature(supported=False, reason="this CPU has no cache allocation"),
                       pause=feature(configured=False))
        ctl = FakeControl(st)
        w = self.win(ctl)
        w.show()
        self.assertTrue(wait_until(lambda: w.gm_labels["core_split"].text() == "active now"))
        a = w.tray_acts
        self.assertEqual([(a[f].isChecked(), a[f].isEnabled()) for f in sw.FEATURES],
                         [(True, True), (False, False), (False, True)])
        self.assertIn("this CPU has no cache allocation", a["cache_split"].text())
        import threading
        hold = threading.Event()
        ctl.hold = hold
        a["pause"].trigger()                                       # the user picks it in the menu
        self.assertFalse(a["pause"].isChecked())                   # still the real value
        self.assertFalse(a["pause"].isEnabled())                   # pending: disabled, like the checkbox
        self.assertFalse(w.gm_boxes["pause"].isEnabled())
        self.assertIn("waiting", a["pause"].text())
        self.assertTrue(wait_until(lambda: ctl.sets == [("pause", True)]))
        hold.set()
        self.assertTrue(wait_until(lambda: a["pause"].isChecked() and a["pause"].isEnabled()))
        w.quit_all()

    def test_menu_has_open_the_three_switches_autostart_and_quit(self):
        w = self.win()
        texts = [x.text() for x in w.tray_menu.actions() if not x.isSeparator()]
        self.assertEqual(texts[0], "Open")
        self.assertEqual(texts[-1], "Quit")
        self.assertEqual(len(texts), 6)
        w.quit_all()

    def test_autostart_option_writes_and_removes_only_our_file(self):
        w = self.win()
        p = norn_ui.autostart_path()
        self.assertFalse(w.autostart_cb.isChecked())                # off by default
        w.autostart_cb.click()
        self.assertTrue(os.path.exists(p))
        self.assertTrue(w.tray_autostart.isChecked())
        w.tray_autostart.trigger()
        self.assertFalse(os.path.exists(p))
        self.assertFalse(w.autostart_cb.isChecked())
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write("mine\n")
        w.render_autostart()
        self.assertFalse(w.autostart_cb.isEnabled())
        w.on_autostart(False)
        with open(p) as f:
            self.assertEqual(f.read(), "mine\n")
        self.assertIn("left alone", w.note.text())
        w.quit_all()

    def test_logout_closes_for_real(self):
        w = self.win()
        w.show()
        w.quitting = True                                           # what commitDataRequest does
        w.close()
        self.assertTrue(wait_until(lambda: w.thread.isFinished()))
        self.assertEqual(w.quits, [1])


@unittest.skipUnless(HAVE_QT, "PyQt6 not installed")
class LateTray(TrayKit, Fixture, unittest.TestCase):
    """The tray may appear after Norn started (login race); quitting is final."""
    def test_a_tray_that_appears_later_is_built_and_closing_then_hides(self):
        self.avail = False
        w = self.win(tray=False)
        w.tray_probe = lambda: self.avail
        self.assertIsNone(w.tray)
        self.assertTrue(w.tray_timer.isActive())                     # always running
        w.check_tray()
        self.assertIsNone(w.tray)
        self.avail = True
        w.check_tray()
        self.assertIsNotNone(w.tray)
        self.assertFalse(self.gui.QApplication.quitOnLastWindowClosed())
        w.tray.showMessage = lambda *a: self.messages.append(a)
        w.show()
        w.close()                                                    # now hides instead of quitting
        self.assertFalse(w.isVisible())
        self.assertEqual(w.quits, [])
        w.quit_all()

    def test_wait_for_tray_returns_as_soon_as_it_appears_and_gives_up_after_the_limit(self):
        self.avail = False
        w = self.win(tray=False)
        w.tray_probe = lambda: self.avail
        t = time.monotonic()
        self.gui.wait_for_tray(w, 0.4, step_ms=50)
        self.assertGreaterEqual(time.monotonic() - t, 0.35)
        self.assertIsNone(w.tray)
        self.assertFalse(w.isVisible())                              # it never showed the window itself
        from PyQt6.QtCore import QTimer
        QTimer.singleShot(150, lambda: setattr(self, "avail", True))
        t = time.monotonic()
        self.gui.wait_for_tray(w, 5, step_ms=50)
        self.assertLess(time.monotonic() - t, 2)
        self.assertIsNotNone(w.tray)
        w.quit_all()

    def test_once_quitting_the_tray_hides_the_socket_closes_and_show_requests_are_ignored(self):
        path = self.tmp.name + "/gui.sock"
        one = self.gui.SingleInstance(path)
        self.assertTrue(one.listen())
        w = self.win()
        w.single = one
        w.show()
        w.begin_quit()
        self.assertFalse(w.tray.isVisible())
        self.assertIsNone(one.server)
        self.assertFalse(os.path.exists(path))
        w.hide()
        w.present()                                                  # a second start's raise request, or a tray click
        self.assertFalse(w.isVisible())
        w.on_tray_activated(QSystemTrayIcon.ActivationReason.Trigger)
        self.assertFalse(w.isVisible())
        w.check_tray()                                               # and the tray is not rebuilt or shown again
        self.assertFalse(w.tray.isVisible())
        probe = self.gui.SingleInstance(path)
        self.assertFalse(probe.other_running())                      # nobody answers any more
        w.close()
        self.assertTrue(wait_until(lambda: w.thread.isFinished()))

    def test_a_window_raised_while_waiting_for_the_tray_is_not_hidden_again(self):
        w = self.win()
        self.gui.settle_start(w, True)
        self.assertFalse(w.isVisible())                              # --tray with a tray: hidden
        w.present()
        self.gui.settle_start(w, True)
        self.assertTrue(w.isVisible())                               # the user raised it: it stays
        w.hide()
        w.present()                                                  # raised during the wait, before settle_start
        self.gui.settle_start(w, True)
        self.assertTrue(w.isVisible())
        w.quit_all()

    def test_a_cancelled_logout_brings_back_the_tray_the_socket_and_show_requests(self):
        path = self.tmp.name + "/gui.sock"
        one = self.gui.SingleInstance(path)
        self.assertTrue(one.listen())
        w = self.win()
        w.single = one
        w.show()
        w.begin_logout()
        self.assertTrue(w.logout_timer.isActive())
        self.assertFalse(w.tray.isVisible())
        self.assertIsNone(one.server)
        w.hide()
        w.present()
        self.assertFalse(w.isVisible())                              # ignored while quitting
        w.logout_timer.stop()
        w.cancel_quit()                                              # what the timer does when the app is still here
        self.assertTrue(w.tray.isVisible())
        self.assertIsNotNone(one.server)
        self.assertTrue(self.gui.SingleInstance(path).other_running(raise_it=False))
        self.assertTrue(w.isVisible())                               # the window that was open is back
        w.hide()
        w.present()
        self.assertTrue(w.isVisible())                               # show requests work again
        self.assertTrue(w.tray_timer.isActive())
        w.quit_all()

    def test_logout_uses_the_same_quit_path(self):
        w = self.win()
        w.show()
        w.begin_quit()
        w.close()
        self.assertTrue(wait_until(lambda: w.thread.isFinished()))
        self.assertEqual(w.quits, [1])


@unittest.skipUnless(HAVE_QT, "PyQt6 not installed")
class Instance(Fixture, unittest.TestCase):
    def test_a_second_start_raises_the_first_and_a_stale_socket_is_replaced(self):
        path = self.tmp.name + "/gui.sock"
        stale = socket.socket(socket.AF_UNIX)
        stale.bind(path)
        stale.close()                                               # a socket file nobody listens on
        first = self.gui.SingleInstance(path)
        self.assertFalse(first.other_running())
        self.assertTrue(first.listen())
        self.assertEqual(os.stat(path).st_mode & 0o077, 0)           # user-only
        got = []
        first.raised.connect(lambda: got.append(1))
        second = self.gui.SingleInstance(path)
        import threading
        res = []
        th = threading.Thread(target=lambda: res.append(second.other_running()))
        th.start()
        self.assertTrue(wait_until(lambda: got == [1]))
        th.join(5)
        self.assertEqual(res, [True])
        res.clear()
        th = threading.Thread(target=lambda: res.append(second.other_running(raise_it=False)))     # --tray: no raise
        th.start()
        pump(300)
        th.join(5)
        self.assertEqual((res, got), ([True], [1]))


@unittest.skipUnless(HAVE_QT, "PyQt6 not installed")
class Icons(Fixture, unittest.TestCase):
    def test_all_three_icons_render_with_qt_alone_including_the_mask_cuts(self):
        names = ("io.github.marthofdoom.norn", "io.github.marthofdoom.norn-tray-dark", "io.github.marthofdoom.norn-tray-light")
        for n in names:
            ic = self.gui.load_icon(n)
            self.assertFalse(ic.isNull(), n)
            for size in (16, 22, 48):
                self.assertFalse(ic.pixmap(size, size).isNull(), (n, size))
        im = self.gui.load_icon(names[1]).pixmap(256, 256).toImage()
        self.assertEqual(im.pixelColor(141, 115).alpha(), 0)          # on the cut of the inner diamond: missing = transparent
        self.assertEqual(im.pixelColor(128, 128).alpha(), 255)        # the mark itself is solid
        self.assertEqual(im.pixelColor(0, 0).alpha(), 0)
        app = self.gui.load_icon(names[0]).pixmap(128, 128).toImage()
        self.assertEqual(app.pixelColor(0, 0).alpha(), 0)             # a tile with cut corners
        self.assertGreater(app.pixelColor(64, 10).alpha(), 0)

    def test_the_tray_icon_is_drawn_from_the_files_with_an_empty_icon_theme(self):
        from PyQt6.QtGui import QIcon
        old = (QIcon.themeSearchPaths(), QIcon.themeName())
        QIcon.setThemeSearchPaths([])
        QIcon.setThemeName("no-such-theme")
        try:
            for light in (0, 255):
                ic = self.gui.file_icon(self.gui.norn_ui.tray_icon_name(light))
                self.assertFalse(ic.isNull())
                for n in (16, 22, 24, 32, 48, 64):
                    im = ic.pixmap(n, n).toImage()
                    self.assertEqual((im.width(), im.height()), (n, n))
                    self.assertTrue(any(im.pixelColor(x, y).alpha() > 0 for x in range(n) for y in range(n)), n)
                self.assertEqual(sorted(s.width() for s in ic.availableSizes()), [16, 22, 24, 32, 48, 64])
            w = self.gui.Win(FakeGames(), None, FakeControl(), tray=True)
            self.assertFalse(w.tray.icon().isNull())                    # the tray itself, with no theme to lean on
            self.assertEqual(len(w.tray.icon().availableSizes()), 6)
            w.tray_probe = lambda: True
            w.quit_app = lambda: None
            w.quit_all()
        finally:
            QIcon.setThemeSearchPaths(old[0])
            QIcon.setThemeName(old[1])

    def test_the_window_and_tray_icons_are_set(self):
        w = self.gui.Win(FakeGames(), None, FakeControl(), tray=True)
        self.assertFalse(w.windowIcon().isNull())
        self.assertFalse(w.tray.icon().isNull())
        w.tray_probe = lambda: True
        w.quit_app = lambda: None
        w.quit_all()


if __name__ == "__main__":
    unittest.main()
