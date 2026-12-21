import importlib.util
import json
import os
import tempfile
import time
import unittest

import _path
import norn_common as gp

spec = importlib.util.spec_from_file_location("watch", os.path.join(_path.ROOT, "src", "norn-watch.py"))
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)


def fake_proc(pid, comm, start=7):
    p = gp.Proc()
    p.pid, p.ppid, p.start, p.comm, p.argv, p.exe, p.nice, p.rss = pid, 1, start, comm, [comm], "/usr/bin/" + comm, 0, 1
    return p


class WatcherState(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = self.tmp.name + "/run/registered.json"
        self.calls = []
        self.fail_register = None
        self.saved = (gp.session_bus, gp.gm_call, gp.scan, gp.load)
        gp.session_bus = lambda: object()
        gp.gm_call = self.gm_call
        gp.scan = lambda uid=None: {1: fake_proc(1, "init", 1), 50: fake_proc(50, "tool"), 99: fake_proc(99, "reaper")}
        gp.load = lambda path=None: ([{"name": "T", "match": "tool", "enabled": True}], "ok")

    def tearDown(self):
        gp.session_bus, gp.gm_call, gp.scan, gp.load = self.saved
        self.tmp.cleanup()

    def gm_call(self, bus, method, sig, args, timeout=5):
        self.calls.append((method, args[0]))
        if method == "RegisterGameByPID" and self.fail_register:
            raise self.fail_register
        return 1 if method == "QueryStatusByPID" else 0

    def saved_state(self):
        with open(self.state) as f:
            return json.load(f)

    def test_timed_out_register_is_remembered_and_cleaned_up_after_a_crash(self):
        self.fail_register = TimeoutError("timeout")
        w = watch.Watcher(False, self.state)
        w.register(w.comp_known, (50, 7), "companion T", track=True)
        self.assertEqual(self.saved_state(), [[50, 7]])
        # new process after a crash
        self.calls.clear()
        self.fail_register = None
        w2 = watch.Watcher(False, self.state)
        w2.recover()
        self.assertIn(("UnregisterGameByPID", 50), self.calls)
        self.assertEqual(self.saved_state(), [])

    def test_success_unregister_and_dead_process_update_the_file(self):
        w = watch.Watcher(False, self.state)
        w.register(w.comp_known, (50, 7), "companion T", track=True)
        self.assertEqual(self.saved_state(), [[50, 7]])
        w.unregister((50, 7), "companion")
        self.assertEqual(self.saved_state(), [])

    def test_recover_ignores_reused_pids_and_garbage(self):
        os.makedirs(os.path.dirname(self.state))
        with open(self.state, "w") as f:
            json.dump([[50, 999]], f)                       # same pid, different start time: another process
        w = watch.Watcher(False, self.state)
        w.recover()
        self.assertEqual(self.calls, [])
        with open(self.state, "w") as f:
            f.write("garbage")
        watch.Watcher(False, self.state).recover()          # must not raise

    def test_status_2_for_our_own_registration_counts_as_ours(self):
        w = watch.Watcher(False, self.state)
        w.owned.add((50, 7))
        self.gm_call = None
        gp.gm_call = lambda bus, m, sig, args, timeout=5: 2 if m == "QueryStatusByPID" else 0
        w.register(w.comp_known, (50, 7), "companion T", track=True)
        self.assertIs(w.comp_known[(50, 7)], True)
        w.register(w.comp_known, (51, 7), "other", track=True)       # registered by someone else
        self.assertIs(w.comp_known[(51, 7)], False)

    def test_failed_leftover_unregister_is_kept_and_retried(self):
        os.makedirs(os.path.dirname(self.state))
        with open(self.state, "w") as f:
            json.dump([[50, 7]], f)
        broken = [True]

        def gm(bus, method, sig, args, timeout=5):
            self.calls.append((method, args[0]))
            if method == "UnregisterGameByPID" and broken[0]:
                raise TimeoutError("busy")
            return 1 if method == "QueryStatusByPID" else 0
        gp.gm_call = gm
        w = watch.Watcher(False, self.state)
        w.recover()
        self.assertEqual(self.saved_state(), [[50, 7]])          # kept
        broken[0] = False
        w.retry[(50, 7)] = 0                                      # backoff elapsed
        w.tick()
        self.assertEqual(self.saved_state(), [])
        self.assertEqual([c for c in self.calls if c[0] == "UnregisterGameByPID"].count(("UnregisterGameByPID", 50)), 2)

    def test_interpreter_rule_is_ignored_with_one_log_line(self):
        gp.load = lambda path=None: ([{"name": "P", "match": "python3", "enabled": True}], "ok")
        lines = []
        saved = watch.log
        watch.log = lines.append
        try:
            w = watch.Watcher(True, None)
            w.tick()
            w.tick()
        finally:
            watch.log = saved
        self.assertEqual(len([l for l in lines if "interpreter" in l]), 1)

    def test_the_signal_stays_fresh_while_the_cache_process_is_moved_slowly(self):
        import norn_cache
        reaper = gp.Proc()
        reaper.pid, reaper.ppid, reaper.start, reaper.comm, reaper.exe, reaper.nice, reaper.rss = 99, 1, 7, "reaper", "/x/reaper", 0, 1
        reaper.argv = ["/x/reaper", "SteamLaunch", "AppId=123", "--"]
        gp.scan = lambda uid=None: {1: fake_proc(1, "init", 1), 99: reaper}
        sig = self.tmp.name + "/run/game-active"
        seen = []

        class Child:
            proc = type("P", (), {"pid": 4242})()
            lines = []

            def send(self, line):
                pass

            def alive(self):
                return True

            def close(self):
                pass

        w = watch.Watcher(False, self.state, sig)
        w.active_games = lambda *a: ([99], w.eligible.__setitem__((99, 7), True))[0]
        w.cache = norn_cache.CacheManager(False, w.adopt, lambda spec: Child(), lambda: {"enabled": True, "limit_gib": 1.0},
                                          lambda: "", lambda m: None)
        real = w.cache.update
        w.cache.update = lambda procs, games: (seen.append(os.path.exists(sig)), real(procs, games))[1]
        w.adopt_now = lambda pid: time.sleep(1.5)                  # a slow systemd
        t = time.monotonic()
        w.tick()
        took = time.monotonic() - t
        self.assertLess(took, 0.8)                                  # the main loop did not wait for the move
        self.assertEqual(seen, [True])                              # and the signal was written before the cache manager ran
        m0 = os.stat(sig).st_mtime_ns
        time.sleep(0.05)
        w.tick()
        self.assertGreater(os.stat(sig).st_mtime_ns, m0)            # still refreshed on the next tick, adopt still running


if __name__ == "__main__":
    unittest.main()
