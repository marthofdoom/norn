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


class Session(norn_cache.Session):
    checked = 0.0

    def tick(self):
        """Called inside every scan: hold it while memory or storage is under pressure, give the session up if that
        lasts. A card is slow and the Deck's memory small."""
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
                raise norn_cache.Stop()
            self.pump(2)
            super().tick()          # a stop, and the final scan's time limit, still count

    def first_scan(self):
        """No rescan of the whole game three minutes in, while it is being played from the card: the session is learned
        from the first and the final scan alone."""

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
