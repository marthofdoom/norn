"""What the window shows and changes, behind one interface. DirectData does the work in this process; the watcher's
Watch service (norn_service) runs the same DirectData and WatchData asks that service over the session bus, so the window
in a Flatpak sandbox sees exactly what a normal install sees. Every answer is plain JSON data (lists, dicts, strings,
numbers). No Qt here."""
# norn-managed-file
import json
import os

import norn_cache
import norn_common as gp
import norn_framelog
import norn_health
from norn_version import VERSION

NAME = "io.github.marthofdoom.norn.Watch"
PATH = "/io/github/marthofdoom/norn/Watch"
ERR = NAME + ".Error."
TIMEOUT = 10                # seconds for a read
MAX_COMPANIONS = 500
MAX_TEXT = 500
MAX_PAYLOAD = 256 << 10     # bytes of JSON a write may carry


class DataError(Exception):
    """kind: invalid (refused by the validation), denied, failed or missing (no watcher on the bus)."""

    def __init__(self, kind, text):
        super().__init__(text)
        self.kind, self.text = kind, text


class WatchMissing(DataError):
    def __init__(self):
        super().__init__("missing", "Norn's background part is not running")


def normal(d):
    """d as plain JSON data: sets become sorted lists, tuples lists."""
    return json.loads(json.dumps(d, default=lambda o: sorted(o) if isinstance(o, (set, frozenset)) else str(o)))


# ---- validation of what a client may write: the same rules the files are read with --------------------

def _text(v, what, limit=MAX_TEXT):
    if not isinstance(v, str):
        raise ValueError("%s must be text" % what)
    v = v.strip()
    if len(v) > limit or any(ord(c) < 32 or ord(c) == 127 for c in v):
        raise ValueError("%s is too long or has control characters" % what)
    return v


def clean_companions(raw):
    """The companion list as gp.save() writes it, or ValueError saying what is wrong."""
    if not isinstance(raw, list) or len(raw) > MAX_COMPANIONS:
        raise ValueError("the companion list must be a list of at most %d entries" % MAX_COMPANIONS)
    out, seen = [], set()
    for c in raw:
        if not isinstance(c, dict) or not isinstance(c.get("enabled", True), bool):
            raise ValueError("each companion needs a name, a match and enabled true or false")
        match = _text(c.get("match"), "match")
        name = _text(c.get("name") or match, "name")
        if not match or not name:
            raise ValueError("a companion needs a name and a match")
        if gp.is_interpreter(match):
            raise ValueError("%s only names a program that runs other programs" % match)
        if match in seen:
            raise ValueError("%s is listed twice" % match)
        seen.add(match)
        out.append({"name": name, "match": match, "enabled": c.get("enabled", True)})
    return out


def clean_cache_command(raw):
    """("settings", {"enabled", "limit_gib"}) or ("forget", key); ValueError otherwise."""
    if not isinstance(raw, dict) or len(raw) != 1:
        raise ValueError("expected exactly one of settings or forget")
    if "forget" in raw:
        key = raw["forget"]
        if not isinstance(key, str) or not norn_cache.KEY_RE.match(key):
            raise ValueError("not a game key")
        return "forget", key
    st = raw.get("settings")
    if not isinstance(st, dict) or set(st) - {"enabled", "limit_gib"} or not isinstance(st.get("enabled"), bool):
        raise ValueError("settings need enabled true or false and limit_gib")
    lim = st.get("limit_gib")
    if lim is not None and (isinstance(lim, bool) or not isinstance(lim, (int, float)) or not 0 < lim <= 4096):
        raise ValueError("limit_gib must be between 0 and 4096, or null for automatic")
    return "settings", {"enabled": st["enabled"], "limit_gib": None if lim is None else float(lim)}


def parse_payload(text):
    if len(text) > MAX_PAYLOAD:
        raise ValueError("too much data")
    try:
        return json.loads(text, parse_constant=lambda n: (_ for _ in ()).throw(ValueError("not a number")))
    except (ValueError, RecursionError):
        raise ValueError("not valid JSON")


# ---- in this process ---------------------------------------------------------------------------------------

