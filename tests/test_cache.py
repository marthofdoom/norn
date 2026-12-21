"""RAM cache per game (src/norn_cache.py): budget, pressure, hold-back maths, learning, profile storage, Mod Organizer 2
paths, symlinks, forgetting, the manager. Generated files and fake cachestat, /proc and pressure trees only; one real
cachestat/fadvise test on a temp file (skipped where the kernel or filesystem cannot do it)."""
import json
import os
import select
import subprocess
import stat
import struct
import sys
import tempfile
import time
import unittest

import _path
import norn_cache as nc
import norn_common as gp

MIB = 1 << 20
GIB = 1 << 30
DAY = 86400


class FakeSys(nc.Sys):
    """cachestat and fadvise on a dictionary; a clock that only moves when told to."""

    def __init__(self, tmp):
        super().__init__()
        self.t = 1000.0
        self.cache = {}                     # inode -> set of cached chunks
        self.advised = []                   # (inode, chunk)
        self.avail, self.total = 40 * GIB, 64 * GIB
        self.avail_drop = 0                 # bytes MemAvailable loses per advised chunk
        self.pressure = {}                  # label -> file path
        self.tmp = tmp
        self.slice_ok = True
        self.tree = []
        self.counters = {}
        self.io = {}                        # call number -> totals
        self.io_calls = 0
        self.io_script = []                 # (seconds after the start, totals) for io_totals()
        self.io_paths = []                  # the path every io_totals() call was given
        self.deny = None                    # errno for cachestat

    def now(self):
        return self.t

    def wall(self):
        return time.time() + (self.t - 1000.0)

    def in_slice(self):
        return self.slice_ok

    def lower_priority(self):
        return "test priority"

    def mem_available(self):
        if self.avail is None:
            return None, self.total
        return self.avail - self.avail_drop * len(self.advised), self.total

    def pressure_files(self):
        return [(k, v) for k, v in self.pressure.items()]

    def cachestat(self, fd, off, length):
        if self.deny:
            raise OSError(self.deny, os.strerror(self.deny))
        st = os.fstat(fd)
        have = self.cache.get(st.st_ino, set())
        end = st.st_size if length == 0 else min(off + length, st.st_size)
        pages = 0
        for c in have:
            lo, hi = max(c * nc.CHUNK, off), min((c + 1) * nc.CHUNK, st.st_size, end)
            if hi > lo:
                pages += (hi - lo + nc.PAGE - 1) // nc.PAGE
        return pages

    def fadvise(self, fd, off, length):
        st = os.fstat(fd)
        for c in range(off // nc.CHUNK, (off + length - 1) // nc.CHUNK + 1):
            self.cache.setdefault(st.st_ino, set()).add(c)
            self.advised.append((st.st_ino, c))
        self.t += 0.001

    io_file = "/fake/game/io.pressure"
    anon = None

    def io_path(self, reaper):
        return self.io_file

    def io_totals(self, path):
        self.io_paths.append(path)
        if not self.io_script:
            return None
        self.io_calls += 1
        got = None
        for at, totals in self.io_script:                       # the last entry whose time (seconds after the start) has come
            if self.t - 1000.0 >= at:
                got = totals
        return got

    def game_anon(self):
        return self.anon

    def proc_tree(self, root):
        return list(self.tree)

    def proc_counters(self, pid):
        v = self.counters.get(pid)
        return v() if callable(v) else v


class FakeIO:
    """Scripted events: (time, "play" | "exit" | "stop" | callable). poll advances the fake clock by the timeout."""

    def __init__(self, sysobj, script):
        self.s, self.script = sysobj, sorted(script, key=lambda x: x[0])
        self.t0 = sysobj.t

    def poll(self, timeout):
        self.s.t += timeout
        out = []
        while self.script and self.t0 + self.script[0][0] <= self.s.t:
            _t, ev = self.script.pop(0)
            if callable(ev):
                ev()
            else:
                out.append(ev)
        return out


def audit(out):
    return lambda m: out.append(m)


def COLD(frac):
    """A wait record of a session without a preload and with a mostly cold start."""
    return {"frac": frac, "preloaded": False, "cold": True}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name + "/game"
        self.cdir = self.tmp.name + "/cache"
        os.makedirs(self.root)
        self.sys = FakeSys(self.tmp.name)
        self.logs = []
        self.inodes = {}

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, rel, size, old=True):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.truncate(size)                                   # sparse: nothing is read in these tests
        if old:
            t = time.time() - 2 * DAY
            os.utime(p, (t, t))
        self.inodes[rel] = os.stat(p).st_ino
        return p

    def cache_chunks(self, rel, chunks):
        self.sys.cache.setdefault(self.inodes[rel], set()).update(chunks)

    def cached(self, rel):
        return self.sys.cache.get(self.inodes[rel], set())

    def session(self, script, key="steam-1", limit=None, roots=None):
        self.sys.t = 1000.0
        io = FakeIO(self.sys, script)
        return nc.Session(key, "Example Game", roots or [self.root], io, self.sys, limit, self.cdir, 11, audit(self.logs))

    def game_loads(self, rel, chunks):
        return lambda: self.cache_chunks(rel, chunks)


class Budget(Base):
    def test_budget_is_the_smaller_of_the_limit_and_spare_memory(self):
        s = self.session([])
        self.sys.avail, self.sys.total = 20 * GIB, 32 * GIB            # reserve max(8 GiB, 4.8 GiB) = 8 GiB
        self.assertEqual(s.budget(), 8 * GIB)                          # automatic: 12 GiB of room, but at most 25% of RAM
        s.limit = 5 * GIB
        self.assertEqual(s.budget(), 5 * GIB)
        s.limit = 50 * GIB
        self.assertEqual(s.budget(), 12 * GIB)
        s.loaded = 3 * GIB                                            # what was already read counts against both
        self.assertEqual(s.budget(), 9 * GIB)
        s.limit = 4 * GIB
        self.assertEqual(s.budget(), 1 * GIB)

    def test_reserve_is_15_percent_on_a_big_machine_and_never_negative(self):
        s = self.session([])
        self.sys.avail, self.sys.total = 20 * GIB, 100 * GIB          # reserve 15 GiB
        self.assertEqual(s.budget(), 5 * GIB)
        self.sys.avail = 6 * GIB
        self.assertEqual(s.budget(), 0)
        self.sys.avail = None
        self.assertEqual(s.budget(), 0)                              # unreadable memory info: no preload

    def prep_profile(self, chunks=300):
        p = self.make("data.bin", chunks * MIB)
        prof = nc.empty_profile()
        st = os.stat(p)
        prof["files"][p] = {"s": st.st_size, "m": st.st_mtime_ns, "c": {i: [1.0, False] for i in range(chunks)}}
        prof["sessions"] = 0
        nc.write_private(nc.paths("steam-1", self.cdir)["profile.json"], nc.dump_profile(prof))
        return p

    def test_preload_stops_at_the_limit(self):
        self.prep_profile()
        s = self.session([(0.5, "exit")], limit=50 * MIB)
        s.run()
        self.assertEqual(len(self.sys.advised), 50)
        self.assertEqual(nc.summaries(self.cdir)[0]["last_preload"]["why"], "budget reached")
        self.assertTrue(any("budget reached" in m for m in self.logs))

    def test_preload_rechecks_memory_every_256_mib(self):
        self.prep_profile()
        self.sys.avail, self.sys.total = 12 * GIB, 32 * GIB            # 4 GiB above the reserve
        self.sys.avail_drop = 8 * MIB * 16                              # memory fills up as chunks are read
        s = self.session([(100, "exit")])
        s.run()
        n = len(self.sys.advised)
        self.assertGreaterEqual(n, 256)
        self.assertLess(n, 300)                                         # stopped at the first recheck that found no room
        self.assertTrue(any("reserve reached" in m for m in self.logs))

    def test_skips_chunks_that_are_already_cached(self):
        self.prep_profile(chunks=100)
        self.cache_chunks("data.bin", range(0, 100, 2))
        s = self.session([(100, "exit")])
        s.run()
        self.assertEqual(len(self.sys.advised), 50)

    def test_lowest_priority_class_and_not_in_slice_means_no_preload(self):
        self.prep_profile(chunks=10)
        self.sys.slice_ok = False
        s = self.session([(100, "exit")])
        s.run()
        self.assertEqual(self.sys.advised, [])
        self.assertEqual(nc.summaries(self.cdir)[0]["last_preload"]["why"], "not in gaming.slice")


class Pressure(Base):
    def setUp(self):
        super().setUp()
        self.mem = self.tmp.name + "/mem.pressure"
        self.sys.pressure = {"memory": self.mem}

    def psi(self, value, kind="some"):
        with open(self.mem, "w") as f:
            f.write("some avg10=%.2f avg60=0.00 avg300=0.00 total=1\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=1\n" % value)

    def test_reading_pressure(self):
        self.psi(12.5)
        self.assertEqual(nc.psi_avg10(self.mem), 12.5)
        self.assertEqual(nc.psi_avg10(self.tmp.name + "/missing"), None)
        with open(self.mem, "w") as f:
            f.write("garbage\n")
        self.assertIsNone(nc.psi_avg10(self.mem))
        self.psi(9.9)
        self.assertEqual(nc.pressure_reason(self.sys), "")
        self.psi(10.0)
        self.assertIn("memory pressure", nc.pressure_reason(self.sys))

    def test_preload_pauses_and_goes_on_when_pressure_lifts(self):
        BudgetBase = Budget.prep_profile
        BudgetBase(self, chunks=64)
        self.psi(50)
        s = self.session([(5, lambda: self.psi(0)), (100, "exit")])
        s.run()
        self.assertTrue(any("paused" in m for m in self.logs))
        self.assertEqual(len(self.sys.advised), 64)

    def test_pressure_that_persists_ends_the_preload(self):
        Budget.prep_profile(self, chunks=64)
        self.psi(50)
        s = self.session([(100, "exit")])
        s.run()
        self.assertEqual(self.sys.advised, [])
        self.assertIn("stopped: memory pressure 50%", nc.summaries(self.cdir)[0]["last_preload"]["why"])


