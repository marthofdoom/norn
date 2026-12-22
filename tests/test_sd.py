"""SD card options: root/norn against a fake sysfs, the storage report, doctor's card rows and the card preload. Never
touches real devices."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

import _path
import norn_cache
import norn_common as gp
import norn_sd
import norn_sdcache
import norn_storage
import test_cache
from test_cli import CliBase, put
from test_helper import Base, UID, read, wait_for, write

MIB = 1 << 20
from test_scopes import ScopeBase

GB = 1 << 30
ON = "LAYOUT=scopes\nSD_READAHEAD=on\nSD_WRITE_LIMIT=on\n"


def make_card(sys_root, name, dev, kind="SD", cid=None, ra="128"):
    d = "%s/block/%s" % (sys_root, name)
    write(d + "/device/type", kind + "\n")
    write(d + "/device/cid", (cid or "cid-" + name) + "\n")
    write(d + "/dev", dev + "\n")
    write(d + "/queue/read_ahead_kb", ra + "\n")
    write(d + "/queue/scheduler", "[mq-deadline] none\n")
    b = "%s/class/bdi/%s" % (sys_root, dev)
    for f, v in (("max_bytes", "4000000000"), ("max_ratio", "100"), ("max_ratio_fine", "1000000"), ("strict_limit", "0")):
        write(b + "/" + f, v + "\n")


class CardBase(Base):
    def setUp(self):
        super().setUp()
        self.sys = self.tmp.name + "/sys"
        make_card(self.sys, "mmcblk0", "179:0")
        self.write_conf(ON)

    def ra(self, name="mmcblk0"):
        return read("%s/block/%s/queue/read_ahead_kb" % (self.sys, name))

    def bdi(self, key, dev="179:0"):
        return read("%s/class/bdi/%s/%s" % (self.sys, dev, key))

    def once(self, *args):
        r = self.run_helper(*args)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("error", r.stdout)
        return r.stdout

    def applied(self, name="mmcblk0", dev="179:0"):
        return (self.ra(name), self.bdi("max_bytes", dev), self.bdi("strict_limit", dev)) == ("1024", str(64 << 20), "1")

    def original(self, name="mmcblk0", dev="179:0"):
        """What restore leaves: the ratio and strict_limit (max_bytes is only another view of the ratio)."""
        return (self.ra(name), self.bdi("max_ratio_fine", dev), self.bdi("strict_limit", dev)) == ("128", "1000000", "0")

    def pull(self, name="mmcblk0", dev="179:0"):
        shutil.rmtree("%s/block/%s" % (self.sys, name))
        shutil.rmtree("%s/class/bdi/%s" % (self.sys, dev))

    def state(self):
        try:
            return read(self.tmp.name + "/state/%s.state" % UID)
        except OSError:
            return ""


class Helper(CardBase):
    def test_both_are_applied_without_a_game_and_reset_puts_them_back(self):
        self.once()
        self.assertTrue(self.applied())
        self.assertNotIn("cid-mmcblk0", self.state())                   # only a hash of the identity
        self.once("--reset", UID)
        self.assertTrue(self.original())
        self.assertEqual(self.state(), "")
        self.assertEqual(read(self.sys + "/block/mmcblk0/queue/scheduler"), "[mq-deadline] none")

    def test_they_work_in_the_slice_layout_too_and_are_off_by_default(self):
        self.write_conf("LAYOUT=slice\n")
        self.once()
        self.assertTrue(self.original())
        self.assertEqual(self.bdi("max_bytes"), "4000000000")
        self.write_conf("SD_READAHEAD=on\n")
        self.once()
        self.assertEqual(self.ra(), "1024")
        self.assertEqual(self.bdi("max_bytes"), "4000000000")

    def test_emmc_and_other_devices_are_untouched(self):
        make_card(self.sys, "mmcblk1", "179:8", kind="MMC")
        make_card(self.sys, "mmcblk0boot0", "179:16")
        make_card(self.sys, "nvme0n1", "259:0")
        self.once()
        self.assertTrue(self.applied())
        for name, dev in (("mmcblk1", "179:8"), ("mmcblk0boot0", "179:16"), ("nvme0n1", "259:0")):
            self.assertTrue(self.original(name, dev), name)
            self.assertEqual(self.bdi("max_bytes", dev), "4000000000")

    def test_two_cards_each_keep_their_own_originals(self):
        make_card(self.sys, "mmcblk2", "179:32", ra="256")
        self.once()
        self.assertTrue(self.applied() and self.applied("mmcblk2", "179:32"))
        self.once("--reset", UID)
        self.assertEqual((self.ra(), self.ra("mmcblk2")), ("128", "256"))

    def test_an_old_value_is_never_written_to_another_card(self):
        self.once()
        self.pull()
        make_card(self.sys, "mmcblk0", "179:0", cid="another", ra="512")
        self.once("--reset", UID)                                        # the recorded card is gone
        self.assertEqual(self.ra(), "512")
        self.assertEqual(self.state(), "")

    def test_insert_remove_and_swap_while_running(self):
        self.pull()
        pr = self.start()
        time.sleep(0.3)
        make_card(self.sys, "mmcblk0", "179:0")
        self.assertTrue(wait_for(self.applied))
        self.pull()
        self.assertTrue(wait_for(lambda: self.state() == ""))
        make_card(self.sys, "mmcblk0", "179:0", cid="another", ra="512")
        self.assertTrue(wait_for(self.applied))
        self.stop(pr)
        self.assertEqual(self.ra(), "512")

    def test_the_same_card_under_another_name_is_still_restored(self):
        self.once()
        self.pull()
        make_card(self.sys, "mmcblk3", "179:96", cid="cid-mmcblk0", ra="1024")
        self.once("--reset", UID)
        self.assertEqual(self.ra("mmcblk3"), "128")

    def test_originals_survive_a_crash(self):
        pr = self.start()
        self.assertTrue(wait_for(self.applied))
        pr.send_signal(signal.SIGKILL)
        pr.wait()
        self.once()
        self.once("--reset", UID)
        self.assertTrue(self.original())

    def test_switching_off_restores_and_the_master_switch_too(self):
        pr = self.start()
        self.assertTrue(wait_for(self.applied))
        path = "%s/%s.switches" % (self.swdir, UID)
        for text in ("SD_READAHEAD=off\nSD_WRITE_LIMIT=off\n", "PROTECT=off\n"):
            write(path + ".new", text)
            os.chmod(path + ".new", 0o644)
            os.replace(path + ".new", path)
            self.assertTrue(wait_for(self.original), text)
            os.unlink(path)
            self.assertTrue(wait_for(lambda: self.ra() == "1024"))
        self.stop(pr)
        self.assertTrue(self.original())

    def test_missing_files_and_bad_numbers_are_reported_and_nothing_else_breaks(self):
        os.unlink(self.sys + "/class/bdi/179:0/strict_limit")
        self.once()
        self.assertEqual((self.ra(), self.bdi("max_bytes")), ("1024", "4000000000"))
        f = json.loads(read(self.tmp.name + "/state/%s.status" % UID))["features"]
        self.assertIn("no strict_limit", f["sd_write_limit"]["reason"])
        self.assertTrue(f["sd_readahead"]["applied"])
        self.once("--reset", UID)
        self.write_conf(ON + "SD_READAHEAD_KB=64\nSD_WRITE_LIMIT_MB=9999\n")
        out = self.run_helper().stdout
        self.assertIn("SD_READAHEAD_KB must be", out)
        self.assertEqual(self.ra(), "128")

    def test_the_configured_sizes_are_used(self):
        self.write_conf(ON + "SD_READAHEAD_KB=4096\nSD_WRITE_LIMIT_MB=16\n")
        self.once()
        self.assertEqual((self.ra(), self.bdi("max_bytes")), ("4096", str(16 << 20)))

    def rows(self):
        return json.loads(read(self.tmp.name + "/state/%s.status" % UID))["features"]

    def test_a_refused_write_limit_is_not_reported_as_applied_and_is_logged_once(self):
        os.chmod(self.sys + "/class/bdi/179:0/max_bytes", 0o444)             # as EINVAL above the dirty threshold
        os.chmod(self.sys + "/block/mmcblk0/queue/read_ahead_kb", 0o444)
        pr = self.start()
        self.assertTrue(wait_for(lambda: os.path.exists(self.tmp.name + "/state/%s.status" % UID)))
        time.sleep(0.5)
        for name in ("sd_readahead", "sd_write_limit"):
            f = self.rows()[name]
            self.assertEqual((f["applied"], f["supported"], f["reason"]), (False, True, "the kernel refused it"), name)
        out = self.stop(pr)
        self.assertEqual(out.count("refused the write limit"), 1, out)
        self.assertEqual(out.count("refused the read-ahead"), 1, out)
        self.assertNotIn("at most 64 MiB", out)

    def test_applied_follows_what_the_card_holds(self):
        self.once()
        self.assertTrue(self.rows()["sd_write_limit"]["applied"] and self.rows()["sd_readahead"]["applied"])

    def test_the_write_limit_is_logged_once_however_often_it_is_rewritten(self):
        pr = self.start()
        self.assertTrue(wait_for(self.applied))
        for _ in range(3):
            write(self.sys + "/class/bdi/179:0/max_bytes", "4000000000\n")
            self.assertTrue(wait_for(self.applied))
        out = self.stop(pr)
        self.assertEqual(out.count("at most 64 MiB"), 1, out)

    def test_status_without_a_card(self):
        self.pull()
        self.once()
        f = json.loads(read(self.tmp.name + "/state/%s.status" % UID))["features"]
        for n in ("sd_readahead", "sd_write_limit", "sd_preload"):
            self.assertEqual((f[n]["supported"], f[n]["reason"]), (False, "no SD card"), n)


class UserSide(CliBase):
    def setUp(self):
        super().setUp()
        self.sys = self.t + "/sys"
        make_card(self.sys, "mmcblk0", "179:0")
        make_card(self.sys, "mmcblk1", "179:8", kind="MMC")
        self.lib = self.t + "/card"
        os.makedirs(self.lib + "/steamapps")
        put(self.t + "/mounts", "/dev/nvme0n1p8 %s ext4 rw 0 0\n/dev/mmcblk0p1 %s ext4 rw 0 0\n" % (self.t, self.lib))
        self.env.update(NORN_SYS=self.sys, NORN_MOUNTS=self.t + "/mounts", NORN_STORAGE_DIR=self.t + "/storage")

    def test_storage(self):
        self.steam()
        root = self.home + "/.local/share/Steam"
        put(root + "/steamapps/libraryfolders.vdf", '"libraryfolders"\n{\n "1"\n {\n  "path" "%s"\n }\n}\n' % self.lib)
        put(self.lib + "/steamapps/appmanifest_20.acf",
            '"AppState"\n{\n "appid" "20"\n "name" "Twenty"\n "SizeOnDisk" "1000"\n}\n')
        d = self.js("storage", "--json")
        games = {g["appid"]: g for g in d["games"]}
        self.assertEqual((games["20"]["location"], games["20"]["size_bytes"], games["10"]["location"]),
                         ("card", 1000, "internal"))
        self.assertIsNone(games["20"]["wait_percent"])
        self.assertIn("no session", games["20"]["reason"])
        self.assertEqual((sorted(d["space"]), d["suggestions"]), (["card", "internal"], []))
        put(self.t + "/storage/20.json", json.dumps({"sessions": [{"wait_percent": 12.0}, {"wait_percent": 8.0}]}))
        d = self.js("storage", "--json")
        self.assertEqual(d["suggestions"], [{"appid": "20", "name": "Twenty", "wait_percent": 10.0, "size_bytes": 1000,
                                             "fits": True}])
        text = self.ok("storage")
        self.assertIn("Twenty: 10.0% waiting", text)
        self.assertEqual(sorted(os.listdir(self.lib + "/steamapps")), ["appmanifest_20.acf"])     # nothing moved

    def test_doctor_card_rows_name_no_serial_or_identity(self):
        put(self.sys + "/block/mmcblk0/device/serial", "0xfeedbeef\n")
        put(self.sys + "/fs/ext4/mmcblk0p1/errors_count", "0\n")
        rows = {r["id"]: r for r in self.js("doctor", "--json")["rows"]}
        self.assertIn("not readable without root", rows["sdcard"]["found"])
        self.assertEqual(rows["sdfs-mmcblk0p1"]["status"], "OK")
        self.assertIn("free of", rows["sdfs-mmcblk0p1"]["found"])
        put(self.sys + "/fs/ext4/mmcblk0p1/errors_count", "3\n")
        put(self.t + "/mounts", "/dev/mmcblk0p1 %s ext4 ro,relatime 0 0\n" % self.lib)
        d = self.js("doctor", "--json")
        row = {r["id"]: r for r in d["rows"]}["sdfs-mmcblk0p1"]
        self.assertEqual(row["status"], "Attention")
        self.assertIn("read-only", row["found"])
        self.assertIn("3 error", row["found"])
        for secret in ("cid-mmcblk0", "feedbeef"):
            self.assertNotIn(secret, json.dumps(d))
        shutil.rmtree(self.sys + "/block/mmcblk0")
        rows = {r["id"]: r for r in self.js("doctor", "--json")["rows"]}
        self.assertEqual(rows["sdcard"]["found"], "No SD card is in.")

    def test_sd_switches_are_offered_on_the_deck(self):
        r = self.norn("set", "sd_readahead", "on")
        self.assertEqual(r.returncode, 3, r.stderr)                      # no service here, but not refused as a feature


class StorageRecorder(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["NORN_STORAGE_DIR"] = self.tmp.name + "/st"
        self.scope = self.tmp.name + "/scope"
        self.now = 0.0
        self.m = norn_storage.Monitor(clock=lambda: self.now)

    def tearDown(self):
        os.environ.pop("NORN_STORAGE_DIR")
        self.tmp.cleanup()

    def psi(self, total):
        write(self.scope + "/io.pressure", "some avg10=0.00 total=%d\nfull avg10=0.00 total=0\n" % total)

    def test_the_share_of_a_session_spent_waiting_is_kept_even_when_the_scope_is_gone(self):
        self.psi(1_000_000)
        key = (5, 1)
        self.m.tick({key: ("20", self.scope)})
        self.now = 100.0
        self.psi(11_000_000)
        self.m.tick({key: ("20", self.scope)})
        shutil.rmtree(self.scope)
        self.now = 103.0
        self.m.tick({})
        s = norn_storage.load_sessions("20")
        self.assertEqual((len(s), s[0]["wait_percent"], s[0]["duration_s"]), (1, 10.0, 103))

    def test_no_pressure_file_says_so_and_a_short_session_is_nothing(self):
        self.m.tick({(5, 1): ("20", self.scope)})
        self.now = 30.0
        self.m.tick({})
        self.assertEqual(norn_storage.load_sessions("20"), [])
        self.m.tick({(5, 1): ("20", self.scope)})
        self.now = 200.0
        self.m.tick({})
        s = norn_storage.load_sessions("20")[0]
        self.assertEqual((s["wait_percent"], s["reason"]), (None, norn_storage.NO_PSI))


class Preload(ScopeBase):
    def test_only_card_folders_and_only_spare_memory(self):
        t = self.tmp.name
        make_card(t + "/fsys", "mmcblk0", "179:0")
        write(t + "/mounts", "/dev/nvme0n1p8 %s ext4 rw 0 0\n/dev/mmcblk0p1 %s/card ext4 rw 0 0\n" % (t, t))
        os.makedirs(t + "/card/g")
        os.makedirs(t + "/in/g")
        old = {k: os.environ.get(k) for k in ("NORN_SYS", "NORN_MOUNTS")}
        os.environ.update(NORN_SYS=t + "/fsys", NORN_MOUNTS=t + "/mounts")
        try:
            self.assertEqual(norn_sdcache.card_roots([t + "/card/g", t + "/in/g"]), [t + "/card/g"])
        finally:
            for k, v in old.items():
                os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
        sysobj = norn_sdcache.Sys()
        sysobj.meminfo = t + "/mi"
        sess = norn_sdcache.Session("steam-1", "x", [], None, sysobj=sysobj, cdir=t + "/c")
        for available, loaded, want in ((12 * GB, 0, GB), (2 * GB, 0, GB // 2), (12 * GB, GB, 0), (0, 0, 0)):
            write(t + "/mi", "MemTotal: %d kB\nMemAvailable: %d kB\n" % (15 * GB // 1024, available // 1024))
            sess.loaded = loaded
            self.assertEqual(sess.budget(), want, (available, loaded))

    def test_the_setting_is_read_from_the_files_and_the_master_switch_counts(self):
        old = {k: os.environ.get(k) for k in ("NORN_CONF", "NORN_CONF_OWNER", "NORN_SWITCH_DIR")}
        os.environ.update(NORN_CONF=self.conf, NORN_CONF_OWNER=str(os.getuid()), NORN_SWITCH_DIR=self.swdir)
        sw = "%s/%d.switches" % (self.swdir, os.getuid())
        try:
            self.write_conf("LAYOUT=scopes\n")
            self.assertFalse(gp.sd_preload_on())
            self.write_conf("LAYOUT=scopes\nSD_PRELOAD=on\n")
            self.assertTrue(gp.sd_preload_on())
            for text, want in (("SD_PRELOAD=off\n", False), ("PROTECT=off\n", False), ("PROTECT=on\n", True)):
                write(sw, text)
                os.chmod(sw, 0o644)
                self.assertEqual(gp.sd_preload_on(), want, text)
        finally:
            for k, v in old.items():
                os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)


class Scans(unittest.TestCase):
    """The card session's scans look at the pressure, and it takes no scan three minutes in."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        os.makedirs(t + "/g")
        write(t + "/g/a", "x")
        self.psi(0)
        sysobj = norn_sdcache.Sys()
        sysobj.pressure_dir = t + "/psi"
        self.events, self.lines = [], []
        io = type("Io", (), {"poll": lambda _s, timeout: self.events.pop(0)() if self.events else []})()
        self.sess = norn_sdcache.Session("steam-1", "x", [t + "/g"], io, sysobj=sysobj, cdir=t + "/c",
                                         log_fn=self.lines.append)
        self.old = norn_cache.PAUSE_GIVE_UP_S

    def tearDown(self):
        norn_cache.PAUSE_GIVE_UP_S = self.old
        self.tmp.cleanup()

    def psi(self, memory):
        write(self.tmp.name + "/psi/memory", "some avg10=%d.00 total=0\nfull avg10=0.00 total=0\n" % memory)

    def test_pressure_that_lasts_gives_the_first_scan_up_but_not_the_session(self):
        self.psi(50)
        norn_cache.PAUSE_GIVE_UP_S = 0
        self.sess.begin()
        self.assertTrue(any("scan given up (memory pressure 50%)" in l for l in self.lines), self.lines)
        self.assertEqual((self.sess.unknown, self.sess.cold, self.sess.s0), (True, False, {}))

    def test_the_scan_waits_for_the_pressure_to_pass(self):
        self.psi(50)
        self.events = [lambda: [], lambda: self.psi(0) or []]
        self.sess.begin()
        self.assertTrue(any("scan paused" in l for l in self.lines), self.lines)
        self.assertTrue(any("first scan done" in l for l in self.lines), self.lines)

    def test_no_walk_of_the_whole_game_while_playing(self):
        self.sess.begin()
        saved, calls = norn_cache.snapshot, []
        norn_cache.snapshot = lambda *a, **k: calls.append(1)
        try:
            self.sess.first_scan()
        finally:
            norn_cache.snapshot = saved
        self.assertEqual((calls, self.sess.first_done), ([], True))


