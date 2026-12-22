"""sd_preload (the scopes layout, opt-in): the learner and preloader of norn_cache, for games on an SD card only, with a
small budget, from a low-priority scope of its own in app.slice (which nothing protects). norn-watch runs it.
"norn_sdcache.py session --spec JSON" is one game session in the child process."""
# norn-managed-file
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import norn_cache  # noqa: E402
import norn_common as gp  # noqa: E402
import norn_sd  # noqa: E402

CAP = 1 << 30           # the most that is preloaded for one session
SPARE_SHARE = 4         # and never more than this part of the available memory
CHECK_S = 1.0           # how often a scan looks at the pressure
OTHERS = 4000           # files the profile does not name that the look three minutes in opens as well
SCOPE_RE = re.compile(r"/app\.slice/norn-cache-[0-9]+\.scope$")


def scope_of(pid):
    """The game scope of a process as a cgroup path, or None."""
    cg = gp.cgroup_path(pid) if pid else None
    if not gp.in_game_scope(cg):
        return None
    return cg[:cg.index(".scope") + 6]


class Sys(norn_cache.Sys):
    """norn_cache's view of the system, without gaming.slice."""

    def __init__(self, reaper=None):
        super().__init__()
        self.scope = scope_of(reaper)
        self.pressure_dir = os.environ.get("NORN_PRESSURE_DIR") or self.pressure_dir      # test hook

    def in_slice(self):                     # "where the preload may run": our own scope, once the watcher made it
        if os.environ.get("NORN_CACHE_ASSUME_SLICE"):
            return True
        return bool(SCOPE_RE.search(gp.cgroup_path(os.getpid()) or ""))

    def pressure_files(self):
        return [("memory", self.pressure_dir + "/memory"), ("io", self.pressure_dir + "/io")]

    def io_path(self, reaper):
        scope = self.scope or scope_of(reaper)
        return gp.CG + scope + "/io.pressure" if scope else None

    def game_anon(self):
        if not self.scope:
            return None
        try:
            with open(gp.CG + self.scope + "/memory.stat") as f:
                for line in f:
                    if line.startswith("anon "):
                        return int(line.split()[1])
        except (OSError, ValueError, IndexError):
            pass
        return None


class GiveUp(norn_cache.Stop):
    """Pressure lasted: this scan is given up (the session goes on where it can)."""