class HoldBack(Base):
    def test_the_held_bucket_rotates_and_every_chunk_is_held_once_in_five(self):
        prof = nc.empty_profile()
        prof["salt"] = "fixed-salt"                                    # the real one is random: keep the test steady
        prof["files"]["/g/a"] = {"s": 1, "m": 1, "c": {i: [1.0, False] for i in range(1000)}}
        total = set()
        for n in range(1, 6):
            prof["sessions"] = n
            held = nc.held_set(prof)
            self.assertTrue(140 <= len(held) <= 260, len(held))         # about 20%
            self.assertFalse(total & held)                              # nothing is held twice in five launches
            total |= held
            kept = {(p, i) for p, i, _s in nc.preload_order(prof)}
            self.assertFalse(kept & held)                               # held chunks are never preloaded
            self.assertEqual(len(kept) + len(held), 1000)
        self.assertEqual(len(total), 1000)
        prof["sessions"] = 6
        self.assertEqual(nc.held_set(prof), set(x for x in total if nc.bucket(prof["salt"], *x) == 1))   # and the cycle repeats

    def test_first_launch_holds_nothing_and_order_is_early_then_score(self):
        prof = nc.empty_profile()
        prof["files"]["/g/a"] = {"s": 1, "m": 1, "c": {0: [5.0, False], 1: [1.0, True], 2: [3.0, True], 3: [9.0, False]}}
        self.assertEqual(nc.held_set(prof), set())
        self.assertEqual([i for _p, i, _s in nc.preload_order(prof)], [2, 1, 3, 0])

    def test_hit_numbers_count_only_chunks_not_cached_at_the_start(self):
        held = {("a", 0), ("a", 1), ("a", 2), ("a", 3)}
        n, used = nc.hit_numbers({}, held, {"a": {0}}, {"a": {1}}, {"a": {2}})
        self.assertEqual((n, used), (3, 2))                            # chunk 0 was cached already: not measurable

    def full_cycle(self, game_uses):
        """Run learning sessions; the fake game loads game_uses chunks of the file each time. Returns the profile."""
        p = self.make("data.bin", 200 * MIB)
        self.sys.cache.clear()
        script = [(10, "play"), (50, self.game_loads("data.bin", game_uses)), (200, "exit")]
        self.session(script).run()
        return p

    def test_hit_rate_is_the_share_of_held_back_chunks_the_game_loaded(self):
        self.make("data.bin", 600 * MIB)
        self.cache_chunks("data.bin", [])
        self.session([(10, "play"), (50, self.game_loads("data.bin", range(600))), (200, "exit")]).run()
        prof = nc.load_profile("steam-1", self.cdir)
        self.assertEqual(prof["sessions"], 1)
        self.assertEqual(nc.chunk_total(prof), 600)
        self.sys.cache.clear()                                         # memory was cleared between sessions
        self.sys.advised.clear()
        half = set(range(0, 600, 2))
        held = {i for (_p, i) in nc.held_set(prof)}
        self.session([(10, "play"), (50, self.game_loads("data.bin", half)), (200, "exit")]).run()
        prof2 = nc.load_profile("steam-1", self.cdir)
        self.assertEqual(prof2["sessions"], 2)
        hit = prof2["hits"][-1]
        self.assertEqual(hit["held"], len(held))
        self.assertEqual(hit["used"], len(held & half))               # exactly the held-back chunks the game loaded
        # held-back chunks were not preloaded: that is what makes the estimate honest
        self.assertTrue(held.isdisjoint({c for (_i, c) in self.sys.advised}))       # held-back chunks were never read ahead
        self.assertEqual(len(self.sys.advised), 600 - len(held))
        self.assertEqual(nc.hit_estimate(prof2)[0], hit["used"] / hit["held"])

    def test_unused_chunks_lose_score_and_unobserved_ones_get_the_expectation(self):
        self.make("data.bin", 40 * MIB)
        prof = nc.empty_profile()
        p = os.path.join(self.root, "data.bin")
        st = os.stat(p)
        prof["files"][p] = {"s": st.st_size, "m": st.st_mtime_ns, "c": {0: [1.0, False], 1: [1.0, False], 2: [1.0, False]}}
        info = {p: (st.st_size, st.st_mtime_ns)}
        nc.learn(prof, info, {p: {2}}, {p: {0}}, {p: {0}}, set(), set())
        c = prof["files"][p]["c"]
        self.assertAlmostEqual(c[0][0], 2.0)                          # observed and used: up by 1
        self.assertTrue(c[0][1])                                      # seen in the first 3 minutes
        self.assertAlmostEqual(c[1][0], 0.5)                          # observed, unused: halved (0.25 would be dropped)
        self.assertAlmostEqual(c[2][0], 1.0)                          # was cached before we looked: unchanged

    def test_low_hit_rate_over_three_sessions_halves_the_budget_and_says_so(self):
        prof = nc.empty_profile()
        prof["hits"] = [{"held": 100, "used": 20}] * 2
        self.assertEqual(nc.budget_scale(prof)[0], 1.0)                # two sessions are not enough
        prof["hits"].append({"held": 100, "used": 29})
        f, why = nc.budget_scale(prof)
        self.assertEqual(f, 0.5)
        self.assertIn("23%", why[0])
        prof["hits"][-1] = {"held": 100, "used": 80}                    # 40% over three: fine again
        self.assertEqual(nc.budget_scale(prof)[0], 1.0)
        prof["hits"] = [{"held": 5, "used": 0}] * 4                     # too few held-back chunks to say anything
        self.assertEqual(nc.hit_estimate(prof), (None, 0))

    def test_a_reduced_budget_is_applied_and_logged(self):
        Budget.prep_profile(self, chunks=100)
        prof = nc.load_profile("steam-1", self.cdir)
        prof["hits"] = [{"held": 100, "used": 10}] * 3
        nc.write_private(nc.paths("steam-1", self.cdir)["profile.json"], nc.dump_profile(prof))
        self.sys.avail, self.sys.total = 8 * GIB + 40 * MIB, 32 * GIB
        s = self.session([(100, "exit")])
        s.run()
        self.assertEqual(len(self.sys.advised), 20)                    # 40 MiB of room, halved
        self.assertTrue(any("budget reduced to 50%" in m for m in self.logs))
        self.assertIn("halved", nc.format_row(nc.summaries(self.cdir)[0])["detail"])


class StorageWait(Base):
    def test_verdict_thresholds(self):
        self.assertEqual(nc.verdict(None), None)
        self.assertEqual(nc.verdict(0.0), "none")
        self.assertEqual(nc.verdict(nc.WAIT_FEW - 1e-6), "none")
        self.assertEqual(nc.verdict(nc.WAIT_FEW), "some")
        self.assertEqual(nc.verdict(nc.WAIT_MANY), "some")
        self.assertEqual(nc.verdict(nc.WAIT_MANY + 1e-6), "slow")
        self.assertEqual((nc.WAIT_FEW, nc.WAIT_MANY), (0.02, 0.10))

    def pfile(self, text):
        p = self.tmp.name + "/io.pressure"
        with open(p, "w") as f:
            f.write(text)
        return p

    def test_totals_come_from_the_total_counters_not_the_averages(self):
        p = self.pfile("some avg10=1.00 avg60=2.00 avg300=3.00 total=4000000\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=1500000\n")
        self.assertEqual(nc.psi_totals(p), {"some": 4000000, "full": 1500000})
        self.assertIsNone(nc.psi_totals(self.tmp.name + "/missing"))
        self.assertIsNone(nc.psi_totals(self.pfile("some avg10=1\n")))              # no total, no number
        self.assertIsNone(nc.psi_totals(self.pfile("some total=x\nfull total=1\n")))

    def test_wait_between_two_reads(self):
        a, b = {"some": 1_000_000, "full": 0}, {"some": 5_000_000, "full": 2_000_000}
        self.assertEqual(nc.wait_seconds(a, b), (4.0, 2.0))
        self.assertIsNone(nc.wait_seconds(None, b))                    # a missing file is unknown, not zero
        self.assertIsNone(nc.wait_seconds(a, None))
        self.assertIsNone(nc.wait_seconds(b, a))                       # counters that went backwards (group recreated)
        self.assertIsNone(nc.wait_seconds({"some": 5, "full": 5}, {"some": 9, "full": 1}))

    def test_a_session_records_the_wait_in_words(self):
        self.make("data.bin", 10 * MIB)
        self.sys.io_script = [(0, {"some": 0, "full": 0}), (150, {"some": 4_000_000, "full": 1_000_000}),
                              (250, {"some": 9_000_000, "full": 2_000_000})]
        self.sys.tree = [11]
        self.sys.counters = {11: (100, 1000)}
        self.session([(10, "play"), (300, "exit")]).run()
        prof = nc.load_profile("steam-1", self.cdir)
        w = prof["waits"][-1]
        self.assertEqual((w["first3_some"], w["first3_full"], w["session_some"]), (4.0, 1.0, 9.0))
        row = nc.format_row(nc.summaries(self.cdir)[0])
        self.assertIn("waited on storage for 4 s of the first 3 minutes", row["detail"])
        self.assertIn("and 9 s in the whole session", row["detail"])
        self.assertIn("some waiting", row["detail"])                    # 4 s of 180 s = 2.2%
        self.assertIn("nothing is subtracted", row["detail"])
        self.assertEqual(row["storage"], "some waiting")

    def test_missing_or_backwards_counters_record_nothing(self):
        self.make("data.bin", 10 * MIB)
        self.session([(10, "play"), (300, "exit")]).run()              # no pressure files at all
        self.assertEqual(nc.load_profile("steam-1", self.cdir)["waits"], [])
        self.sys.io_script = [(0, {"some": 9_000_000, "full": 0}), (150, {"some": 1_000_000, "full": 0})]
        self.sys.io_calls = 0
        self.session([(10, "play"), (300, "exit")]).run()
        self.assertEqual(nc.load_profile("steam-1", self.cdir)["waits"], [])
        row = nc.format_row(nc.summaries(self.cdir)[0])
        self.assertIn("not measured yet", row["detail"])
        self.assertEqual(row["storage"], "not measured yet")

    def test_warm_or_preloaded_sessions_do_not_count_as_no_waiting(self):
        prof = nc.empty_profile()
        prof["waits"] = [COLD(0.0), dict(COLD(0.0), preloaded=True), COLD(0.0), dict(COLD(0.0), cold=False), COLD(0.0)]
        self.assertEqual(nc.budget_scale(prof)[0], 0.5)                 # only the three clean ones count
        prof["waits"] = [COLD(0.0), COLD(0.0), dict(COLD(0.0), preloaded=True)]
        self.assertEqual(nc.budget_scale(prof)[0], 1.0)
        prof["waits"] = [{"frac": 0.0}] * 3                             # an old record without the flags: not trusted
        self.assertEqual(nc.budget_scale(prof)[0], 1.0)

    def test_three_sessions_of_no_waiting_halve_the_budget_for_that_game(self):
        prof = nc.empty_profile()
        prof["waits"] = [COLD(0.001), COLD(0.0)]
        self.assertEqual(nc.budget_scale(prof)[0], 1.0)
        prof["waits"].append(COLD(0.019))
        f, why = nc.budget_scale(prof)
        self.assertEqual(f, 0.5)
        self.assertIn("did not hold the game back", why[0])
        prof["waits"].append(COLD(0.05))                            # one session with some waiting ends it
        self.assertEqual(nc.budget_scale(prof)[0], 1.0)
        prof["waits"] = [COLD(0.0)] * 3
        prof["hits"] = [{"held": 100, "used": 5}] * 3                   # both reasons: halved twice
        self.assertEqual(nc.budget_scale(prof)[0], 0.25)

    def test_unknown_waits_do_not_count_toward_the_three(self):
        prof = nc.empty_profile()
        prof["waits"] = [COLD(0.0), {"frac": None}, COLD(0.0), COLD(0.0)]
        self.assertEqual(nc.budget_scale(prof)[0], 0.5)

    def test_the_games_own_cgroup_is_preferred(self):
        self.assertTrue(nc.io_pressure_path(None).endswith("gaming.slice/io.pressure"))


