"""The Cache tab (PyQt6, offscreen): rows in plain words, settings, forgetting, no work while hidden."""
import json
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import _path
import norn_cache as nc
from test_gui import HAVE_QT, Fixture, FakeControl, FakeGames, feature, gm_status, pump, wait_until

GIB = 1 << 30


def made_up_profile(name, sessions, with_preload=True):
    p = nc.empty_profile()
    p["sessions"] = sessions
    p["files"]["/g/data"] = {"s": 1, "m": 1, "c": {i: [1.0, False] for i in range(3000)}}
    p["hits"] = [{"held": 100, "used": 64}, {"held": 120, "used": 70}]
    p["stats"] = {"with": [{"majflt": 1180, "read_bytes": 2 * GIB}] if with_preload else [],
                  "without": [{"majflt": 5320, "read_bytes": 6 * GIB}]}
    p["last_preload"] = {"at": 1766000000, "bytes": 4 * GIB, "seconds": 80.0, "why": "finished"}
    p["waits"] = [{"frac": 0.045, "first3_some": 8.1, "first3_s": 180.0, "session_some": 31.0, "session_s": 2000.0}]
    return nc.summary("steam-" + name, "Example Game " + name, p)


@unittest.skipUnless(HAVE_QT, "PyQt6 not installed")
class CacheTab(Fixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.cdir = self.tmp.name + "/cache"
        os.environ["NORN_CACHE_DIR"] = self.cdir
        os.environ["NORN_CACHE_CONFIG"] = self.tmp.name + "/cache.json"

    def tearDown(self):
        os.environ["NORN_CACHE_DIR"] = self.tmp.name + "/none"
        os.environ["NORN_CACHE_CONFIG"] = self.tmp.name + "/none.json"
        super().tearDown()

    def store(self, key, name, sessions=4):
        s = made_up_profile(key, sessions)
        s["key"], s["name"] = "steam-" + key, name
        nc.write_private(nc.paths("steam-" + key, self.cdir)["summary.json"], json.dumps(s).encode())
        return s

    def win(self, status=None):
        w = self.gui.Win(FakeGames(), None, FakeControl(status or gm_status()))
        w.quit_app = lambda: None
        return w

    def test_rows_in_plain_words(self):
        self.store("1", "Example Racing Game")
        w = self.win()
        w.tabs.setCurrentIndex(2)
        w.show()
        self.assertTrue(wait_until(lambda: w.cache_view.topLevelItemCount() == 1))
        it = w.cache_view.topLevelItem(0)
        self.assertEqual([it.text(c) for c in (0, 1, 2)], ["Example Racing Game", "4", "2.9 GiB"])
        self.assertIn("4.0 GiB", it.text(3))
        self.assertTrue(it.text(4).startswith("up to 60%"))
        self.assertEqual(it.text(5), "1,180 / 5,320")
        self.assertEqual(it.text(6), "2.0 GiB / 6.0 GiB")
        self.assertEqual(it.text(7), "some waiting")
        w.cache_view.setCurrentItem(it)
        self.assertIn("waited on storage for 8 s of the first 3 minutes", w.cache_detail.text())
        self.assertTrue(w.forget_btn.isEnabled())
        w.close()

    def test_forget_removes_the_game_and_only_that_game(self):
        self.store("1", "Example One")
        self.store("2", "Example Two")
        w = self.win()
        w.tabs.setCurrentIndex(2)
        w.show()
        self.assertTrue(wait_until(lambda: w.cache_view.topLevelItemCount() == 2))
        w.cache_view.setCurrentItem(w.cache_view.topLevelItem(0))
        self.assertTrue(w.forget_btn.isEnabled())
        w.forget_btn.click()
        self.assertTrue(wait_until(lambda: w.cache_view.topLevelItemCount() == 1))
        self.assertEqual(w.cache_view.topLevelItem(0).text(0), "Example Two")
        self.assertIn("Forgot what was learned for Example One", w.cache_msg.text())
        self.assertFalse(w.forget_btn.isEnabled())
        w.close()

    def test_setting_is_on_by_default_and_saved(self):
        w = self.win()
        w.tabs.setCurrentIndex(2)
        w.show()
        self.assertTrue(wait_until(lambda: w.cache_data is not None))
        self.assertTrue(w.cache_cb.isChecked())
        self.assertEqual(w.cache_cb.text(), "Learn games and preload their files")
        self.assertFalse(w.cache_limit.isEnabled())
        w.cache_cb.click()
        self.assertEqual(nc.load_settings(), {"enabled": False, "limit_gib": None})
        w.cache_mode.setCurrentIndex(1)
        w.cache_mode.activated.emit(1)
        w.cache_limit.setValue(12.5)
        w.cache_limit.editingFinished.emit()
        self.assertEqual(nc.load_settings(), {"enabled": False, "limit_gib": 12.5})
        w.close()

    def test_nothing_is_read_while_hidden_or_on_another_tab(self):
        w = self.win()
        reads = []
        orig = nc.summaries
        nc.summaries = lambda *a, **k: (reads.append(1), orig(*a, **k))[1]
        try:
            w.show()                                                  # the Games tab is showing
            pump(300)
            self.assertFalse(w.cache_timer.isActive())
            self.assertEqual(reads, [])
            w.tabs.setCurrentIndex(2)
            self.assertTrue(wait_until(lambda: reads))
            self.assertTrue(w.cache_timer.isActive())
            w.hide()
            self.assertFalse(w.cache_timer.isActive())
            n = len(reads)
            pump(300)
            self.assertEqual(len(reads), n)
            w.tabs.setCurrentIndex(0)
            self.assertFalse(w.cache_timer.isActive())
        finally:
            nc.summaries = orig
        w.close()

    def test_unavailable_cachestat_is_said_in_words(self):
        w = self.win()
        w.cache_busy = False
        orig = nc.cachestat_probe
        nc.cachestat_probe = lambda *a: "this kernel has no cachestat() (needs Linux 6.5 or newer)"
        try:
            w.tabs.setCurrentIndex(2)
            w.show()
            self.assertTrue(wait_until(lambda: "6.5" in w.cache_msg.text()))
        finally:
            nc.cachestat_probe = orig
        self.assertIn("Switched off here", w.cache_msg.text())
        w.close()

    def test_the_l3_section_follows_the_root_service(self):
        st = gm_status(cache_split=feature(supported=True, configured=True, applied=True, stored="on", switch="on"))
        st["l3"] = {"mode": "auto", "ways_total": 16, "ways_background": 2, "ways_min": 1, "ways_max": 4,
                    "game_occupancy_mib": 9000, "game_share_mib": 28000, "background_occupancy_mib": 100,
                    "background_share_mib": 4000, "game_bandwidth_mib_s": 1200}
        w = self.win(st)
        w.tabs.setCurrentIndex(2)
        w.show()
        self.assertTrue(wait_until(lambda: "2 of 16 ways" in w.l3_label.text()))
        self.assertIn("occupancy 9,000 MiB of a 28,000 MiB share", w.l3_label.text())
        self.assertIn("not measured yet", w.l3_label.text())            # no background bandwidth reported
        w.close()


if __name__ == "__main__":
    unittest.main()