class DirectData:
    """Reads and writes in this process. The collector and health objects are the ones the window used before; one
    DirectData per thread (the collector is not thread-safe)."""

    def __init__(self, collector=None, health=None, scan=None):
        self.collector = collector or gp.Collector()
        self.health_check = health or norn_health.Health()
        self.scan = scan or gp.scan

    def version(self):
        return VERSION

    def initial_companions(self):
        return gp.load()

    def games(self):
        return normal(self.collector.collect())

    def active_games(self):
        return list(self.collector.active_games())

    def health(self):
        return normal(self.health_check.collect())

    def cache(self):
        st = norn_cache.load_settings()
        try:
            d = {"rows": norn_cache.summaries(), "avail": norn_cache.cachestat_probe(), "settings": st}
        except Exception as e:
            d = {"rows": [], "avail": "could not read: %r" % (e,), "settings": st}
        try:
            d["frames"] = norn_framelog.rows()
        except Exception:
            d["frames"] = []
        return normal(d)

    def processes(self):
        """[[name, match]] for the picker: running programs that can be offered, one per match."""
        procs = self.scan()
        own = gp.ancestors(procs, os.getpid())
        seen, out = set(), []
        for pid, p in sorted(procs.items()):
            if not p.exe or pid in own or gp.is_protected(p):
                continue
            name, match = gp.suggest(p)
            if match and match not in seen:
                seen.add(match)
                out.append([name, match])
        return out

    def similar(self, text):
        """{"exact": a running process matches text exactly, "similar": [[name, match]]} (a hint only)."""
        text = (text or "").strip()
        procs = self.scan()
        return {"exact": any(gp.matches(text, p) for p in procs.values()),
                "similar": [list(x) for x in gp.similar(text, procs)]}

    def set_companions(self, items):
        try:
            gp.save(clean_companions(items))
        except ValueError as e:
            raise DataError("invalid", str(e))
        except OSError as e:
            raise DataError("failed", "could not save: %s" % e)

    def set_cache(self, cmd):
        try:
            kind, val = clean_cache_command(cmd)
        except ValueError as e:
            raise DataError("invalid", str(e))
        try:
            if kind == "forget":
                norn_cache.forget(val)
            else:
                norn_cache.save_settings(val)
        except OSError as e:
            raise DataError("failed", "could not save: %s" % e)


# ---- over the session bus ---------------------------------------------------------------------------------

def classify(name, message):
    if name in ("org.freedesktop.DBus.Error.ServiceUnknown", "org.freedesktop.DBus.Error.NameHasNoOwner") \
            or name.startswith("org.freedesktop.DBus.Error.Spawn") or name.endswith("ActivationFailed") \
            or name == "org.freedesktop.DBus.Error.NoServer":
        return WatchMissing()
    line = ((message or name or "").strip().splitlines() or ["failed"])[0][:160]
    if name.startswith(ERR):
        return DataError(name[len(ERR):].lower(), line)
    if name == "org.freedesktop.DBus.Error.AccessDenied":
        return DataError("denied", line)
    return DataError("failed", line)


class WatchData:
    """The same interface over the watcher's Watch service. Its own connection per call: calls come from worker threads."""

    def __init__(self, bus_factory=None):
        self.bus_factory = bus_factory

    def call(self, method, *args, timeout=TIMEOUT):
        import dbus
        try:
            bus = self.bus_factory() if self.bus_factory else dbus.SessionBus(private=True)
        except dbus.DBusException:
            raise WatchMissing()
        try:
            obj = bus.get_object(NAME, PATH, introspect=False)
            return str(getattr(dbus.Interface(obj, NAME), method)(*args, timeout=timeout))
        except dbus.DBusException as e:
            raise classify(e.get_dbus_name() or "", e.get_dbus_message() or "")
        finally:
            bus.close()

    def read(self, method, *args):
        try:
            return json.loads(self.call(method, *args))
        except ValueError:
            raise DataError("failed", "unreadable answer from the watcher")

    def version(self):
        return self.call("GetVersion")

    def initial_companions(self):
        return [], "pending"            # arrives with the first GetGames

    def games(self):
        return self.read("GetGames")

    def active_games(self):
        return self.read("GetActiveGames")

    def health(self):
        return self.read("GetHealth")

    def cache(self):
        return self.read("GetCache")

    def processes(self):
        return self.read("GetProcesses")

    def similar(self, text):
        return self.read("FindSimilar", text)

    def set_companions(self, items):
        self.call("SetCompanions", json.dumps(items))

    def set_cache(self, cmd):
        self.call("SetCache", json.dumps(cmd))