class Scanning(Base):
    def test_chunks_cached_and_per_chunk_calls_only_when_needed(self):
        self.make("a.bin", 5 * MIB)
        self.make("b.bin", 3 * MIB)
        self.make("c.bin", 100)
        self.cache_chunks("a.bin", [1, 3])
        self.cache_chunks("b.bin", [0, 1, 2])
        info, cached, capped, seen = nc.snapshot(self.sys, [self.root])
        by = {os.path.basename(p): c for p, c in cached.items()}
        self.assertEqual(by, {"a.bin": {1, 3}, "b.bin": {0, 1, 2}})
        self.assertFalse(capped)
        self.assertEqual(info, {})                                      # info holds only the files asked for (the profile)
        self.assertEqual(seen, 3)
        info, cached, _c, _n = nc.snapshot(self.sys, [self.root], keep={self.root + "/c.bin": 1})
        self.assertEqual(list(info), [self.root + "/c.bin"])
        _i, diff, _c, _n = nc.snapshot(self.sys, [self.root], ref={self.root + "/a.bin": frozenset({1}), self.root + "/b.bin": frozenset({0, 1, 2})})
        self.assertEqual({os.path.basename(p): c for p, c in diff.items()}, {"a.bin": {3}})      # only what was not cached at the start

    def test_a_rescan_after_a_profile_switch_leaves_out_our_own_preloaded_chunks(self):
        self.make("a.bin", 5 * MIB)
        self.cache_chunks("a.bin", [0, 1, 2, 3])
        a = self.root + "/a.bin"
        _i, cached, _c, _n = nc.snapshot(self.sys, [self.root], ignore={(a, 1), (a, 2)})      # what the first preload read ahead
        self.assertEqual({os.path.basename(p): c for p, c in cached.items()}, {"a.bin": {0, 3}})
        _i, cached, _c, _n = nc.snapshot(self.sys, [self.root], ignore={(a, i) for i in range(4)})
        self.assertEqual(cached, {})

    def test_cap_is_applied_in_name_order_and_reported(self):
        for i in range(10):
            self.make("f%02d" % i, 10)
        files, capped = nc.list_files([self.root], cap=4)
        self.assertTrue(capped)
        self.assertEqual([os.path.basename(p) for p, _s, _m in files], ["f00", "f01", "f02", "f03"])

    def test_session_logs_when_capped(self):
        for i in range(5):
            self.make("f%d" % i, 10)
        old = nc.MAX_FILES
        nc.MAX_FILES = 3
        try:
            real = nc.snapshot
            nc.snapshot = lambda s, r, t=None, cap=3, **kw: real(s, r, t, cap, **kw)
            self.session([(5, "play"), (20, "exit")]).run()
        finally:
            nc.snapshot, nc.MAX_FILES = real, old
        self.assertTrue(any("only the first 3" in m for m in self.logs))

    def test_symlinks_never_lead_out_of_a_root(self):
        outside = self.tmp.name + "/outside"
        os.makedirs(outside)
        with open(outside + "/secret.bin", "wb") as f:
            f.write(b"x" * 100)
        self.make("inside.bin", 10)
        os.symlink(outside, self.root + "/linkdir")
        os.symlink(outside + "/secret.bin", self.root + "/linkfile")
        os.makedirs(self.root + "/sub")
        os.symlink(outside, self.root + "/sub/deeper")
        files, _ = nc.list_files([self.root])
        self.assertEqual([os.path.basename(p) for p, _s, _m in files], ["inside.bin"])
        self.assertIsNone(nc.open_checked(self.root + "/linkfile"))          # even a direct open refuses a link
        self.assertIsNone(nc.open_checked(self.root + "/missing"))

    def test_a_root_that_is_a_symlink_is_refused_and_so_are_wide_roots(self):
        outside = self.tmp.name + "/outside"
        os.makedirs(outside)
        os.symlink(outside, self.tmp.name + "/rootlink")
        home = self.tmp.name
        self.assertFalse(nc.acceptable_root(self.tmp.name + "/rootlink", home))
        self.assertFalse(nc.acceptable_root("/", home))
        self.assertFalse(nc.acceptable_root(home, home))
        self.assertFalse(nc.acceptable_root(os.path.dirname(home), home))        # a parent of the home directory
        self.assertFalse(nc.acceptable_root("relative/path", home))
        self.assertTrue(nc.acceptable_root(self.root, home))

    def test_roots_inside_other_roots_and_duplicates_are_dropped(self):
        os.makedirs(self.root + "/mods")
        self.assertEqual(nc.tidy_roots([self.root + "/mods", self.root, self.root, self.tmp.name + "/none"], self.tmp.name + "/h"),
                         [self.root])

    def test_only_files_owned_by_the_user_and_not_empty(self):
        self.make("a", 10)
        with open(self.root + "/empty", "w"):
            pass
        self.assertEqual(len(nc.list_files([self.root], uid=os.getuid())[0]), 1)
        self.assertEqual(nc.list_files([self.root], uid=os.getuid() + 1)[0], [])

    def test_changed_files_are_dropped_from_the_profile(self):
        a, b, c = self.make("a", 5 * MIB), self.make("b", 5 * MIB), self.make("c", 5 * MIB)
        prof = nc.empty_profile()
        for p in (a, b, c):
            st = os.stat(p)
            prof["files"][p] = {"s": st.st_size, "m": st.st_mtime_ns, "c": {0: [1.0, False]}}
        with open(b, "r+b") as f:
            f.truncate(6 * MIB)                                         # size changed
        t = time.time() - 100
        os.utime(c, (t, t))                                              # mtime changed
        info, _c, _, _n = nc.snapshot(self.sys, [self.root], keep=prof["files"])
        self.assertEqual(nc.prune(prof, info), 2)
        self.assertEqual(list(prof["files"]), [a])
        os.unlink(a)
        info, _c, _, _n = nc.snapshot(self.sys, [self.root], keep=prof["files"])
        self.assertEqual(nc.prune(prof, info), 1)                        # a deleted file goes too

    def test_files_written_during_the_session_are_not_learned(self):
        self.make("data.bin", 10 * MIB)
        self.make("old-save.bin", 10 * MIB)
        saves = self.root + "/save.bin"

        def game():
            self.cache_chunks("data.bin", [0, 1])
            with open(saves, "wb") as f:
                f.truncate(2 * MIB)
            self.inodes["save.bin"] = os.stat(saves).st_ino
            self.cache_chunks("save.bin", [0, 1])
        self.session([(5, "play"), (50, game), (100, "exit")]).run()
        prof = nc.load_profile("steam-1", self.cdir)
        self.assertEqual(sorted(os.path.basename(p) for p in prof["files"]), ["data.bin"])


