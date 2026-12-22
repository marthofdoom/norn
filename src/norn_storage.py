"""How long games wait for storage, and where their files are. norn-watch records, per session, the share of time at
least one task of the game's scope waited for I/O (the "some" total of the scope's io.pressure); "norn storage" reports
it with each game's library (SD card or internal storage) and size. Report only: nothing is ever moved. No Qt.

Test hooks: NORN_STORAGE_DIR."""
# norn-managed-file
import glob
import json
import os
import time

import norn_cache
import norn_common as gp
import norn_sd
import norn_steamopts

KEEP = 5                # sessions kept per game
MIN_SECONDS = 60        # a shorter session is not a measurement
NO_PSI = "this kernel gives no io.pressure for the game's scope"
NOT_YET = "no session measured yet (the watcher records it while a game runs)"


def state_dir():
    d = os.environ.get("NORN_STORAGE_DIR")
    if d:
        return d
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(state, gp.APP_ID, "storage")


def load_sessions(appid):
    try:
        with open(os.path.join(state_dir(), "%d.json" % int(appid)), encoding="utf-8") as f:
            return [s for s in json.load(f)["sessions"] if isinstance(s, dict)][-KEEP:]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def store(appid, session):
    data = {"sessions": (load_sessions(appid) + [session])[-KEEP:]}
    norn_cache.write_private(os.path.join(state_dir(), "%d.json" % int(appid)), json.dumps(data).encode())


class Monitor:
    """Driven by the watcher's loop. games: {reaper (pid, start): (AppId, scope directory)} of the games running now."""

    def __init__(self, dry=False, clock=time.monotonic):
        self.dry, self.clock = dry, clock
        self.running = {}       # key -> [appid, scope directory, start time, first totals, (time, totals) of the last read]

    def tick(self, games):
        for k in [k for k in self.running if k not in games]:
            self.finish(k)
        for k, (appid, scope) in games.items():
            now, totals = self.clock(), norn_cache.psi_totals(scope + "/io.pressure")
            r = self.running.get(k)
            if r is None:
                self.running[k] = [appid, scope, now, totals, (now, totals)]
            elif totals:
                r[4] = (now, totals)

    def finish(self, k):
        appid, scope, start, first, last = self.running.pop(k)
        totals = norn_cache.psi_totals(scope + "/io.pressure")         # usually gone with the scope
        end, totals = (self.clock(), totals) if totals else last
        duration = self.clock() - start
        if self.dry or duration < MIN_SECONDS or not str(appid).isdigit():
            return
        waited = norn_cache.wait_seconds(first, totals)
        session = {"when": int(time.time()), "duration_s": int(duration), "wait_percent": None, "reason": NO_PSI}
        if waited is not None and end > start:
            session.update(wait_percent=round(100 * waited[0] / (end - start), 1), reason="")
        try:
            store(appid, session)
        except OSError as e:
            print("could not save the storage wait: %s" % e, flush=True)

    def shutdown(self):
        for k in list(self.running):
            self.finish(k)


def games(home=None):
    """[{appid, name, location, size_bytes}] of the installed Steam games, and {location: library folder}."""
    present, table = norn_sd.cards(), norn_sd.mounts()
    out, places = {}, {}
    for lib in gp.steam_libraries(home):
        where = norn_sd.location(lib, present, table)
        places.setdefault(where, lib)
        for f in glob.glob(os.path.join(glob.escape(lib), "steamapps", "appmanifest_*.acf")):
            try:
                with open(f, encoding="utf-8", errors="replace") as fh:
                    s = gp.parse_vdf(fh.read()).get("AppState", {})
                appid, name = s["appid"], s["name"]
                if norn_steamopts.TOOL_NAME_RE.match(name) or not appid.isdigit():
                    continue
                size = str(s.get("SizeOnDisk", ""))
            except (OSError, KeyError, TypeError, AttributeError):
                continue
            out[appid] = {"appid": appid, "name": name, "location": where,
                          "size_bytes": int(size) if size.isdigit() else None}
    return list(out.values()), places


def report(home=None):
    """{"games": [...], "space": {location: {free_bytes, total_bytes}}, "suggestions": [...]}."""
    found, places = games(home)
    places.setdefault("internal", home or os.path.expanduser("~"))
    for g in found:
        g["sessions"] = load_sessions(g["appid"])
        measured = [s["wait_percent"] for s in g["sessions"] if isinstance(s.get("wait_percent"), (int, float))]
        g["wait_percent"] = round(sum(measured) / len(measured), 1) if measured else None
        g["reason"] = "" if measured else g["sessions"][-1].get("reason", NO_PSI) if g["sessions"] else NOT_YET
    found.sort(key=lambda g: (g["location"] != "card", -(g["wait_percent"] or 0), g["name"].lower()))
    space = {}
    for where, path in places.items():
        got = norn_sd.space(path)
        if got and where != "unknown":
            space[where] = {"free_bytes": got[0], "total_bytes": got[1]}
    free = space.get("internal", {}).get("free_bytes", 0)
    low = norn_cache.WAIT_FEW * 100        # below this share storage was not holding the game back
    card = sorted((g for g in found if g["location"] == "card" and (g["wait_percent"] or 0) >= low),
                  key=lambda g: -g["wait_percent"])
    suggestions = [{"appid": g["appid"], "name": g["name"], "wait_percent": g["wait_percent"],
                    "size_bytes": g["size_bytes"], "fits": g["size_bytes"] is not None and g["size_bytes"] < free}
                   for g in card[:3]]
    return {"games": found, "space": space, "suggestions": suggestions}
