#!/usr/bin/python3
"""Keeps Steam games and user-chosen companion apps in gaming.slice and registered with gamemode."""
# norn-managed-file
import argparse
import json
import os
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import norn_common as gp

INTERVAL = 3
BACKOFF = 60


def log(msg):
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


def state_path():
    """Where our own registrations are written down; None without a runtime directory."""
    d = os.environ.get("XDG_RUNTIME_DIR")
    return os.path.join(d, gp.APP_ID, "registered.json") if d else None


class Watcher:
    def __init__(self, dry, state=None):
        self.dry = dry
        self.state = state if state is not None else state_path()
        self.owned = set()      # (pid, start) of companions we registered or may have registered
        self.bus = None
        self.game_known = {}    # (pid, start) -> True if we registered it
        self.comp_known = {}
        self.retry = {}         # (pid, start) -> monotonic time before which we don't try again
        self.warned = set()
        self.stop = False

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
        The loop registers them again if they still qualify."""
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
        if self.dry:
            log("would move %s %s to gaming.slice as %s and set oom_score_adj 100" % (name, pids, unit))
            return
        keys = [(p, self.procs[p].start) for p in pids]
        try:
            props = dbus.Array([("PIDs", dbus.Array([dbus.UInt32(p) for p in pids], signature="u")),
                                ("Slice", "gaming.slice")], signature="(sv)")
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
        log("moved %s (%d pids: %s) to gaming.slice" % (name, len(pids), pids[:6]))

    def tick(self):
        self.procs = procs = gp.scan()
        key = lambda pid: (pid, procs[pid].start)
        comps = []
        for c in gp.load()[0]:
            if gp.is_interpreter(c["match"]):
                if ("rule", c["match"]) not in self.warned:
                    self.warned.add(("rule", c["match"]))
                    log("ignoring companion rule %r: it names only an interpreter" % c["match"])
            elif c["enabled"]:
                comps.append(c)
        games = [pid for pid, p in procs.items() if gp.is_reaper(p)]
        live = {key(p) for p in procs}
        for d in (self.game_known, self.comp_known, self.retry):
            for k in [k for k in d if k not in live]:
                del d[k]
        if self.owned - live:
            self.owned &= live
            self.save_state()

        self.retry_leftovers(set(self.comp_known))
        for pid in games:
            self.register(self.game_known, key(pid), "game AppId=" + gp.appid(procs[pid]))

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
        for rpid, name in roots.items():
            batch = []
            for pid in gp.descendants(procs, rpid):
                if pid in done or pid in mine or gp.is_protected(procs[pid]):
                    continue
                done.add(pid)
                if self.blocked(key(pid)):
                    continue
                cg = gp.cgroup_path(pid)
                if cg is not None and not gp.in_gaming_slice(cg):
                    batch.append(pid)
            if batch:
                self.move(name, batch)

    def shutdown(self):
        for k, ours in list(self.comp_known.items()):
            if ours:
                self.unregister(k, "companion")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--once", action="store_true", help="run one pass and exit")
    ap.add_argument("--dry-run", action="store_true", help="print intended actions, change nothing")
    a = ap.parse_args()
    w = Watcher(a.dry_run)
    w.recover()
    signal.signal(signal.SIGTERM, lambda *_: setattr(w, "stop", True))
    signal.signal(signal.SIGINT, lambda *_: setattr(w, "stop", True))
    while not w.stop:
        try:
            w.tick()
        except Exception as e:  # keep the loop alive whatever happens
            log("tick error: %r" % (e,))
        if a.once:
            return 0
        for _ in range(INTERVAL * 4):
            if w.stop:
                break
            time.sleep(0.25)
    w.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