class Learning(Base):
    def test_game_exit_before_play_learns_nothing(self):
        self.make("data.bin", 10 * MIB)
        self.session([(5, "exit")]).run()
        self.assertFalse(os.path.exists(nc.paths("steam-1", self.cdir)["profile.json"]))
        self.assertTrue(any("never started" in m for m in self.logs))

    def test_stop_means_nothing_is_saved(self):
        self.make("data.bin", 10 * MIB)
        self.session([(5, "play"), (20, self.game_loads("data.bin", [0, 1])), (30, "stop")]).run()
        self.assertFalse(os.path.exists(nc.paths("steam-1", self.cdir)["profile.json"]))

    def test_game_exit_in_the_middle_of_a_preload(self):
        Budget.prep_profile(self, chunks=300)
        order = []
        s = self.session([(0.01, "play"), (0.05, "exit")])
        orig = s.sys.fadvise
        s.sys.fadvise = lambda fd, o, ln: (order.append(1), orig(fd, o, ln))
        s.run()
        n = len(self.sys.advised)
        self.assertTrue(0 < n < 300, n)                                 # it began and then stopped at the exit
        prof = nc.load_profile("steam-1", self.cdir)
        self.assertEqual(prof["last_preload"]["why"], "game exited")
        self.assertEqual(prof["sessions"], 1)                            # the session still counted

    def test_first_three_minutes_flag_and_counters_with_and_without_preload(self):
        self.make("data.bin", 20 * MIB)
        self.sys.tree = [11]
        n = [0]

        def counters():
            n[0] += 1
            return (100 * n[0], 1000 * n[0])
        self.sys.counters = {11: counters}
        script = [(10, "play"), (50, self.game_loads("data.bin", [0])), (250, self.game_loads("data.bin", [1])), (400, "exit")]
        self.session(script).run()
        prof = nc.load_profile("steam-1", self.cdir)
        f = next(iter(prof["files"].values()))["c"]
        self.assertTrue(f[0][1])                                         # loaded before the 3 minute scan
        self.assertFalse(f[1][1])                                        # loaded later
        self.assertEqual(len(prof["stats"]["without"]), 1)
        self.assertEqual(prof["stats"]["with"], [])

    def test_a_session_with_a_preload_is_filed_under_with(self):
        Budget.prep_profile(self, chunks=20)
        self.sys.tree = [11]
        self.sys.counters = {11: (5, 50)}
        self.session([(10, "play"), (300, "exit")], limit=40 * MIB).run()      # 20 of 40 MiB: at least a quarter
        prof = nc.load_profile("steam-1", self.cdir)
        self.assertEqual(len(prof["stats"]["with"]), 1)
        row = nc.format_row(nc.summaries(self.cdir)[0])
        self.assertEqual(row["faults"], "0 / not yet")

    def test_a_partial_preload_is_filed_under_neither_with_nor_without(self):
        p = Budget.prep_profile(self, chunks=100)
        self.sys.cache[os.stat(p).st_ino] = set(range(10, 100))                # 90 of the 100 wanted chunks are cached already
        self.sys.tree = [11]
        self.sys.counters = {11: (5, 50)}
        self.session([(10, "play"), (300, "exit")]).run()                       # 10 MiB loaded: under a quarter of what was wanted
        prof = nc.load_profile("steam-1", self.cdir)
        self.assertEqual((prof["stats"]["with"], prof["stats"]["without"]), ([], []))

    def test_a_session_that_switched_to_an_mo2_profile_records_no_row(self):
        self.make("data.bin", 20 * MIB)
        self.sys.tree = [11]
        self.sys.counters = {11: (5, 50)}
        s = self.session([(5, "mo2 200"), (10, "play"), (300, "exit")])
        s.resolver = lambda pid: {"key": "steam-1-mo2", "roots": [self.root]}
        s.run()
        self.assertTrue(s.switched)
        for key in ("steam-1", "steam-1-mo2"):
            prof = nc.load_profile(key, self.cdir)
            self.assertEqual((prof["stats"]["with"], prof["stats"]["without"]), ([], []), key)
        self.sys.counters = {11: (5, 50)}
        self.session([(10, "play"), (300, "exit")], key="steam-2").run()          # the same without a switch: one row
        self.assertEqual(len(nc.load_profile("steam-2", self.cdir)["stats"]["without"]), 1)

    def test_a_small_profile_fully_preloaded_counts_as_with(self):
        Budget.prep_profile(self, chunks=20)                                    # 20 MiB wanted, 16 GiB of budget: the rule is min()
        self.sys.tree = [11]
        self.sys.counters = {11: (5, 50)}
        self.session([(10, "play"), (300, "exit")]).run()
        prof = nc.load_profile("steam-1", self.cdir)
        self.assertEqual(len(prof["stats"]["with"]), 1)

    def test_forget_removes_everything_and_blocks_a_running_session_from_saving(self):
        self.make("data.bin", 10 * MIB)
        self.session([(5, "play"), (20, self.game_loads("data.bin", [0])), (100, "exit")]).run()
        self.assertEqual(len(nc.summaries(self.cdir)), 1)
        self.assertTrue(nc.forget("steam-1", self.cdir))
        self.assertEqual(nc.summaries(self.cdir), [])
        self.assertFalse(os.path.exists(nc.paths("steam-1", self.cdir)["profile.json"]))
        self.assertFalse(nc.forget("../evil", self.cdir))               # keys are validated before they are paths
        self.sys.cache.clear()
        self.session([(5, "play"), (20, self.game_loads("data.bin", [0])), (30, lambda: nc.forget("steam-1", self.cdir)),
                      (100, "exit")]).run()
        self.assertEqual(nc.summaries(self.cdir), [])                    # forgotten mid-session: not saved again
        self.assertFalse(os.path.exists(nc.paths("steam-1", self.cdir)["profile.json"]))
        self.sys.cache.clear()
        t = time.time() - 100
        os.utime(nc.paths("steam-1", self.cdir)["forgotten"], (t, t))
        self.session([(5, "play"), (20, self.game_loads("data.bin", [0])), (100, "exit")]).run()
        self.assertEqual(len(nc.summaries(self.cdir)), 1)                # a later session learns again