class Session(norn_cache.Session):
    checked = 0.0
    unknown = False         # no first scan: what was cached before the game is not known

    def tick(self):
        """Called inside every scan: hold it while memory or storage is under pressure, give the scan up if that lasts.
        A card is slow and the Deck's memory small."""
        super().tick()
        if self.sys.now() - self.checked < CHECK_S:
            return
        since = None
        while True:
            self.checked = self.sys.now()
            why = norn_cache.pressure_reason(self.sys)
            if not why:
                return
            if since is None:
                since = self.sys.now()
                self.log("%s: scan paused (%s)" % (self.name, why))
            if self.sys.now() - since >= norn_cache.PAUSE_GIVE_UP_S:
                self.log("%s: scan given up (%s)" % (self.name, why))
                raise GiveUp()
            self.pump(2)
            super().tick()          # a stop, and the final scan's time limit, still count

    def scan_baseline(self):
        """A first scan given up does not end the session, and is not taken later either: files the game has loaded by
        then must not count as cached before it."""
        self.unknown = False
        try:
            return super().scan_baseline()
        except GiveUp:
            self.unknown = True
            self.log("%s: no first scan; what was cached before the game stays unknown" % self.name)
            info = {p: norn_cache.file_stat(p) for p in self.prof["files"]}
            return {p: st for p, st in info.items() if st}, {}, False

    def begin(self):
        super().begin()
        if self.unknown:
            self.cold = False               # neither cold nor warm is known: left out of the storage verdict

    def judge(self, s1, s2):
        """Without a first scan, everything seen cached is of unknown origin: chunks in the profile keep what they had,
        new ones are probable ones, and there is no hit rate."""
        if not self.unknown:
            return super().judge(s1, s2)
        seen = {}
        for snap in (s1, s2):
            for p, chunks in snap.items():
                seen[p] = seen.get(p, frozenset()) | chunks
        return seen, True, (0, 0)

    def first_scan(self):
        """Three minutes in: the storage wait and the counters, and a look at the profile's files and a bounded number of
        others, not the whole game (it is being played from the card)."""
        self.first_done = True
        self.c1 = self.counter_delta()
        self.io1 = self.io_now()                    # before the look: its own reading is not the game's waiting
        self.t1 = self.sys.now()
        self.s1, self.looked = {}, set()
        if self.unknown:                            # the first walk was cut short: the names are still needed
            try:
                for p, _size, _mtime in norn_cache.iter_files(self.roots, tick=self.tick):
                    self.names.setdefault(p, p)
            except GiveUp:
                return
        others = sorted((p for p in self.names if p not in self.prof["files"]), key=lambda p: (p.count("/"), p))
        if len(others) > OTHERS:                    # shallow files first, then the next lot each session
            at = self.prof["sessions"] * OTHERS % len(others)
            others = (others[at:] + others[:at])[:OTHERS]
        try:
            self.look(list(self.prof["files"]) + others)
        except GiveUp:
            self.s1, self.looked = {}, set()

    def look(self, paths):
        """What of these files is cached now and was not at the start, into s1; looked gets the files opened."""
        for k, p in enumerate(paths):
            if k % 64 == 0:
                self.tick()
            st = norn_cache.file_stat(p)
            fd = norn_cache.open_checked(p, *st) if st else None
            if fd is None:
                continue
            try:
                cached = norn_cache.cached_chunks(self.sys, fd, st[0]) - self.s0.get(p, frozenset())
            except OSError:
                continue
            finally:
                os.close(fd)
            self.looked.add(p)
            cached = {i for i in cached if (p, i) not in self.preloaded and (p, i) not in self.skipped}
            if cached:
                self.s1[p] = norn_cache.shared(cached)

    def budget(self):
        """Only spare memory: at most CAP, at most a quarter of what is available now."""
        available, _total = self.sys.mem_available()
        if available is None:
            return 0
        return int(max(min(CAP, available // SPARE_SHARE) - self.loaded, 0))


def card_roots(roots):
    present, table = norn_sd.cards(), norn_sd.mounts()
    return [r for r in roots if norn_sd.location(r, present, table) == "card"]


def child_main(spec):
    reason = norn_cache.cachestat_probe()
    if reason:
        norn_cache.log("switched off: %s" % reason)
        return 1
    appid = str(spec.get("appid", ""))
    if not re.fullmatch(r"[0-9]+", appid):
        return 1

    def resolve(mo2):
        res = norn_cache.resolve_game(appid, mo2)
        return dict(res, roots=card_roots(res["roots"]))
    res = resolve(spec.get("mo2"))
    if not res["roots"] or not norn_cache.KEY_RE.match(res["key"]):
        return 0                                        # not a game on the card
    reaper = spec.get("reaper")
    return Session(res["key"], gp.GameNames().name(appid), res["roots"], norn_cache.StdinEvents(), sysobj=Sys(reaper),
                   reaper=reaper, resolver=resolve).run()


def spawn_child(spec):
    pr = subprocess.Popen([sys.executable, os.path.realpath(__file__), "session", "--spec", json.dumps(spec)],
                          stdin=subprocess.PIPE, close_fds=True)
    return norn_cache.Child(pr)


def manager(dry, adopt):
    """norn_cache's manager with these children; the caller decides whether it is switched on."""
    return norn_cache.CacheManager(dry, adopt, spawn_child, lambda: {"enabled": True, "limit_gib": None})


def main(argv):
    if len(argv) != 3 or argv[:2] != ["session", "--spec"]:
        return 2
    try:
        spec = json.loads(argv[2])
    except ValueError:
        return 2
    return child_main(spec) if isinstance(spec, dict) else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
