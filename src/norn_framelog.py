"""The user side of frame times: reads the numbers the root helper publishes, compares them with Wine's own frame
counter where there is one, and keeps one result per session and game next to the cache profiles.

Interface for the launch wrapper: run the game with WINEDEBUG=+timestamp,+pid,+fps (added to any value already set)
and append its stderr, or just the lines containing ":fps:", to  $XDG_RUNTIME_DIR/norn/wine-fps/<AppId>.log
(NORN_WINE_FPS_DIR overrides the directory). A regular file is preferred: a pipe (FIFO) is read too, but a writer to
a pipe that nobody drains would stall. Lines without a +timestamp field cannot be placed in time and are not used.

A session is "measured" only when the helper's confidence is high enough and, where Wine counted frames, both
averages over the same stretches are within 3%. Without a Wine count only present markers are trusted."""
# norn-managed-file
import json
import os
import re
import stat
import time

import norn_cache
import norn_common as gp

MIN_CONFIDENCE = 0.8
MAX_DIFF = 0.03
MIN_WINDOWS = 10                # Wine windows (about 1.5 s each) needed to compare
MIN_FRAMES, MIN_SECONDS = 300, 30
KEEP = 20                       # sessions kept per game
FRAME_MAX = 1 << 20             # bytes of a published file
# "123.456:0128:012c:trace:fps:win32u_vkQueuePresentKHR 0x7f.. @ approx 59.94fps, total 59.80fps"
WINE_RE = re.compile(r"(?:(\d+\.\d{3}):)?((?:[0-9a-f]{4}:)*)trace:fps:\S+ (\S+) @ approx (\d+(?:\.\d+)?)fps")


def log(msg):
    print(time.strftime("%H:%M:%S ") + "frames: " + msg, flush=True)


def published_path():
    return "%s/%d.json" % (os.environ.get("FRAME_DIR", "/run/norn-frames"), gp.UID)


def state_dir():
    d = os.environ.get("NORN_FRAMES_STATE")
    if d:
        return d
    return os.path.join(os.path.dirname(norn_cache.cache_dir()), "frames")


def wine_log_path(appid):
    d = os.environ.get("NORN_WINE_FPS_DIR")
    if not d:
        run = os.environ.get("XDG_RUNTIME_DIR")
        if not run:
            return None
        d = os.path.join(run, gp.APP_ID, "wine-fps")
    return os.path.join(d, "%d.log" % appid)


def parse_wine_line(line):
    """(Wine's tick in seconds or None, counter id, fps) of an fps trace line, else None."""
    m = WINE_RE.search(line)
    if not m:
        return None
    ids = m.group(2).split(":")
    pid = ids[0] if len(ids) > 2 else ""            # with +pid: process and thread id; the counter is per process
    return (float(m.group(1)) if m.group(1) else None, pid or m.group(3), float(m.group(4)))


class WineWindows:
    """Collects fps lines with the time they were read and turns them into windows on the monotonic clock."""

    def __init__(self):
        self.lines = {}             # counter -> [(tick, fps)]
        self.offset = None          # monotonic - tick: the smallest seen, the least delayed read

    def add(self, line, now):
        p = parse_wine_line(line)
        if p is None or p[0] is None:
            return
        tick, key, fps = p
        self.offset = now - tick if self.offset is None else min(self.offset, now - tick)
        rows = self.lines.setdefault(key, [])
        if len(rows) < 20000:
            rows.append((tick, fps))

    def windows(self):
        """[(start, end, fps)] of the counter with the most lines. Its first line is dropped: it has no start."""
        if not self.lines:
            return []
        rows = max(self.lines.values(), key=len)
        return [(a[0] + self.offset, b[0] + self.offset, b[1]) for a, b in zip(rows[1:], rows[2:])
                if 1.0 < b[0] - a[0] < 5.0]


