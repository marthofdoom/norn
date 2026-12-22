#!/usr/bin/python3
"""Keeps Steam games and user-chosen companion apps in gaming.slice and registered with gamemode."""
# norn-managed-file
import argparse
import json
import os
import signal
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import norn_cache
import norn_common as gp
import norn_framelog
import norn_sdcache
import norn_storage
import norn_tune

INTERVAL = 3
BACKOFF = 60
LEAVE_TICKS = 2     # inactive ticks in a row before a game tree stops counting as active


def log(msg):
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


def state_path():
    """Where our own registrations are written down; None without a runtime directory."""
    d = os.environ.get("XDG_RUNTIME_DIR")
    return os.path.join(d, gp.APP_ID, "registered.json") if d else None


class Watcher:
    def __init__(self, dry, state=None, signal_file=None):
        self.dry = dry
        self.state = state if state is not None else state_path()
        self.owned = set()      # (pid, start) of companions we registered or may have registered
        self.bus = None
        self.game_known = {}    # (pid, start) -> True if we registered it
        self.comp_known = {}
        self.retry = {}         # (pid, start) -> monotonic time before which we don't try again
        self.warned = set()
        self.stop = False
        self.idle = {}          # reaper (pid, start) -> consecutive ticks its tree was not an active game
        self.active_keys = set()
        self.eligible = {}      # reaper key -> True if an active game process of its tree is in gaming.slice
        self.signal = signal_file if signal_file is not None else gp.signal_path()
        self.signalled = False
        self.scopes = False     # the scopes layout (Steam Deck), read at every tick
        self.cache = norn_cache.CacheManager(dry, self.adopt)
        self.frames = norn_framelog.Monitor(dry)
        self.sdcache = norn_sdcache.manager(dry, self.adopt_sd)      # the scopes layout only
        self.storage = norn_storage.Monitor(dry)
        self.tune = norn_tune.Tuner(dry, request=os.path.join(os.path.dirname(self.signal), norn_tune.REQUEST)
                                    if self.signal else "")
        self.frames.sink = self.tune.frames
        self.scope_dir = {}     # reaper key -> the game's scope directory, for the storage wait

    def adopt(self, pid):
        """Move a cache child process into gaming.slice so the pages it reads are charged there. The D-Bus call can take
        seconds, so it runs in its own thread: the main loop (and the game-active signal) never waits for it."""
        threading.Thread(target=self.adopt_now, args=(pid,), daemon=True, name="adopt-%d" % pid).start()

    def adopt_sd(self, pid):
        """The SD preload child: a scope of its own in app.slice with the least CPU weight, protected by nothing."""
        threading.Thread(target=self.adopt_now, args=(pid, "app.slice", [("CPUWeight", 1)]), daemon=True,
                         name="adopt-%d" % pid).start()

    def adopt_now(self, pid, target="gaming.slice", extra=()):
        import dbus
        unit = "norn-cache-%d.scope" % pid
        try:
            props = dbus.Array([("PIDs", dbus.Array([dbus.UInt32(pid)], signature="u")), ("Slice", target)]
                               + [(k, dbus.UInt64(v)) for k, v in extra], signature="(sv)")
            bus = dbus.SessionBus(private=True)              # its own connection: the main loop's is never shared
            try:
                bus.call_blocking("org.freedesktop.systemd1", "/org/freedesktop/systemd1",
                                  "org.freedesktop.systemd1.Manager", "StartTransientUnit", "ssa(sv)a(sa(sv))",
                                  (unit, "fail", props, dbus.Array([], signature="(sa(sv))")), timeout=10)
            finally:
                bus.close()
        except Exception as e:
            log("could not move the cache process %d to %s: %s (it will not preload)" % (pid, target, str(e).splitlines()[0] if str(e) else e))

    def save_state(self):
        """Atomically write the owned set so a crash cannot leave a registration behind unnoticed."""
        if self.dry or not self.state:
            return
        try:
            os.makedirs(os.path.dirname(self.state), exist_ok=True)
            tmp = "%s.tmp%d" % (self.state, os.getpid())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(sorted(self.owned), f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.state)
        except OSError as e:
            log("could not save registration state: %s" % e)

    def recover(self):
        """At start: unregister companions a previous run registered (or tried to) and may not have cleaned up.
        The loop registers them again if they still qualify. A signal file left by a crash is removed."""
        self.clear_signal()
        if self.dry or not self.state:
            return
        try:
            with open(self.state, encoding="utf-8") as f:
                old = [tuple(x) for x in json.load(f)]
        except (OSError, ValueError, TypeError):
            return
        live = {(pid, p.start) for pid, p in gp.scan().items()}
        self.owned = {k for k in old if k in live}
        self.retry_leftovers(set())
        self.save_state()

    def retry_leftovers(self, skip):
        """Unregister owned entries that are not tracked as live registrations; failures stay in the state file
        and are retried on later ticks (with the usual backoff)."""
        for k in sorted(self.owned - skip):
            if self.blocked(k):
                continue
            if not self.unregister(k, "leftover companion"):
                self.fail(k, "unregister", "will retry")

    def dbus(self):
        if self.bus is None:
            self.bus = gp.session_bus()
        return self.bus

    def blocked(self, k):
        return self.retry.get(k, 0) > time.monotonic()

    def fail(self, k, what, err):
        self.retry[k] = time.monotonic() + BACKOFF
        if (k, what) not in self.warned:
            self.warned.add((k, what))
            log("%s failed for pid %d: %s (retrying at most once a minute)" % (what, k[0], str(err).splitlines()[0] if str(err) else err))

    def register(self, known, k, name, track=False):
        """Register pid with gamemode unless already registered; remember whether it was us.
        With track, the attempt is written to the state file first: a timeout may still have registered it."""
        if k in known or self.blocked(k):
            return
        if self.dry:
            log("would register %s pid %d with gamemode" % (name, k[0]))
            return
        try:
            bus = self.dbus()
            if gp.gm_call(bus, "QueryStatusByPID", "ii", (k[0], k[0])) == 2:
                known[k] = k in self.owned      # ours if a previous run (or attempt) registered it
                return
            if track:
                self.owned.add(k)
                self.save_state()
            if gp.gm_call(bus, "RegisterGameByPID", "ii", (k[0], k[0])) == 0:
                known[k] = True
                log("registered %s pid %d with gamemode" % (name, k[0]))
            else:
                if track:
                    self.owned.discard(k)
                    self.save_state()
                self.fail(k, "register", "gamemode refused")
        except Exception as e:
            self.bus = None
            self.fail(k, "register", e)

    def unregister(self, k, name):
        if self.dry:
            log("would unregister %s pid %d" % (name, k[0]))
            return True
        try:
            gp.gm_call(self.dbus(), "UnregisterGameByPID", "ii", (k[0], k[0]))
            log("unregistered %s pid %d from gamemode" % (name, k[0]))
            if k in self.owned:
                self.owned.discard(k)
                self.save_state()
            return True
        except Exception as e:
            self.bus = None
            log("unregister pid %d failed: %s" % (k[0], str(e).splitlines()[0] if str(e) else e))
            return False

    def move(self, name, pids):
        import dbus
        unit = "norn-companion-%s-%d.scope" % (gp.slug(name), pids[0])
        target = "app.slice" if self.scopes else "gaming.slice"
        if self.dry:
            log("would move %s %s to %s as %s and set oom_score_adj 100" % (name, pids, target, unit))
            return
        keys = [(p, self.procs[p].start) for p in pids]
        try:
            props = dbus.Array([("PIDs", dbus.Array([dbus.UInt32(p) for p in pids], signature="u")),
                                ("Slice", target)], signature="(sv)")
            self.dbus().call_blocking("org.freedesktop.systemd1", "/org/freedesktop/systemd1",
                                      "org.freedesktop.systemd1.Manager", "StartTransientUnit", "ssa(sv)a(sa(sv))",
                                      (unit, "fail", props, dbus.Array([], signature="(sa(sv))")), timeout=10)
        except Exception as e:
            self.bus = None
            for k in keys:
                self.fail(k, "move", e)
            return
        for p in pids:
            try:
                with open("/proc/%d/oom_score_adj" % p, "w") as f:
                    f.write("100")
            except OSError:
                pass
        log("moved %s (%d pids: %s) to %s" % (name, len(pids), pids[:6], unit if self.scopes else target))

    def touch_signal(self):
        """Tell the root helper a game is active: refresh the file's modification time every tick."""
        if not self.signal:
            return
        if self.dry:
            if not self.signalled:
                log("would signal game active")
            self.signalled = True
            return
        try:
            os.makedirs(os.path.dirname(self.signal), exist_ok=True)
            if os.path.islink(self.signal):
                os.unlink(self.signal)
            with open(self.signal, "ab"):
                pass
            os.utime(self.signal)
            self.signalled = True
        except OSError as e:
            if "signal" not in self.warned:
                self.warned.add("signal")
                log("could not write the game-active signal: %s" % e)

    def clear_signal(self):
        if self.signal and not self.dry:
            try:
                os.unlink(self.signal)
            except OSError:
                pass
        self.signalled = False

    def active_games(self, procs, launchers, ignore):
        """Reaper pids whose tree is an active game. A tree must be inactive LEAVE_TICKS ticks in a row before
        it stops counting, so a launcher handing over to its game does not flap."""
        out = []
        seen = set()
        for pid, p in procs.items():
            if not gp.is_reaper(p):
                continue
            k = (pid, p.start)
            seen.add(k)
            pids = gp.game_pids(procs, pid, launchers, ignore)
            if pids:
                self.idle[k] = 0
                out.append(pid)
                if self.scopes:         # Steam puts each game in a scope of its own
                    scope = next(filter(None, (norn_sdcache.scope_of(x) for x in [pid] + pids)), None)
                    self.eligible[k] = scope is not None
                    self.scope_dir[k] = gp.CG + scope if scope else None
                else:
                    self.eligible[k] = gp.in_gaming_slice(gp.cgroup_path(pid))      # the reaper's own group
                if not self.eligible[k] and ("outside", k) not in self.warned:
                    self.warned.add(("outside", k))
                    log("game pid %d is outside %s; it gets no game mode (registered with GameMode only)"
                        % (pid, "a Steam game scope" if self.scopes else "gaming.slice"))
            else:
                self.idle[k] = self.idle.get(k, LEAVE_TICKS) + 1
                if k in self.active_keys and self.idle[k] < LEAVE_TICKS:
                    out.append(pid)
        for k in [k for k in self.idle if k not in seen]:
            del self.idle[k]
            self.eligible.pop(k, None)
            self.scope_dir.pop(k, None)
        self.active_keys = {(pid, procs[pid].start) for pid in out}
        return out

    def tune_game(self, pid, launchers, ignore):
        """What the live tuner needs of an active game (see norn_tune.Tuner.tick)."""
        p, pids = self.procs[pid], gp.game_pids(self.procs, pid, launchers, ignore)
        launch = norn_tune.launch_processes(self.procs, pid)
        if self.scopes:         # the request names a process inside the game's own scope
            own = next((x for x in [pid] + pids if norn_sdcache.scope_of(x)), None)
            cg, pid = (norn_sdcache.scope_of(own), own) if own else (None, pid)
        else:
            cg = gp.cgroup_path(pid)
            cg = cg if gp.in_gaming_slice(cg) else None
        return gp.appid(p), pids, gp.CG + cg if cg else None, pid, p.argv, launch

    def tick(self):
        self.procs = procs = gp.scan()
        layout, forced = gp.conf_layout(), gp.forced_layout()
        self.scopes = "scopes" in (layout, forced)
        nothing = bool(forced) and layout is None       # stated by the unit, not by the settings file: apply nothing
        if nothing and "layout" not in self.warned:
            self.warned.add("layout")
            log("nothing is applied: %s is missing, unreadable, refused or does not say LAYOUT=%s" % (gp.conf_path(), forced))
        elif not nothing:
            self.warned.discard("layout")
        key = lambda pid: (pid, procs[pid].start)
        comps = []
        for c in gp.load()[0]:
            if gp.is_interpreter(c["match"]):
                if ("rule", c["match"]) not in self.warned:
                    self.warned.add(("rule", c["match"]))
                    log("ignoring companion rule %r: it names only an interpreter" % c["match"])
            elif c["enabled"]:
                comps.append(c)
        launchers, ignore = gp.load_launchers()
        games = self.active_games(procs, launchers, ignore)
        # the root helper's signal goes first, before any GameMode D-Bus call (those can block)
        if not nothing and any(self.eligible.get((pid, procs[pid].start)) for pid in games):
            self.touch_signal()
        else:
            self.clear_signal()
        try:
            if self.scopes:                          # its processes live in gaming.slice, which is not there
                self.cache.stop_all()
                if not nothing and gp.sd_preload_on():              # games on an SD card, with a small budget
                    self.sdcache.update(procs, games)
                else:
                    self.sdcache.stop_all()
                    self.sdcache.reap()
                if "cache" not in self.warned:
                    self.warned.add("cache")
                    log("RAM cache off (learning and preload): %s" % gp.NOT_ON_DECK)
            else:
                self.sdcache.stop_all()
                self.cache.update(procs, games)      # only decides and signals; the work is in child processes
        except Exception as e:
            log("cache manager error: %r" % (e,))
        try:
            self.frames.tick({key(pid): int(gp.appid(p)) for pid, p in procs.items()
                              if gp.is_reaper(p) and gp.appid(p).isdigit()}, procs)   # Wine log or interface
        except Exception as e:
            log("frame times error: %r" % (e,))
        try:
            self.storage.tick({key(pid): (gp.appid(procs[pid]), self.scope_dir[key(pid)]) for pid in games
                               if self.scopes and not nothing and self.scope_dir.get(key(pid))})
        except Exception as e:
            log("storage wait error: %r" % (e,))
        try:
            self.tune.tick({key(pid): self.tune_game(pid, launchers, ignore) for pid in games})
        except Exception as e:
            log("tune error: %r" % (e,))
        live = {key(p) for p in procs}
        for d in (self.game_known, self.comp_known, self.retry):
            for k in [k for k in d if k not in live]:
                del d[k]
        if self.owned - live:
            self.owned &= live
            self.save_state()

        # a game tree that stopped being active (launcher only) is unregistered if we registered it
        for k in list(self.game_known):
            if k[0] not in games and self.game_known.pop(k):
                self.unregister(k, "game")
        self.retry_leftovers(set(self.comp_known) | set(self.game_known))
        for pid in games:
            self.register(self.game_known, key(pid), "game AppId=" + gp.appid(procs[pid]), track=True)

        # companion roots: enabled matches, minus protected processes and the watcher's own ancestry
        mine = gp.ancestors(procs, os.getpid())
        roots = {}
        if comps:
            for pid, p in procs.items():
                if pid in mine or gp.is_protected(p):
                    continue
                for c in comps:
                    if gp.matches(c["match"], p):
                        roots[pid] = c["name"]
                        break

        # gamemode registration of companions only while a game runs
        for k in list(self.comp_known):
            if not games or k[0] not in roots:
                if self.comp_known.pop(k):
                    self.unregister(k, "companion")
        if games:
            for pid, name in roots.items():
                self.register(self.comp_known, key(pid), "companion " + name, track=True)

        # slice membership: root plus descendants not yet in gaming.slice
        done = set()
        for rpid, name in ({} if nothing else roots).items():
            batch = []
            for pid in gp.descendants(procs, rpid):
                if pid in done or pid in mine or gp.is_protected(procs[pid]):
                    continue
                done.add(pid)
                if self.blocked(key(pid)):
                    continue
                cg = gp.cgroup_path(pid)
                if cg is None:
                    continue
                if not (gp.stays_in_place(cg) if self.scopes else gp.in_gaming_slice(cg)):
                    batch.append(pid)
            if batch:
                self.move(name, batch)

    def shutdown(self):
        """Every step is tried, whatever the others do."""
        def step(what, fn, *args):
            try:
                fn(*args)
            except Exception as e:
                log("%s error: %r" % (what, e))

        step("tune", self.tune.shutdown)        # first: the layout request must go
        for known, what in ((self.comp_known, "companion"), (self.game_known, "game")):
            for k, ours in list(known.items()):
                if ours:
                    step("unregister", self.unregister, k, what)
        step("signal", self.clear_signal)
        step("cache manager", self.cache.shutdown)
        step("SD cache", self.sdcache.shutdown)
        step("storage wait", self.storage.shutdown)
        step("frame times", self.frames.shutdown)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--once", action="store_true", help="run one pass and exit")
    ap.add_argument("--dry-run", action="store_true", help="print intended actions, change nothing")
    ap.add_argument("--no-service", action="store_true", help="do not offer the Watch service on the session bus")
    a = ap.parse_args()
    w = Watcher(a.dry_run)
    w.recover()
    service = None
    if not (a.once or a.dry_run or a.no_service):
        try:
            import norn_service
            service = norn_service.Service()
            problem = service.start()
            if problem:
                log("Watch service not available: %s" % problem)
        except Exception as e:           # a window that reads directly does not need it
            log("Watch service not available: %r" % (e,))
    signal.signal(signal.SIGTERM, lambda *_: setattr(w, "stop", True))
    signal.signal(signal.SIGINT, lambda *_: setattr(w, "stop", True))
    while not w.stop:
        try:
            w.tick()
        except Exception as e:  # keep the loop alive whatever happens
            log("tick error: %r" % (e,))
        if a.once:
            return 0
        for n in range(INTERVAL * 4):
            if w.stop:
                break
            time.sleep(0.25)
            if n % 4 == 3:
                w.frames.poll()             # the frame-time interface, about once a second
    if service is not None:
        service.stop()
    w.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