class CardHour(test_cache.Base):
    """A one-hour session from the card: a start-up file that the kernel drops again long before the game exits, a file
    read late, and storage waits at the start only."""

    STARTUP, LATE = 24, 24

    def setUp(self):
        super().setUp()
        self.make("startup.bin", self.STARTUP * MIB)
        self.make("data/late.bin", self.LATE * MIB)
        self.sys.io_script = [(0, {"some": 0, "full": 0}), (100, {"some": 40_000_000, "full": 0})]
        self.psi = self.tmp.name + "/psi"
        self.pressure(0)
        self.sys.pressure = {"memory": self.psi}
        self.old = norn_cache.PAUSE_GIVE_UP_S, norn_sdcache.OTHERS

    def tearDown(self):
        norn_cache.PAUSE_GIVE_UP_S, norn_sdcache.OTHERS = self.old
        super().tearDown()

    def pressure(self, value):
        write(self.psi, "some avg10=%d.00 total=0\nfull avg10=0.00 total=0\n" % value)

    def evict(self):
        self.sys.cache.pop(self.inodes["startup.bin"], None)

    def hour(self, cls=norn_sdcache.Session, cdir="card", extra=(), start=True):
        self.cdir = self.tmp.name + "/" + cdir
        self.sys.cache.clear()                  # as after a reboot
        del self.sys.advised[:]
        self.sys.t, self.sys.io_calls = 1000.0, 0
        script = [(10, "play"), (400, self.evict), (900, self.game_loads("data/late.bin", range(self.LATE))),
                  (3600, "exit")] + list(extra)
        if start:
            script.append((20, self.game_loads("startup.bin", range(self.STARTUP))))
        io = test_cache.FakeIO(self.sys, script)
        cls("steam-1", "x", [self.root], io, self.sys, None, self.cdir, 11, self.logs.append).run()
        return norn_cache.load_profile("steam-1", self.cdir)

    def early(self, prof, rel):
        e = prof["files"].get(os.path.join(self.root, rel))
        return {v[1] for v in e["c"].values()} if e else None

    def preloaded(self, rel):
        return sum(1 for ino, _c in self.sys.advised if ino == self.inodes[rel])

    def test_the_card_session_learns_what_the_desktop_session_learns(self):
        desktop = self.hour(norn_cache.Session, "desktop")
        card = self.hour()
        for prof in (desktop, card):
            self.assertEqual((self.early(prof, "startup.bin"), self.early(prof, "data/late.bin")), ({1}, {0}))
        d, c = desktop["waits"][-1], card["waits"][-1]
        self.assertEqual((c["first3_s"], norn_cache.verdict(c["frac"]), c["cold"]),
                         (d["first3_s"], norn_cache.verdict(d["frac"]), d["cold"]))
        self.assertEqual(norn_cache.verdict(c["frac"]), "slow")
        again = self.hour(start=False, extra=[(20, self.game_loads("startup.bin", range(self.STARTUP)))])
        self.assertGreater(self.preloaded("startup.bin"), self.STARTUP // 2)
        self.assertEqual(self.early(again, "startup.bin"), {1})

    def test_only_a_bounded_number_of_other_files_is_opened(self):
        for i in range(8):
            self.make("z%d.bin" % i, MIB)
        norn_sdcache.OTHERS = 3
        sess = norn_sdcache.Session("steam-1", "x", [self.root], test_cache.FakeIO(self.sys, []), self.sys,
                                    cdir=self.tmp.name + "/c", log_fn=self.logs.append)
        sess.begin()
        sess.first_scan()
        self.assertEqual(len(sess.looked), 3)

    def test_a_first_scan_given_up_still_learns_and_counts_nothing_as_cached_before(self):
        self.pressure(50)
        norn_cache.PAUSE_GIVE_UP_S = 4
        # the start-up file is loaded while the first scan waits
        prof = self.hour(start=False, extra=[(2, "play"), (3, self.game_loads("startup.bin", range(self.STARTUP))),
                                             (30, lambda: self.pressure(0))])
        self.assertTrue(any("no first scan" in m for m in self.logs), self.logs)
        self.assertEqual(prof["sessions"], 1)
        self.assertEqual(self.early(prof, "startup.bin"), {norn_cache.PROBABLE})
        self.assertEqual(self.early(prof, "data/late.bin"), {norn_cache.PROBABLE})
        self.assertEqual((prof["waits"][-1]["cold"], prof["hits"]), (False, []))
        self.hour(start=False)
        self.assertGreater(self.preloaded("startup.bin"), self.STARTUP // 2)

    def test_a_three_minute_look_given_up_keeps_the_marks_and_the_wait_reading(self):
        before = self.hour()
        after = self.hour(extra=[(100, lambda: self.pressure(50)), (600, lambda: self.pressure(0))])
        self.assertTrue(any("scan given up" in m for m in self.logs), self.logs)
        self.assertEqual(self.early(after, "startup.bin"), {1})              # not judged late, nor unused
        score = lambda p: min(v[0] for v in p["files"][os.path.join(self.root, "startup.bin")]["c"].values())
        self.assertGreaterEqual(score(after), score(before))
        self.assertLess(after["waits"][-1]["first3_s"], 200)


class CardChild(test_cache.RealChild):
    """test_cache's real child tests again, through norn_sdcache with the Steam library on a (fake) card."""

    def setUp(self):
        super().setUp()
        t = self.tmp.name
        make_card(t + "/sys", "mmcblk0", "179:0")
        write(t + "/mounts", "/dev/mmcblk0p1 %s ext4 rw 0 0\n" % self.home)
        self.env.update(NORN_SYS=t + "/sys", NORN_MOUNTS=t + "/mounts", NORN_PRESSURE_DIR=t + "/psi")   # none: this
        # machine's own load must not decide the test

    def start(self):
        spec = json.dumps({"appid": "123"})
        pr = subprocess.Popen([sys.executable, norn_sdcache.__file__, "session", "--spec", spec], env=self.env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, close_fds=True)
        c = norn_cache.Child(pr)
        self.procs.append(c)
        c.lines = []
        return c

    def test_a_game_on_internal_storage_is_left_alone(self):
        write(self.tmp.name + "/mounts", "/dev/nvme0n1p8 %s ext4 rw 0 0\n" % self.home)
        c = self.start()
        c.close()
        self.assertEqual(c.proc.wait(30), 0)
        self.assertEqual(c.proc.stdout.read(), b"")
        self.assertFalse(os.path.isdir(self.cdir) and os.listdir(self.cdir))


if __name__ == "__main__":
    unittest.main()