class Tail:
    """New complete lines of a growing file or a pipe, without ever blocking."""

    def __init__(self, path):
        self.path, self.fd, self.rest = path, None, b""

    def read(self):
        if self.fd is None:
            try:
                self.fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
                mode = os.fstat(self.fd).st_mode
                if not (stat.S_ISREG(mode) or stat.S_ISFIFO(mode)):
                    self.close()
                    return []
            except OSError:
                return []
        try:
            st = os.fstat(self.fd)
            if stat.S_ISREG(st.st_mode) and st.st_size < os.lseek(self.fd, 0, os.SEEK_CUR):
                os.lseek(self.fd, 0, os.SEEK_SET)           # truncated: a new run of the game
                self.rest = b""
        except OSError:
            return []
        parts, size = [self.rest], 0
        while size < 4 << 20:
            try:
                b = os.read(self.fd, 65536)
            except OSError:
                break
            if not b:
                break
            parts.append(b)
            size += len(b)
        data = b"".join(parts)
        cut = data.rfind(b"\n") + 1
        self.rest = data[cut:][-65536:]
        return data[:cut].decode("utf-8", "replace").splitlines()

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def compare(counts, windows):
    """(windows used, our average, Wine's average) over the Wine windows whose every second we counted."""
    used, ours, wine, span = 0, 0.0, 0.0, 0.0
    for a, b, fps in windows:
        frames, ok = 0.0, b > a
        for sec in range(int(a), int(b) + 1):
            part = min(b, sec + 1) - max(a, sec)
            if part <= 0:
                continue
            n = counts.get(sec)
            if n is None:
                ok = False
                break
            frames += n * part
        if ok and frames > 0:           # a stretch without frames of ours is a pause on both sides or not comparable
            used += 1
            ours += frames
            wine += fps * (b - a)
            span += b - a
    return used, ours / span if span else None, wine / span if span else None


def judge(summary, comparison):
    """(measured, reason in words)."""
    if summary.get("confidence", 0) < MIN_CONFIDENCE:
        return False, "the frames could not be told apart reliably"
    used, ours, wine = comparison
    if used >= MIN_WINDOWS and wine:
        if abs(ours - wine) / wine > MAX_DIFF:
            return False, "does not agree with Wine's frame counter (%.1f against %.1f fps)" % (ours, wine)
        return True, "agrees with Wine's frame counter"
    if summary.get("method") == "marker":
        return True, "from present markers; no Wine counter to compare with"
    return False, "no Wine frame counter to check against"


def game_key(appid):
    return ("shortcut-%d" if gp.is_non_steam(str(appid)) else "steam-%d") % appid


