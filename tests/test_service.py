"""The Watch service of the watcher (src/norn_service.py) on a PRIVATE session bus: read methods, the narrow writes and
their validation, the same-user check, and the answer of a window when nobody owns the name. Skipped without
python3-dbus, python3-gi or dbus-daemon."""
import json
import os
import tempfile
import unittest

import _path
import norn_data
import privbus

if privbus.HAVE:
    import dbus

FILES = {}


@unittest.skipUnless(privbus.HAVE, "python3-dbus, python3-gi or dbus-daemon missing")
class Service(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        t = cls.tmp.name
        cls.env = dict(NORN_CONFIG=t + "/companions.json", NORN_CACHE_CONFIG=t + "/cache.json", NORN_CACHE_DIR=t + "/cache",
                       NORN_HEALTH=t + "/health.json")
        cls.bus = privbus.PrivateBus()
        cls.proc = cls.bus.spawn("fake_watch.py", **cls.env)
        cls.data = norn_data.WatchData(cls.bus.conn)

    @classmethod
    def tearDownClass(cls):
        cls.bus.close()
        cls.tmp.cleanup()

    def setUp(self):
        for f in ("companions.json", "cache.json"):
            try:
                os.unlink(os.path.join(self.tmp.name, f))
            except OSError:
                pass

    def test_reads_are_json_and_match_what_the_tabs_show(self):
        g = self.data.games()
        self.assertEqual(g["running"], ["simhub"])                       # a set on the host side, a list here
        self.assertEqual(g["rows"][0][0], "Example Game")
        self.assertEqual(g["cstat"], "missing")
        self.assertEqual(self.data.active_games(), ["Example Game"])
        self.assertEqual(self.data.health()[0]["id"], "ntsync")
        c = self.data.cache()
        self.assertEqual(c["settings"], {"enabled": True, "limit_gib": None})
        self.assertEqual(c["rows"], [])
        self.assertEqual(self.data.processes(), [["SimHub", "/opt/simhub/SimHub"]])    # no interpreter, no bare init
        self.assertEqual(self.data.version(), norn_data.VERSION)

    def test_similar_hint(self):
        r = self.data.similar("simhu")
        self.assertFalse(r["exact"])
        self.assertEqual(r["similar"], [["SimHub", "/opt/simhub/SimHub"]])
        self.assertTrue(self.data.similar("simhub")["exact"])

    def test_companions_are_written_like_the_window_wrote_them(self):
        self.data.set_companions([{"name": " SimHub ", "match": "simhub", "enabled": False}, {"match": "/opt/x/tool"}])
        g = self.data.games()
        self.assertEqual(g["comps"], [{"name": "SimHub", "match": "simhub", "enabled": False},
                                      {"name": "/opt/x/tool", "match": "/opt/x/tool", "enabled": True}])
        self.assertEqual(g["cstat"], "ok")
        with open(self.env["NORN_CONFIG"]) as f:
            self.assertEqual(sorted(json.load(f)), ["companions"])

    def test_companion_validation(self):
        good = [{"name": "A", "match": "a"}]
        bad = [("not json", "[1"), ("not a list", '{"a":1}'), ("an interpreter", json.dumps([{"match": "python3"}])),
               ("an empty match", json.dumps([{"match": "  "}])), ("a number", json.dumps([{"match": 5}])),
               ("a control character", json.dumps([{"match": "a\u0000b"}])),
               ("a duplicate", json.dumps(good + good)), ("enabled as text", json.dumps([{"match": "a", "enabled": "no"}])),
               ("too many", json.dumps([{"match": "m%d" % i} for i in range(600)])), ("a huge text", json.dumps([{"match": "x" * 600}])),
               ("NaN", '[{"match":"a","enabled":NaN}]'), ("too big", "[" + " " * (300 << 10) + "]")]
        self.data.set_companions(good)
        for what, payload in bad:
            with self.assertRaises(norn_data.DataError, msg=what) as cm:
                self.data.call("SetCompanions", payload)
            self.assertEqual(cm.exception.kind, "invalid", what)
        self.assertEqual(self.data.games()["comps"], [{"name": "A", "match": "a", "enabled": True}])    # nothing was changed

    def test_cache_settings_and_forget(self):
        self.data.set_cache({"settings": {"enabled": False, "limit_gib": 6}})
        self.assertEqual(self.data.cache()["settings"], {"enabled": False, "limit_gib": 6.0})
        self.data.set_cache({"settings": {"enabled": True, "limit_gib": None}})
        self.assertEqual(self.data.cache()["settings"], {"enabled": True, "limit_gib": None})
        import norn_cache as nc
        d = self.env["NORN_CACHE_DIR"]
        nc.write_private(nc.paths("steam-1", d)["profile.json"], b"{}")
        self.data.set_cache({"forget": "steam-1"})
        self.assertFalse(os.path.exists(nc.paths("steam-1", d)["profile.json"]))
        self.assertTrue(os.path.exists(nc.paths("steam-1", d)["forgotten"]))

    def test_cache_validation(self):
        for what, cmd in (("two keys", {"forget": "a", "settings": {}}), ("a path as the key", {"forget": "../../x"}),
                          ("an empty key", {"forget": ""}), ("a number as the key", {"forget": 5}),
                          ("limit zero", {"settings": {"enabled": True, "limit_gib": 0}}),
                          ("limit huge", {"settings": {"enabled": True, "limit_gib": 5000}}),
                          ("limit a bool", {"settings": {"enabled": True, "limit_gib": True}}),
                          ("enabled as text", {"settings": {"enabled": "yes", "limit_gib": None}}),
                          ("an extra key", {"settings": {"enabled": True, "limit_gib": None, "x": 1}}),
                          ("nothing", {}), ("a list", [1])):
            with self.assertRaises(norn_data.DataError, msg=what) as cm:
                self.data.set_cache(cmd) if not isinstance(cmd, list) else self.data.call("SetCache", json.dumps(cmd))
            self.assertEqual(cm.exception.kind, "invalid", what)
        self.assertFalse(os.path.exists(self.env["NORN_CACHE_CONFIG"]))

    def test_only_the_same_user_may_call(self):
        # a second service that believes it runs for another user refuses every method, reads and writes alike
        bus = privbus.PrivateBus()
        try:
            bus.spawn("fake_watch.py", NORN_TEST_UID=str(os.getuid() + 1), **self.env)
            other = norn_data.WatchData(bus.conn)
            for fn in (other.games, other.health, other.cache, other.processes, other.active_games, other.version):
                with self.assertRaises(norn_data.DataError) as cm:
                    fn()
                self.assertEqual(cm.exception.kind, "accessdenied")
            with self.assertRaises(norn_data.DataError):
                other.set_companions([{"match": "a"}])
            self.assertFalse(os.path.exists(self.env["NORN_CONFIG"]))
        finally:
            bus.close()

    def test_nobody_on_the_bus_means_missing(self):
        bus = privbus.PrivateBus()
        try:
            with self.assertRaises(norn_data.WatchMissing):
                norn_data.WatchData(bus.conn).games()
        finally:
            bus.close()


@unittest.skipUnless(privbus.HAVE, "python3-dbus, python3-gi or dbus-daemon missing")
class RealWatcher(unittest.TestCase):
    def test_the_watcher_offers_the_service_and_stops_cleanly(self):
        import signal
        import subprocess
        import sys
        import time
        bus = privbus.PrivateBus()
        t = tempfile.TemporaryDirectory()
        os.mkdir(t.name + "/run")
        os.chmod(t.name + "/run", 0o700)
        env = bus.env(XDG_RUNTIME_DIR=t.name + "/run", NORN_CONFIG=t.name + "/c.json", NORN_CACHE_CONFIG=_path._iso + "/cache.json",
                      NORN_CACHE_DIR=t.name + "/cache")
        p = subprocess.Popen([sys.executable, os.path.join(_path.ROOT, "src", "norn-watch.py")], env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        try:
            data = norn_data.WatchData(bus.conn)
            end = time.monotonic() + 15
            while True:
                try:
                    self.assertEqual(data.version(), norn_data.VERSION)
                    break
                except norn_data.WatchMissing:
                    self.assertLess(time.monotonic(), end, "the service never appeared")
                    time.sleep(0.1)
            self.assertIn("rows", data.games())
            p.send_signal(signal.SIGTERM)
            self.assertEqual(p.wait(10), 0, p.stdout.read())
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
            p.stdout.close()
            bus.close()
            t.cleanup()


class Concurrent(unittest.TestCase):
    """Writers at the same time: the temp file names are unique, and the service takes turns."""

    def writers(self, fn, n=4, rounds=60):
        import threading
        errors, gate = [], threading.Barrier(n)

        def work(i):
            gate.wait()
            for k in range(rounds):
                try:
                    fn(i, k)
                except Exception as e:
                    errors.append(repr(e))
        ts = [threading.Thread(target=work, args=(i,)) for i in range(n)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        return errors

    def test_four_parallel_companion_saves(self):
        import norn_common as gp
        with tempfile.TemporaryDirectory() as t:
            path = t + "/c.json"
            errors = self.writers(lambda i, k: gp.save([{"name": "w%d" % i, "match": "w%d-%d" % (i, k), "enabled": True}], path))
            self.assertEqual(errors, [])
            self.assertEqual(len(gp.load(path)[0]), 1)
            self.assertEqual(os.listdir(t), ["c.json"])                 # no temp file left behind

    def test_four_parallel_cache_setting_saves(self):
        import norn_cache as nc
        with tempfile.TemporaryDirectory() as t:
            path = t + "/s.json"
            errors = self.writers(lambda i, k: nc.save_settings({"enabled": True, "limit_gib": i + 1}, path))
            self.assertEqual(errors, [])
            self.assertEqual(os.listdir(t), ["s.json"])
            nc.write_private(t + "/p.json", b"{}")
            self.assertEqual(self.writers(lambda i, k: nc.write_private(t + "/p.json", b'{"a":%d}' % i), rounds=30), [])

    @unittest.skipUnless(privbus.HAVE, "python3-dbus, python3-gi or dbus-daemon missing")
    def test_four_parallel_writes_over_the_bus(self):
        with tempfile.TemporaryDirectory() as t:
            env = dict(NORN_CONFIG=t + "/c.json", NORN_CACHE_CONFIG=t + "/cache.json", NORN_CACHE_DIR=t + "/cache",
                       NORN_HEALTH=t + "/h.json")
            bus = privbus.PrivateBus()
            try:
                bus.spawn("fake_watch.py", **env)
                conns = [norn_data.WatchData(bus.conn) for _ in range(4)]
                errors = self.writers(lambda i, k: conns[i].set_companions([{"match": "w%d-%d" % (i, k)}]), rounds=25)
                self.assertEqual(errors, [])
                self.assertEqual(len(conns[0].games()["comps"]), 1)
            finally:
                bus.close()

    def test_too_many_waiting_calls_are_answered_busy(self):
        import threading
        import norn_service
        svc = norn_service.WatchService.__new__(norn_service.WatchService)
        from concurrent.futures import ThreadPoolExecutor
        svc.pool = ThreadPoolExecutor(max_workers=1)
        svc.pending, svc.count_lock, svc.local = 0, threading.Lock(), threading.local()
        svc.check_caller = lambda sender: None
        svc.factory = lambda: None
        release, answers = threading.Event(), []
        try:
            for _ in range(norn_service.MAX_PENDING + 5):
                svc.run("x", lambda r: answers.append(("ok", r)), lambda e: answers.append(("err", str(e))),
                        lambda d: release.wait(5) and 1)
            busy = [a for a in answers if a[0] == "err"]
            self.assertEqual(len(busy), 5)
            self.assertIn("busy", busy[0][1])
        finally:
            release.set()
            svc.pool.shutdown(wait=True)


class Validation(unittest.TestCase):
    """The rules without a bus."""

    def test_clean_companions_keeps_only_what_load_reads(self):
        out = norn_data.clean_companions([{"name": "", "match": " x ", "enabled": True, "extra": 1}])
        self.assertEqual(out, [{"name": "x", "match": "x", "enabled": True}])

    def test_payload_limits(self):
        with self.assertRaises(ValueError):
            norn_data.parse_payload("x" * (norn_data.MAX_PAYLOAD + 1))
        self.assertEqual(norn_data.parse_payload("[1]"), [1])


if __name__ == "__main__":
    unittest.main()