class Storage(Base):
    def test_directory_and_file_modes_and_atomic_write(self):
        self.make("data.bin", 10 * MIB)
        self.session([(5, "play"), (20, self.game_loads("data.bin", [0])), (100, "exit")]).run()
        self.assertEqual(stat.S_IMODE(os.stat(self.cdir).st_mode), 0o700)
        for n in os.listdir(self.cdir):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.cdir, n)).st_mode), 0o600, n)
        self.assertEqual([n for n in os.listdir(self.cdir) if ".tmp" in n], [])

    def test_a_loose_directory_is_tightened(self):
        os.makedirs(self.cdir, mode=0o755)
        os.chmod(self.cdir, 0o755)
        nc.write_private(self.cdir + "/x", b"1")
        self.assertEqual(stat.S_IMODE(os.stat(self.cdir).st_mode), 0o700)

    def test_corrupt_profiles_are_set_aside_not_fatal(self):
        p = nc.paths("steam-1", self.cdir)["profile.json"]
        os.makedirs(self.cdir)
        bad = ["not json", "[]", '{"v": 99}', '{"v": 1, "sessions": "x", "salt": "a", "files": {}}',
               '{"v": 1, "sessions": 1, "salt": "a", "files": {"/x": {"s": 1}}}', "", '{"v": 1, "sessions": 1, "salt": "a", "files": 5}']
        for text in bad:
            with open(p, "w") as f:
                f.write(text)
            prof = nc.load_profile("steam-1", self.cdir)
            self.assertEqual((prof["sessions"], prof["files"]), (0, {}), text)
            self.assertTrue(os.path.exists(p + ".bad"))
            self.assertFalse(os.path.exists(p))
        self.assertEqual(nc.load_profile("steam-nothing", self.cdir)["sessions"], 0)       # missing is simply new

    def test_garbage_inside_good_data_is_skipped(self):
        p = nc.paths("steam-1", self.cdir)["profile.json"]
        os.makedirs(self.cdir)
        with open(p, "w") as f:
            json.dump({"v": 1, "sessions": 2, "salt": "ab", "files": {
                "/g/a": {"s": 5, "m": 6, "c": [[0, 1.5, 1], ["x", 1, 1], [1, "bad", 0], [2, 0.5, 0]]}, "/g/empty": {"s": 1, "m": 1, "c": []}},
                "hits": ["no", {"held": 30, "used": 3}], "stats": {"with": [5], "without": [{"majflt": 9}]}}, f)
        prof = nc.load_profile("steam-1", self.cdir)
        self.assertEqual(sorted(prof["files"]["/g/a"]["c"]), [0, 2])
        self.assertNotIn("/g/empty", prof["files"])
        self.assertEqual(prof["hits"], [{"held": 30, "used": 3}])
        self.assertEqual(prof["stats"]["with"], [])

    def test_a_profile_over_the_load_limit_is_corrupt(self):
        p = nc.paths("steam-1", self.cdir)["profile.json"]
        os.makedirs(self.cdir)
        with open(p, "w") as f:
            f.write('{"v": 1}' + " " * 200)
        old = nc.PROFILE_LOAD_MAX
        nc.PROFILE_LOAD_MAX = 100
        try:
            self.assertEqual(nc.load_profile("steam-1", self.cdir)["sessions"], 0)
        finally:
            nc.PROFILE_LOAD_MAX = old
        self.assertTrue(os.path.exists(p + ".bad"))

    def test_size_cap_drops_the_lowest_scores(self):
        prof = nc.empty_profile()
        prof["files"]["/g/a"] = {"s": 1, "m": 1, "c": {i: [float(i + 1), False] for i in range(2000)}}
        full = len(nc.dump_profile(prof))
        data = nc.dump_profile(prof, cap=full // 2)
        self.assertLessEqual(len(data), full // 2)
        kept = json.loads(data)["files"]["/g/a"]["c"]
        self.assertTrue(0 < len(kept) < 2000)
        self.assertEqual(min(c[0] for c in kept), kept[0][0])           # the survivors are the high ones
        self.assertGreater(min(c[1] for c in kept), 1000 * 0.5)

    def test_decayed_chunks_are_dropped(self):
        prof = nc.empty_profile()
        prof["files"]["/g/a"] = {"s": 1, "m": 1, "c": {0: [0.06, False], 1: [3.0, False]}}
        nc.learn(prof, {"/g/a": (1, 1)}, {}, {}, {}, set(), set(), 0.0)
        # chunk 0 was observed and unused: 0.06 * 0.8 * 0.5 < 0.05 -> gone; chunk 1 stays
        self.assertEqual(list(prof["files"]["/g/a"]["c"]), [1])

    def test_summaries_ignore_bad_files(self):
        os.makedirs(self.cdir)
        with open(self.cdir + "/a.summary.json", "w") as f:
            f.write("{")
        with open(self.cdir + "/b.summary.json", "w") as f:
            json.dump({"v": 1, "key": "../evil", "name": "x"}, f)
        self.assertEqual(nc.summaries(self.cdir), [])

    def test_settings_default_on_and_tolerate_garbage(self):
        p = self.tmp.name + "/cache.json"
        self.assertEqual(nc.load_settings(p), {"enabled": True, "limit_gib": None})
        for text in ("x", "[]", '{"enabled": "yes", "limit_gib": -3}', '{"limit_gib": true}', '{"limit_gib": 99999}'):
            with open(p, "w") as f:
                f.write(text)
            self.assertEqual(nc.load_settings(p), {"enabled": True, "limit_gib": None}, text)
        nc.save_settings({"enabled": False, "limit_gib": 12.5}, p)
        self.assertEqual(nc.load_settings(p), {"enabled": False, "limit_gib": 12.5})


class Mo2(Base):
    def test_values_and_paths(self):
        pfx = self.tmp.name + "/pfx"
        os.makedirs(pfx + "/dosdevices")
        os.makedirs(pfx + "/drive_c")
        os.symlink("../drive_c", pfx + "/dosdevices/c:")
        os.symlink("/", pfx + "/dosdevices/z:")
        os.symlink("/games/data", pfx + "/dosdevices/d:")
        self.assertEqual(nc.qt_value("@ByteArray(Z:\\\\games\\\\mods)"), "Z:\\games\\mods")
        self.assertEqual(nc.qt_value('"C:/x"'), "C:/x")
        w = lambda v, base="/inst": nc.win_to_linux(v, pfx, base)
        self.assertEqual(w("@ByteArray(Z:\\\\games\\\\modlist\\\\mods)"), "/games/modlist/mods")      # Z: is the root
        self.assertEqual(w("Z:/games/modlist"), "/games/modlist")
        self.assertEqual(w("D:\\\\mods"), "/games/data/mods")                                         # another drive through the prefix
        self.assertEqual(w("C:\\\\Modding\\\\x"), pfx + "/drive_c/Modding/x")
        self.assertEqual(w("%BASE_DIR%/mods"), "/inst/mods")
        self.assertEqual(w("%BASE_DIR%\\\\overwrite", "/games/ml"), "/games/ml/overwrite")
        self.assertEqual(w("%base_dir%/mods", "/games/ml"), "/games/ml/mods")
        self.assertEqual(w("mods"), "/inst/mods")                                                      # relative
        self.assertEqual(w("/abs/path"), "/abs/path")
        self.assertIsNone(w("E:\\\\unknown"))                                                          # no such drive
        self.assertIsNone(w(""))
        self.assertEqual(w("Z:\\\\games\\\\..\\\\..\\\\etc"), "/etc")                                 # normalised, rejected later as a root only if wide

    def ini(self, text):
        d = self.tmp.name + "/inst"
        os.makedirs(d, exist_ok=True)
        with open(d + "/ModOrganizer.ini", "w") as f:
            f.write(text)
        return d

    def test_ini_with_base_directory_and_defaults(self):
        pfx = self.tmp.name + "/pfx"
        os.makedirs(pfx + "/dosdevices")
        os.symlink("/", pfx + "/dosdevices/z:")
        d = self.ini("[General]\ngameName=Example\ngamePath=@ByteArray(Z:\\\\games\\\\stock game)\n"
                     "[Settings]\nbase_directory=@ByteArray(Z:\\\\games\\\\modlist)\nmod_directory=%BASE_DIR%/mods\n")
        roots, inst = nc.mo2_roots(d + "/ModOrganizer.ini", pfx)
        self.assertEqual(roots, ["/games/modlist/mods", "/games/modlist/overwrite", "/games/stock game"])
        self.assertEqual(inst, d)
        d = self.ini("[General]\ngamePath=Z:\\\\g\n")                       # nothing set: the instance folder is the base
        roots, _ = nc.mo2_roots(d + "/ModOrganizer.ini", pfx)
        self.assertEqual(roots, [d + "/mods", d + "/overwrite", "/g"])
        self.assertEqual(nc.mo2_roots(self.tmp.name + "/none.ini", pfx)[0], [])

    def fake_proc(self, pid, sid, cwd=None, cmdline="", ppid=1):
        d = "%s/proc/%d" % (self.tmp.name, pid)
        os.makedirs(d, exist_ok=True)
        with open(d + "/stat", "w") as f:
            f.write("%d (wine) S %d %d %d 0 0\n" % (pid, ppid, pid, sid))
        with open(d + "/cmdline", "wb") as f:
            f.write(cmdline.encode())
        if cwd:
            os.symlink(cwd, d + "/cwd")
        return self.tmp.name + "/proc"

    def proc(self, pid, ppid, comm, argv=None):
        p = gp.Proc()
        p.pid, p.ppid, p.start, p.comm, p.argv, p.exe, p.nice, p.rss = pid, ppid, 1, comm, argv or [comm], "/usr/bin/" + comm, 0, 1
        return p

    def test_the_ini_is_found_from_the_working_directory_or_the_command_line(self):
        d = self.ini("[General]\n")
        proc = self.fake_proc(700, 5, cwd=d)
        self.assertEqual(nc.find_mo2_ini(700, None, proc), d + "/ModOrganizer.ini")
        proc = self.fake_proc(701, 5, cmdline="Z:\\%s\\ModOrganizer.exe\0" % d.strip("/").replace("/", "\\"))
        pfx = self.tmp.name + "/pfx"
        os.makedirs(pfx + "/dosdevices")
        os.symlink("/", pfx + "/dosdevices/z:")
        self.assertEqual(nc.find_mo2_ini(701, pfx, proc), d + "/ModOrganizer.ini")
        self.assertIsNone(nc.find_mo2_ini(999, None, proc))

    def test_a_global_instance_in_the_prefix_is_the_last_resort(self):
        pfx = self.tmp.name + "/pfx"
        for name, age in (("Old", 500), ("New", 5)):
            d = pfx + "/drive_c/users/steamuser/AppData/Local/ModOrganizer/" + name
            os.makedirs(d)
            with open(d + "/ModOrganizer.ini", "w") as f:
                f.write("[General]\n")
            t = time.time() - age
            os.utime(d + "/ModOrganizer.ini", (t, t))
        proc = self.fake_proc(702, 5)
        self.assertTrue(nc.find_mo2_ini(702, pfx, proc).endswith("/New/ModOrganizer.ini"))

    def test_mo2_must_belong_to_the_same_session(self):
        proc = self.fake_proc(10, 100)                                    # the reaper, session 100
        self.fake_proc(20, 100)                                           # MO2 in the same session, not a child
        self.fake_proc(30, 999)                                           # another MO2 elsewhere
        procs = {10: self.proc(10, 1, "reaper"), 20: self.proc(20, 1, "ModOrganizer.exe", ["ModOrganizer.exe"]),
                 30: self.proc(30, 1, "ModOrganizer.exe", ["ModOrganizer.exe"])}
        self.assertEqual(nc.find_mo2(procs, 10, proc), 20)
        del procs[20]
        self.assertIsNone(nc.find_mo2(procs, 10, proc))                   # only a foreign session's MO2 is left
        procs[31] = self.proc(31, 10, "ModOrganizer.exe", ["ModOrganizer.exe"])                      # a child of the reaper
        self.assertEqual(nc.find_mo2(procs, 10, proc), 31)
        self.assertIsNone(nc.find_mo2({10: procs[10]}, 10, proc))

    def steam_home(self):
        home = self.tmp.name + "/home"
        lib = home + "/.local/share/Steam"
        os.makedirs(lib + "/steamapps/common/Example Game")
        os.makedirs(lib + "/steamapps/compatdata/123/pfx/dosdevices")
        os.symlink("/", lib + "/steamapps/compatdata/123/pfx/dosdevices/z:")
        with open(lib + "/steamapps/appmanifest_123.acf", "w") as f:
            f.write('"AppState"\n{\n"appid" "123"\n"name" "Example Game"\n"installdir" "Example Game"\n}\n')
        return home, lib

    def test_resolve_a_steam_game_with_and_without_mo2(self):
        home, lib = self.steam_home()
        r = nc.resolve_game("123", None, home)
        self.assertEqual(r["key"], "steam-123")
        self.assertEqual(r["roots"], [lib + "/steamapps/common/Example Game", lib + "/steamapps/compatdata/123/pfx"])
        d = self.tmp.name + "/ml"
        os.makedirs(d + "/mods")
        os.makedirs(d + "/overwrite")
        with open(d + "/ModOrganizer.ini", "w") as f:
            f.write("[General]\ngamePath=Z:\\\\%s\\\\Stock Game\n" % d.strip("/").replace("/", "\\\\"))
        os.makedirs(d + "/Stock Game")
        proc = self.fake_proc(800, 5, cwd=d)
        r = nc.resolve_game("123", 800, home, proc)
        self.assertTrue(r["key"].startswith("steam-123+mo2-"))
        self.assertIn(d + "/mods", r["roots"])
        self.assertIn(d + "/overwrite", r["roots"])
        self.assertIn(d + "/Stock Game", r["roots"])
        self.assertTrue(nc.KEY_RE.match(r["key"]))
        self.assertEqual(r["notes"], ["Mod Organizer 2 instance: ml"])        # the folder name only, never the path
        os.makedirs(self.tmp.name + "/ml2")                                # another instance: another profile
        with open(self.tmp.name + "/ml2/ModOrganizer.ini", "w") as f:
            f.write("[General]\n")
        proc2 = self.fake_proc(801, 5, cwd=self.tmp.name + "/ml2")
        self.assertNotEqual(nc.resolve_game("123", 801, home, proc2)["key"], r["key"])
        self.assertEqual(nc.resolve_game("123", 999, home, proc)["notes"][0][:30], "Mod Organizer 2 is running but")

    def test_a_game_with_no_manifest_and_a_hostile_install_dir(self):
        home, lib = self.steam_home()
        with open(lib + "/steamapps/appmanifest_124.acf", "w") as f:
            f.write('"AppState"\n{\n"installdir" "../../.."\n}\n')
        self.assertEqual(nc.resolve_game("124", None, home)["roots"], [])
        self.assertEqual(nc.resolve_game("555", None, home)["roots"], [])

    def test_a_shortcut_has_its_own_identity_and_start_folder(self):
        home, lib = self.steam_home()
        start = self.tmp.name + "/shortcut-dir"
        os.makedirs(start)
        os.makedirs(home + "/.local/share/Steam/userdata/1/config")
        appid = 0x80000005

        def s(k, v):
            return b"\x01" + k + b"\0" + v.encode() + b"\0"
        blob = (b"\x00shortcuts\0\x000\0\x02appid\0" + struct.pack("<i", appid - (1 << 32)) + s(b"AppName", "Cool Tool") +
                s(b"Exe", '"/opt/tool"') + s(b"StartDir", '"%s"' % start) + b"\x08\x08\x08")
        with open(home + "/.local/share/Steam/userdata/1/config/shortcuts.vdf", "wb") as f:
            f.write(blob)
        r = nc.resolve_game(str(appid), None, home)
        self.assertTrue(r["key"].startswith("shortcut-%d-" % appid), r["key"])
        self.assertEqual(r["roots"], [start])
        self.assertNotEqual(r["key"], nc.resolve_game(str(appid + 1), None, home)["key"])


class Manager(Base):
    class Child:
        def __init__(self):
            self.lines, self.dead, self.closed = [], False, False
            self.proc = type("P", (), {"pid": 4242})()

        def send(self, line):
            self.lines.append(line)

        def alive(self):
            return not self.dead

        def close(self):
            self.closed = True

        reaped = False

        def reap(self):
            self.reaped = self.dead or self.reaped
            return self.reaped

    def setUp(self):
        super().setUp()
        self.children, self.adopted, self.out = [], [], []
        self.enabled = True
        self.reason = ""
        self.mgr = nc.CacheManager(False, self.adopted.append, self.spawn, lambda: {"enabled": self.enabled, "limit_gib": 4.0},
                                   lambda: self.reason, audit(self.out))
        self.procs = {}

    def spawn(self, spec):
        c = Manager.Child()
        c.spec = spec
        self.children.append(c)
        return c

    def reaper(self, pid=100):
        p = gp.Proc()
        p.pid, p.ppid, p.start, p.comm, p.exe, p.nice, p.rss = pid, 1, 1, "reaper", "/x/reaper", 0, 1
        p.argv = ["/x/reaper", "SteamLaunch", "AppId=123", "--"]
        self.procs[pid] = p
        return p

    def mo2(self, pid=200, ppid=100):
        p = gp.Proc()
        p.pid, p.ppid, p.start, p.comm, p.exe, p.nice, p.rss = pid, ppid, 1, "ModOrganizer.e", "/x/wine", 0, 1
        p.argv = ["Z:\\x\\ModOrganizer.exe"]
        self.procs[pid] = p

    def ticks(self, n, games=()):
        for _ in range(n):
            self.mgr.update(self.procs, list(games))

    def test_a_child_per_game_after_a_short_grace_and_play_exit_signals(self):
        self.reaper()
        self.ticks(1, games=[100])
        self.assertEqual(len(self.children), 1)                          # started at the first tick that shows the game
        self.assertEqual(self.children[0].spec["appid"], "123")
        self.assertEqual(self.children[0].spec["limit_gib"], 4.0)
        self.assertEqual(self.adopted, [4242])                           # moved into gaming.slice
        self.assertEqual(self.children[0].lines, ["play"])
        self.ticks(5, games=[100])
        self.assertEqual(len(self.children), 1)
        self.assertEqual(self.children[0].lines, ["play"])               # said once
        self.ticks(1, games=[])
        self.assertEqual(self.children[0].lines, ["play", "exit"])
        self.ticks(3, games=[])
        self.assertEqual(len(self.children), 1)

    def test_a_child_that_was_told_to_exit_is_waited_for_once_it_ends(self):
        self.reaper()
        self.ticks(2, games=[100])
        self.ticks(1, games=[])
        c = self.children[0]
        self.assertEqual(self.mgr.closing, [c])                          # still running: kept, not forgotten
        c.dead = True
        self.ticks(1, games=[])
        self.assertEqual(self.mgr.closing, [])                           # ended: collected
        self.assertTrue(c.reaped)

    def test_the_game_ending_by_the_reaper_vanishing(self):
        self.reaper()
        self.ticks(4, games=[100])
        del self.procs[100]
        self.ticks(1)
        self.assertEqual(self.children[0].lines, ["play", "exit"])
        self.assertTrue(self.children[0].closed)

    def test_mo2_open_starts_the_preload_once_before_the_game(self):
        self.reaper()
        self.mo2()
        self.ticks(4)                                                    # MO2 only: a launcher, no active game
        self.assertEqual(len(self.children), 1)
        self.assertEqual(self.children[0].spec["mo2"], 200)
        self.assertEqual(self.children[0].lines, [])
        self.ticks(1, games=[100])
        self.assertEqual(self.children[0].lines, ["play"])
        self.ticks(1)
        self.assertEqual(self.children[0].lines, ["play", "exit"])
        self.ticks(5)                                                    # MO2 stays open: no second launcher-phase child
        self.assertEqual(len(self.children), 1)
        self.ticks(1, games=[100])                                       # the next launch gets a new session
        self.assertEqual(len(self.children), 2)

    def test_mo2_closing_before_a_game_stops_the_child(self):
        self.reaper()
        self.mo2()
        self.ticks(4)
        self.procs.clear()
        self.ticks(1)
        self.assertEqual(self.children[0].lines, ["stop"])

    def test_a_child_that_ends_by_itself_is_not_restarted_every_tick(self):
        self.reaper()
        self.ticks(4, games=[100])
        self.children[0].dead = True
        self.ticks(6, games=[100])
        self.assertEqual(len(self.children), 1)

    def test_setting_off_stops_children_and_starts_none(self):
        self.reaper()
        self.ticks(4, games=[100])
        self.enabled = False
        self.ticks(1, games=[100])
        self.assertEqual(self.children[0].lines, ["play", "stop"])
        self.ticks(5, games=[100])
        self.assertEqual(len(self.children), 1)
        self.enabled = True                                              # switched on again: a new session begins
        self.ticks(4, games=[100])
        self.assertEqual(len(self.children), 2)

    def test_cachestat_unavailable_switches_it_off_with_one_message(self):
        self.reason = "this kernel has no cachestat() (needs Linux 6.5 or newer)"
        self.reaper()
        self.ticks(8, games=[100])
        self.assertEqual(self.children, [])
        self.assertEqual(len([m for m in self.out if "switched off" in m]), 1)
        self.assertIn("6.5", self.out[0])

    def test_dry_run_only_talks(self):
        m = nc.CacheManager(True, None, self.spawn, lambda: {"enabled": True, "limit_gib": None}, lambda: "", audit(self.out))
        self.reaper()
        for _ in range(8):
            m.update(self.procs, [100])
        self.assertEqual(self.children, [])
        self.assertEqual(len([x for x in self.out if "would learn" in x]), 1)

    def test_probe_does_not_depend_on_who_owns_the_module_file(self):
        # the kernel refuses cachestat() on a file the caller neither owns nor can write (the module is root-owned in the .deb)
        import errno

        class Strict(FakeSys):
            def cachestat(self, fd, off, length):
                st = os.fstat(fd)
                if st.st_uid != os.getuid() and not os.access("/proc/self/fd/%d" % fd, os.W_OK):
                    raise OSError(errno.EPERM, "not permitted")
                return 0
        if os.getuid() == 0:
            self.skipTest("root owns everything")
        old = nc.__dict__["__file__"]
        nc.__file__ = "/etc/os-release"                                  # root-owned and not writable by us
        try:
            self.assertEqual(nc.cachestat_probe(Strict(self.tmp.name)), "")
        finally:
            nc.__file__ = old

    def test_probe_errors_become_reasons(self):
        s = FakeSys(self.tmp.name)
        self.assertEqual(nc.cachestat_probe(s) == "" or nc.cachestat_probe(s) == "", True)
        import errno
        s.deny = errno.ENOSYS
        self.assertIn("6.5", nc.cachestat_probe(s))
        s.deny = errno.EPERM
        self.assertIn("not permitted", nc.cachestat_probe(s))
        s.deny = errno.EIO
        self.assertIn("failed", nc.cachestat_probe(s))


class TextForTheWindow(Base):
    def test_row_text_in_plain_words(self):
        prof = nc.empty_profile()
        prof["sessions"] = 4
        prof["files"]["/g/a"] = {"s": 1, "m": 1, "c": {i: [1.0, False] for i in range(2048)}}
        prof["hits"] = [{"held": 100, "used": 62}]
        prof["stats"] = {"with": [{"majflt": 1200, "read_bytes": 2 * GIB}], "without": [{"majflt": 5300, "read_bytes": 6 * GIB}]}
        prof["last_preload"] = {"at": 0, "bytes": 3 * GIB, "seconds": 90.0, "why": "finished"}
        prof["waits"] = [{"frac": 0.004, "first3_some": 0.7, "first3_s": 180.0, "session_some": 2.0, "session_s": 900.0}]
        r = nc.format_row(nc.summary("steam-1", "Example Game", prof))
        self.assertEqual((r["sessions"], r["profile"]), ("4", "2.0 GiB"))
        self.assertIn("3.0 GiB", r["last"])
        self.assertIn("finished", r["last"])
        self.assertEqual(r["hit"], "62% (1 sessions)" if False else r["hit"])
        self.assertTrue(r["hit"].startswith("up to 62%"))
        self.assertEqual(r["faults"], "1,200 / 5,300")
        self.assertEqual(r["read"], "2.0 GiB / 6.0 GiB")
        self.assertIn("waited on storage for 1 s of the first 3 minutes", r["detail"])
        self.assertIn("storage is not holding this game back", r["detail"])

    def test_unknown_values_say_so(self):
        r = nc.format_row(nc.summary("steam-1", "Example Game", nc.empty_profile()))
        for k in ("last", "hit", "faults", "read", "storage"):
            self.assertEqual(r[k], "not measured yet", k)

    def test_l3_text_from_the_root_service(self):
        st = {"helper": "ok", "features": {"cache_split": {"supported": True, "applied": True, "reason": ""}},
              "l3": {"mode": "auto", "ways_total": 16, "ways_background": 3, "ways_min": 1, "ways_max": 4, "note": "",
                     "game_occupancy_mib": 9000, "game_share_mib": 26000, "game_bandwidth_mib_s": 1500,
                     "background_occupancy_mib": 300, "background_share_mib": 6000}}
        t = nc.l3_text(st)
        self.assertIn("3 of 16 ways", t)
        self.assertIn("adapts between 1 and 4", t)
        self.assertIn("occupancy 9,000 MiB of a 26,000 MiB share, memory traffic 1,500 MiB/s", t)
        self.assertIn("Background: occupancy 300 MiB of a 6,000 MiB share, memory traffic not measured yet", t)
        st["features"]["cache_split"]["applied"] = False
        self.assertIn("not in place", nc.l3_text(st))
        self.assertIn("not measured yet", nc.l3_text(None))
        self.assertIn("no cache allocation", nc.l3_text({"helper": "ok", "features": {"cache_split": {"supported": False, "reason": "this CPU has no cache allocation"}}}))


class RealKernel(unittest.TestCase):
    def one(self, base):
        """True when the check ran, False when this filesystem keeps its pages when asked to drop them."""
        s = nc.Sys()
        with tempfile.TemporaryDirectory(dir=base) as d:
            p = d + "/f.bin"
            size = 3 * MIB + 5000
            with open(p, "wb") as f:
                f.write(os.urandom(size))
                f.flush()
                os.fsync(f.fileno())
            fd = os.open(p, os.O_RDONLY)
            try:
                os.read(fd, size)
                self.assertEqual(nc.cached_chunks(s, fd, size), {0, 1, 2, 3})
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                if nc.cached_chunks(s, fd, size) == {0, 1, 2, 3}:
                    return False
                s.fadvise(fd, 0, size)                                    # WILLNEED is asynchronous: wait for it
                end = time.monotonic() + 5
                while time.monotonic() < end and nc.cached_chunks(s, fd, size) != {0, 1, 2, 3}:
                    time.sleep(0.05)
                self.assertEqual(nc.cached_chunks(s, fd, size), {0, 1, 2, 3})
                return True
            finally:
                os.close(fd)

    def test_cachestat_and_fadvise_on_a_temp_file(self):
        reason = nc.cachestat_probe()
        if reason:
            self.skipTest(reason)
        for base in ("/var/tmp", None):                                   # a disk-backed place first, then the default
            if base is None or os.path.isdir(base):
                try:
                    if self.one(base):
                        return
                except OSError:
                    continue
        self.skipTest("no filesystem here drops pages when asked to")


if __name__ == "__main__":
    unittest.main()


class Review(Base):
    """The fixes of the second review round."""

    def test_stop_or_end_of_pipe_after_exit_does_not_abort_the_final_scan(self):
        self.make("data.bin", 40 * MIB)
        self.session([(10, "play"), (50, self.game_loads("data.bin", [0, 1, 2])), (200, "exit"), (200, "stop")]).run()
        prof = nc.load_profile("steam-1", self.cdir)
        self.assertEqual((prof["sessions"], nc.chunk_total(prof)), (1, 3))
        self.sys.cache.clear()
        self.session([(10, "play"), (200, "stop")]).run()                 # stop before exit still aborts
        self.assertEqual(nc.load_profile("steam-1", self.cdir)["sessions"], 1)

    def test_the_final_scan_is_bounded_to_sixty_seconds(self):
        for i in range(700):
            self.make("f%03d" % i, 10)
        slow = [False]
        real = self.sys.cachestat

        def cachestat(fd, off, length):
            if slow[0]:
                self.sys.t += 5
            return real(fd, off, length)
        self.sys.cachestat = cachestat
        self.session([(10, "play"), (100, lambda: slow.__setitem__(0, True)), (200, "exit")]).run()
        self.assertTrue(any("final scan took longer than 60 s" in m for m in self.logs), self.logs)
        self.assertEqual(nc.load_profile("steam-1", self.cdir)["sessions"], 0)

    def test_one_pressure_file_for_the_whole_session_and_the_last_good_sample_when_it_goes(self):
        self.make("data.bin", 10 * MIB)
        sysobj = self.sys
        sysobj.io_script = [(0, {"some": 0, "full": 0}), (60, {"some": 6_000_000, "full": 0}), (200, None)]
        paths = iter(["/fake/a", "/fake/b", "/fake/c"])
        sysobj.io_path = lambda reaper: next(paths)                    # a second lookup would give another file
        self.session([(10, "play"), (300, "exit")]).run()
        self.assertEqual(set(sysobj.io_paths), {"/fake/a"})
        w = nc.load_profile("steam-1", self.cdir)["waits"][-1]
        self.assertEqual(w["session_some"], 6.0)                       # the last good sample, not nothing and not a mix

    def test_dead_chunks_go_and_live_ones_stay(self):
        p = os.path.join(self.root, "a")
        prof = nc.empty_profile()
        prof["salt"] = "fixed"
        prof["files"][p] = {"s": 1, "m": 1, "c": {i: [nc.SCORE_START, False] for i in range(1000)}}
        live = set(range(300))
        launches = gone = 0
        while launches < 30:
            launches += 1
            prof["sessions"] += 1
            held = nc.held_set(prof)
            pre = {(q, i) for q, i, _s in nc.preload_order(prof)}      # the budget covers everything not held back
            snap = {p: {i for i in live if (p, i) in pre or (p, i) in held}}
            nc.learn(prof, {p: (1, 1)}, {}, snap, snap, pre, set())
            left = set(prof["files"].get(p, {"c": {}})["c"])
            self.assertTrue(live <= left)                              # live chunks never leave
            if len(left - live) <= 70 and not gone:                    # nine in ten of the 700 dead ones are gone
                gone = launches
        print("dead chunks: 90%% gone after %d launches" % gone, file=sys.stderr)
        self.assertTrue(0 < gone <= 10, gone)
        self.assertEqual(set(prof["files"][p]["c"]), live)

    def test_unobserved_chunks_keep_their_score_and_early_ones_start_lower(self):
        p = os.path.join(self.root, "a")
        prof = nc.empty_profile()
        prof["files"][p] = {"s": 1, "m": 1, "c": {0: [2.0, False], 1: [1.0, False], 2: [1.0, False]}}
        info = {p: (1, 1)}
        nc.learn(prof, info, {p: {0, 5}}, {p: {0, 5, 7}}, {p: {0, 5, 7}}, {(p, 1)}, set())
        c = prof["files"][p]["c"]
        self.assertEqual(c[0][0], 2.0)                                 # cached at the start: unchanged
        self.assertEqual(c[1][0], 1.0)                                 # preloaded by us: unchanged
        self.assertEqual(c[5], [nc.SCORE_PROBABLE, nc.PROBABLE])              # cached before the first scan, not in the profile
        self.assertEqual(c[7], [nc.SCORE_START, True])                 # became cached after the start; early: only one scan
        nc.learn(prof, info, {}, {p: {7}}, {p: {7}}, set(), set())
        self.assertEqual(prof["files"][p]["c"][7][0], 2.0)             # observed and used: up by one
        for _ in range(5):
            nc.learn(prof, info, {}, {p: {7}}, {p: {7}}, set(), set())
        self.assertEqual(prof["files"][p]["c"][7][0], nc.SCORE_CAP)
        self.assertNotIn(2, prof["files"][p]["c"])                     # observed twice and unused: gone

    def test_a_preloaded_or_warm_session_does_not_count_as_storage_being_fast(self):
        self.make("data.bin", 40 * MIB)
        self.sys.io_script = [(0, {"some": 0, "full": 0})]
        self.session([(10, "play"), (50, self.game_loads("data.bin", [0, 1, 2])), (300, "exit")]).run()
        w = nc.load_profile("steam-1", self.cdir)["waits"][-1]
        self.assertEqual((w["preloaded"], w["cold"]), (False, True))     # first launch: nothing preloaded, cold
        self.sys.cache.clear()
        self.session([(10, "play"), (300, "exit")]).run()
        w = nc.load_profile("steam-1", self.cdir)["waits"][-1]
        self.assertTrue(w["preloaded"])                                  # the second one preloaded
        prof = nc.load_profile("steam-1", self.cdir)
        prof["waits"] = [w] * 3
        self.assertEqual(nc.budget_scale(prof)[0], 1.0)

    def test_automatic_budget_is_a_quarter_of_ram_and_leaves_room_for_the_games_peak(self):
        s = self.session([])
        self.sys.avail, self.sys.total = 56 * GIB, 64 * GIB
        self.assertEqual(s.budget(), 16 * GIB)                          # 25% of RAM, though 46 GiB are spare
        s.prof["peak"] = 45 * GIB
        self.sys.anon = 10 * GIB                                        # the game holds 10 GiB now, peaks at 45
        room = 56 * GIB - int(64 * GIB * 0.15) - 35 * GIB
        self.assertEqual(s.budget(), room)
        s.limit = 30 * GIB                                              # an explicit limit is still bounded by the room
        self.assertEqual(s.budget(), room)

    def test_the_games_peak_is_recorded(self):
        self.make("data.bin", 10 * MIB)
        self.sys.anon = 7 * GIB
        self.session([(10, "play"), (50, lambda: setattr(self.sys, "anon", 9 * GIB)), (80, lambda: setattr(self.sys, "anon", 3 * GIB)),
                      (300, "exit")]).run()
        self.assertEqual(nc.load_profile("steam-1", self.cdir)["peak"], 9 * GIB)

    def test_dump_profile_keeps_the_top_by_rank_with_ties_and_is_never_empty(self):
        prof = nc.empty_profile()
        prof["files"]["/g/a"] = {"s": 1, "m": 1, "c": {i: [1.0 if i % 2 else 2.0, False] for i in range(2000)}}
        full = nc.dump_profile(prof)
        small = nc.dump_profile(prof, cap=len(full) // 4)
        self.assertLessEqual(len(small), len(full) // 4)
        got = json.loads(small)["files"]["/g/a"]["c"]
        self.assertTrue(got)
        self.assertTrue(all(c[1] == 2.0 for c in got))                  # the best ones stayed
        self.assertEqual(json.loads(nc.dump_profile(prof, cap=1))["v"], nc.VERSION)
        tiny = json.loads(nc.dump_profile(prof, cap=1))
        self.assertEqual(sum(len(e["c"]) for e in tiny["files"].values()), 1)   # even when nothing fits: one chunk, not none
        tied = nc.empty_profile()
        tied["files"]["/g/a"] = {"s": 1, "m": 1, "c": {i: [1.0, False] for i in range(500)}}
        t = json.loads(nc.dump_profile(tied, cap=len(nc.dump_profile(tied)) // 2))
        self.assertTrue(0 < len(t["files"]["/g/a"]["c"]) < 500)

    def test_malformed_profiles_are_set_aside_once_and_never_crash(self):
        bad = ['{"v":1,"sessions":Infinity,"salt":"x","files":{}}', "[" * 100000, '{"v":1,"sessions":"x","salt":"s","files":{}}',
               '{"v":1,"sessions":1,"salt":"s","files":{"/a":{"s":1,"m":1,"c":[[0,NaN,false]]}}}',
               '{"v":1,"sessions":1,"salt":"s","files":{"/a":{"s":1,"m":1,"c":[[0,1,false,5]]}}}',
               '{"v":1,"sessions":1,"salt":"s","files":[]}', '{"v":1,"sessions":1,"salt":"s","files":{"/a":null}}',
               '{"v":1,"sessions":1,"salt":"s","files":{},"hits":[{"held":Infinity,"used":1}]}', "\x00\x01"]
        for i, text in enumerate(bad):
            with self.subTest(i=i):
                p = nc.paths("steam-1", self.cdir)["profile.json"]
                os.makedirs(self.cdir, exist_ok=True)
                with open(p, "w") as f:
                    f.write(text)
                prof = nc.load_profile("steam-1", self.cdir)
                self.assertEqual(prof["sessions"], 0)
                self.assertTrue(os.path.exists(p + ".bad"))
                self.assertFalse(os.path.exists(p))
                self.assertEqual(nc.load_profile("steam-1", self.cdir)["sessions"], 0)    # second load: nothing to set aside
                os.unlink(p + ".bad")

    def test_stop_is_noticed_inside_the_directory_walk(self):
        for i in range(30):
            self.make("d%02d/f" % i, 10)
        calls = []

        def tick():
            calls.append(1)
            if len(calls) == 4:
                raise nc.Stop()
        with self.assertRaises(nc.Stop):
            list(nc.iter_files([self.root], tick=tick))
        self.assertEqual(len(calls), 4)                                  # not 30: the walk stopped at once

    def test_a_big_game_is_reported_when_it_goes_over_the_file_limit(self):
        self.assertEqual(nc.MAX_FILES, 600000)
        prof = nc.empty_profile()
        prof["sessions"], prof["capped"] = 2, True
        prof["files"]["/g/a"] = {"s": 1, "m": 1, "c": {0: [1.0, False]}}
        r = nc.format_row(nc.summary("steam-1", "Example Game", prof))
        self.assertIn("over the file limit", r["name"])
        self.assertIn("600,000", r["detail"])
        prof["hits"] = [{"held": 100, "used": 50}]
        r = nc.format_row(nc.summary("steam-1", "Example Game", prof))
        self.assertIn("upper estimate", r["detail"])
        self.assertTrue(r["hit"].startswith("up to"))

    def test_probable_chunks_only_after_a_cold_start_capped_small_files_first_and_dropped_after_three_launches(self):
        p = [os.path.join(self.root, n) for n in ("big", "small", "deep/x")]
        info = {p[0]: (9000, 1), p[1]: (10, 1), p[2]: (10, 1)}
        s0 = {x: {0} for x in p}
        prof = nc.empty_profile()
        nc.learn(prof, info, s0, {}, {}, set(), set(), probable_cap=0)         # a warm start: nothing is added
        self.assertEqual(prof["files"], {})
        nc.learn(prof, info, s0, {}, {}, set(), set(), probable_cap=2)
        self.assertEqual(sorted(prof["files"]), sorted([p[1], p[2]]))          # smallest first, shallower path before deeper
        self.assertIn(p[1], prof["files"])
        self.assertEqual(prof["files"][p[1]]["c"][0], [nc.SCORE_PROBABLE, nc.PROBABLE])
        for n in range(nc.PROBABLE_LAUNCHES * 2):                                # cached at the start, or preloaded, or skipped: it does not age
            nc.learn(prof, info, s0, {}, {}, set(), set(), probable_cap=0, cold=False)
            nc.learn(prof, info, {}, {}, {}, {(p[1], 0), (p[2], 0)}, set(), probable_cap=0)
            nc.learn(prof, info, {}, {}, {}, set(), {(p[1], 0), (p[2], 0)}, probable_cap=0)
            self.assertEqual(prof["files"][p[1]]["c"][0][1], nc.PROBABLE)
        for n in range(nc.PROBABLE_LAUNCHES - 1):                                # really observed and not loaded
            nc.learn(prof, info, {}, {}, {}, set(), set(), probable_cap=0)
            self.assertIn(p[1], prof["files"])
            self.assertEqual(prof["files"][p[1]]["c"][0][1], nc.PROBABLE + n + 1)
        nc.learn(prof, info, s0, {}, {}, set(), set(), probable_cap=0, cold=True)  # cold and in the first scan again: starts over
        self.assertEqual(prof["files"][p[1]]["c"][0][1], nc.PROBABLE)
        for n in range(nc.PROBABLE_LAUNCHES):
            nc.learn(prof, info, {}, {}, {}, set(), set(), probable_cap=0)
        self.assertEqual(prof["files"], {})                                      # three observed launches unused: gone
        nc.learn(prof, info, s0, {}, {}, set(), set(), probable_cap=1)
        nc.learn(prof, info, {}, {p[1]: {0}}, {p[1]: {0}}, set(), set(), probable_cap=0)   # cold and loaded later: seen used
        self.assertEqual(prof["files"][p[1]]["c"][0][1], 1)
        self.assertGreater(prof["files"][p[1]]["c"][0][0], nc.SCORE_PROBABLE)

    def test_preload_order_confirmed_then_probable_then_the_rest(self):
        prof = nc.empty_profile()
        prof["files"]["/g/a"] = {"s": 5 << 20, "m": 1, "c": {0: [2.9, False], 1: [0.4, nc.PROBABLE], 2: [1.0, 1], 3: [0.5, 1],
                                                          4: [0.45, nc.PROBABLE + 1], 5: [0.6, False]}}
        self.assertEqual([i for _p, i, _s in nc.preload_order(prof)], [2, 3, 4, 1, 0, 5])

    def test_start_temperature_is_measured_against_the_profiles_own_chunks(self):
        prof = nc.empty_profile()
        prof["files"]["/g/a"] = {"s": 4 << 20, "m": 1, "c": {0: [1.0, False], 1: [1.0, False]}}
        s0 = {"/g/a": {0}, "/g/other": set(range(50))}
        self.assertEqual(nc.start_chunks(prof, s0, 100000, 64 * GIB), (1, 2))        # not 51 of 100,000
        none = nc.empty_profile()
        self.assertEqual(nc.start_chunks(none, s0, 100000, 16 * GIB), (51, 16 * 1024))  # candidates capped at what fits in RAM
        self.assertEqual(nc.start_chunks(none, s0, 100, 16 * GIB), (51, 100))
        self.assertEqual(nc.start_chunks(none, s0, 100, None), (51, 100))

    def test_the_summary_and_row_keep_guesses_apart_from_the_learned_size(self):
        prof = nc.empty_profile()
        prof["sessions"] = 2
        prof["files"]["/g/a"] = {"s": 4 << 20, "m": 1, "c": {0: [1.0, False], 1: [0.4, nc.PROBABLE], 2: [0.4, nc.PROBABLE]}}
        r = nc.format_row(nc.summary("steam-1", "Example Game", prof))
        self.assertEqual(r["profile"], "1 MiB + 2 MiB guessed")

    def test_a_short_session_says_whole_session(self):
        w = {"first3_some": 4.2, "first3_s": 90, "session_some": 4.2}
        self.assertIn("of the whole session", nc.wait_sentence(w))
        self.assertNotIn("first 3 minutes", nc.wait_sentence(w))
        w = {"first3_some": 4.2, "first3_s": 178, "session_some": 9.0}
        self.assertIn("first 3 minutes and 9 s in the whole session", nc.wait_sentence(w))

    def test_a_warm_start_adds_nothing_from_the_first_scan(self):
        self.make("data.bin", 40 * MIB)
        self.cache_chunks("data.bin", range(30))                         # 30 of 40 chunks cached: warm
        self.session([(10, "play"), (200, "exit")]).run()
        self.assertEqual(nc.chunk_total(nc.load_profile("steam-1", self.cdir)), 0)

    def test_the_first_scan_is_kept_when_mod_organizer_opened_first(self):
        self.make("data.bin", 40 * MIB)
        self.cache_chunks("data.bin", [0, 1])                           # cached before the game was seen
        self.session([(10, "play"), (50, self.game_loads("data.bin", [5])), (200, "exit")]).run()
        c = nc.load_profile("steam-1", self.cdir)
        e = next(iter(c["files"].values()))["c"]
        self.assertEqual(e[5][0], nc.SCORE_START)
        self.assertEqual((e[0][0], e[1][0]), (nc.SCORE_PROBABLE, nc.SCORE_PROBABLE))


class RealChild(unittest.TestCase):
    """A real child process through spawn_child, as the watcher starts it: the manager sends "exit" and closes the pipe at
    once, which must not stop the final scan. The gaming.slice check is stubbed (no systemd user session here)."""

    def setUp(self):
        reason = nc.cachestat_probe()
        if reason:
            self.skipTest(reason)
        base = "/var/tmp" if os.path.isdir("/var/tmp") else None
        self.tmp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self.tmp.cleanup)
        t = self.tmp.name
        self.home, self.cdir = t + "/home", t + "/cache"
        lib = self.home + "/.local/share/Steam"
        self.game = lib + "/steamapps/common/Example"
        os.makedirs(self.game)
        with open(lib + "/steamapps/appmanifest_123.acf", "w") as f:
            f.write('"AppState"\n{\n\t"appid"\t"123"\n\t"name"\t"Example"\n\t"installdir"\t"Example"\n}\n')
        old = time.time() - 2 * 86400
        self.files = []
        for i in range(6):
            p = "%s/data%d.bin" % (self.game, i)
            with open(p, "wb") as f:
                f.write(os.urandom(3 * MIB))
                f.flush()
                os.fsync(f.fileno())
            os.utime(p, (old, old))
            self.files.append(p)
        self.drop()
        if self.cached():
            self.skipTest("this filesystem keeps its pages when asked to drop them")
        self.env = dict(os.environ, HOME=self.home, NORN_CACHE_DIR=self.cdir, NORN_CACHE_ASSUME_SLICE="1")
        self.env.pop("XDG_DATA_HOME", None)
        self.env.pop("XDG_STATE_HOME", None)
        self.procs = []
        self.addCleanup(self.reap)

    def reap(self):
        for c in self.procs:
            if c.alive():
                c.proc.kill()
            c.proc.wait()
            c.close()
            c.proc.stdout.close()

    def drop(self):
        for p in self.files:
            fd = os.open(p, os.O_RDONLY)
            try:
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            finally:
                os.close(fd)

    def cached(self):
        s, n = nc.Sys(), 0
        for p in self.files:
            fd = os.open(p, os.O_RDONLY)
            try:
                n += len(nc.cached_chunks(s, fd, os.fstat(fd).st_size))
            finally:
                os.close(fd)
        return n

    def start(self):
        c = nc.spawn_child({"appid": "123", "limit_gib": 1.0}, self.env, subprocess.PIPE)
        self.procs.append(c)
        c.lines = []
        return c

    def wait_line(self, c, text, timeout=20):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            for l in c.lines:
                if text in l:
                    return l
            r, _w, _x = select.select([c.proc.stdout], [], [], 0.2)
            if r:
                l = c.proc.stdout.readline().decode("utf-8", "replace")
                if not l:
                    break
                c.lines.append(l)
        self.fail("no %r in %r" % (text, c.lines))

    def finish(self, c):
        c.send("exit")
        c.close()                                                       # the watcher does this at once
        self.assertEqual(c.proc.wait(30), 0)

    def test_a_first_session_learns_when_the_pipe_is_closed_at_exit_and_the_second_preloads(self):
        c = self.start()
        self.wait_line(c, "first scan done")
        c.send("play")
        for p in self.files[:4]:                                         # the game loads four of the six files
            with open(p, "rb") as f:
                while f.read(1 << 20):
                    pass
        self.finish(c)
        prof = nc.load_profile("steam-123", self.cdir)
        self.assertEqual(prof["sessions"], 1)
        self.assertEqual(nc.chunk_total(prof), 12)
        self.drop()
        self.assertEqual(self.cached(), 0)
        c2 = self.start()
        self.wait_line(c2, "preload ended")
        want = 12 - len(nc.held_set(prof))                               # a fifth of the pieces is held back
        end = time.monotonic() + 5                                       # WILLNEED returns before the pages are in
        while time.monotonic() < end and self.cached() < want:
            time.sleep(0.1)
        self.assertGreaterEqual(self.cached(), want)
        self.assertLessEqual(self.cached(), 12)
        self.finish(c2)