def number(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e12 else None


def load_history(key, d=None):
    try:
        with open(os.path.join(d or state_dir(), key + ".json"), encoding="utf-8") as f:
            data = json.load(f)
        return [s for s in data["sessions"] if isinstance(s, dict)][-KEEP:]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def store(key, name, record, d=None):
    d = d or state_dir()
    rows = load_history(key, d)
    rows.append(record)
    norn_cache.write_private(os.path.join(d, key + ".json"),
                             json.dumps({"v": 1, "key": key, "name": name, "sessions": rows[-KEEP:]}).encode())


FEATURE_WORDS = {"core_split": "core split", "cache_split": "cache split", "pause": "paused jobs", "preload": "preload"}


def rows(d=None):
    """The newest session of every game, as texts for the window."""
    d = d or state_dir()
    out = []
    try:
        names = sorted(n for n in os.listdir(d) if n.endswith(".json"))
    except OSError:
        return out
    for n in names:
        try:
            with open(os.path.join(d, n), encoding="utf-8") as f:
                data = json.load(f)
            s, name = data["sessions"][-1], str(data.get("name") or n[:-5])
            fps = lambda k: "%.1f fps" % s[k] if s.get("measured") and number(s.get(k)) is not None else "-"
            length = number(s.get("duration_s")) or 0
            feats = [FEATURE_WORDS[k] for k in FEATURE_WORDS if (s.get("features") or {}).get(k)]
            out.append({"name": name, "avg": fps("avg_fps") if s.get("measured") else "not measured",
                        "low1": fps("low1_fps"), "low01": fps("low01_fps"),
                        "stutters": str(s["stutters"]) if s.get("measured") else "-",
                        "length": "%d min" % round(length / 60), "features": ", ".join(feats) or "none",
                        "note": "%s (confidence %d%%)" % (s.get("reason", ""), 100 * (number(s.get("confidence")) or 0))})
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
            continue
    return sorted(out, key=lambda r: r["name"].lower())


class Monitor:
    """Driven by the watcher's loop: follows the published session and stores it when it ends."""

    def __init__(self, dry=False, path=None, clock=None, names=None, preload=None):
        self.dry = dry
        self.path = path or published_path()
        self.clock = clock or (lambda: time.clock_gettime(time.CLOCK_MONOTONIC))
        self.names = names
        self.preload = preload or (lambda: norn_cache.load_settings()["enabled"])
        self.session = None             # (session, appid) being followed
        self.done = None
        self.sig = None
        self.counts, self.last, self.wine, self.tail = {}, None, None, None

    def read_published(self):
        try:
            with open(self.path, "rb") as f:
                d = json.loads(f.read(FRAME_MAX))
            if d["v"] != 1 or d["state"] not in ("running", "ended") or not isinstance(d["appid"], int) \
                    or not isinstance(d["session"], int) or not isinstance(d["sec0"], int) \
                    or not isinstance(d["counts"], list):
                return None
            return d
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def tick(self):
        d = self.read_published()
        ident = (d["session"], d["appid"]) if d else None
        if self.session and ident != self.session:
            self.finish()               # the helper restarted or the file is gone: keep what was seen
        if d is None or ident == self.done:
            return
        if self.session is None:
            self.session, self.counts, self.wine = ident, {}, WineWindows()
            path = wine_log_path(d["appid"])
            self.tail = Tail(path) if path else None
        self.last = d
        for i, n in enumerate(d["counts"]):
            self.counts[d["sec0"] + i] = n if isinstance(n, int) else None
        if self.tail:
            now = self.clock()
            for line in self.tail.read():
                self.wine.add(line, now)
        if d["state"] == "ended":
            self.finish()

    def finish(self):
        d, ident = self.last, self.session
        self.session = self.last = None
        self.done = ident
        if self.tail:
            self.tail.close()
        if not d or self.dry or (number(d.get("frames")) or 0) < MIN_FRAMES \
                or (number(d.get("duration_s")) or 0) < MIN_SECONDS:
            return
        comparison = compare(self.counts, self.wine.windows())
        measured, reason = judge(d, comparison)
        feats = d.get("features") if isinstance(d.get("features"), dict) else {}
        record = {"session": d["session"], "when": int(time.time()), "measured": measured, "reason": reason,
                  "method": d.get("method"), "confidence": number(d.get("confidence")),
                  "duration_s": number(d.get("duration_s")),
                  "features": {k: bool(feats.get(k)) for k in ("core_split", "cache_split", "pause")}}
        record["features"]["preload"] = bool(self.preload())
        if measured:                    # no data is better than wrong data: unmeasured sessions keep no numbers
            for k in ("frames", "avg_fps", "low1_fps", "low01_fps", "stutters", "lost"):
                record[k] = number(d.get(k))
        if any(s.get("session") == d["session"] and time.time() - (number(s.get("when")) or 0) < 86400
               for s in load_history(game_key(d["appid"]))):
            return                      # already stored: the watcher was restarted and read the same session again
        name = (self.names or gp.GameNames()).name(str(d["appid"]))
        try:
            store(game_key(d["appid"]), name, record)
        except OSError as e:
            log("could not save the frame times: %s" % e)
            return
        log("AppId=%d: %s" % (d["appid"], "%s fps average, %s" % (record["avg_fps"], reason) if measured
                              else "not measured: " + reason))
