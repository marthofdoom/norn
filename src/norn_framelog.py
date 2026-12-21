"""Frame times of a game run through Proton, from what Wine itself writes. Nothing is loaded into or attached to the
game by Norn.

The launch wrapper sets WINEDEBUG=+microsecs,+pid,+fps (and +frametime where the game's Proton has that channel) and
writes the matching lines, unchanged, to  $XDG_RUNTIME_DIR/norn/wine-fps/<AppId>.log  (NORN_WINE_FPS_DIR overrides
the directory). It keeps that file bounded and may replace or truncate it at any time.

  frametime lines   one per presented frame: average, 1% low, 0.1% low and stutters
  fps lines only    Wine's average over about 1.5 s: the average, nothing else
  neither           not measured

1% low (0.1% low): the number of frames in the slowest 1% (0.1%) divided by the sum of their frame times. Stutter: a
frame longer than twice the median of the 120 before it and at least 8 ms longer. Intervals over 1 s are pauses
(loading), not frames. A game has one result per session: that of the window which presented the most frames, so a
launcher's window does not mix in."""
# norn-managed-file
import bisect
import collections
import json
import math
import os
import re
import stat
import threading
import time

import norn_cache
import norn_common as gp
import norn_switches

PAUSE_GAP = 1.0                 # seconds; a longer interval is a pause, not a frame
BIN = 0.00005                   # frame time histogram bin, seconds
STUTTER_WINDOW, STUTTER_FACTOR, STUTTER_EXTRA = 120, 2.0, 0.008
MIN_FRAMES, MIN_SECONDS = 300, 30
MIN_WINDOWS = 10                # fps lines' windows (about 1.5 s each) needed for an average
MAX_BAD = 0.01                  # share of damaged frametime lines above which the lines are not used
MAX_STREAMS = 32                # windows followed per game
KEEP = 20                       # sessions kept per game
READ_LIMIT = 16 << 20           # bytes read from a log in one pass
FEATURES_EVERY = 30             # seconds between looks at which features are applied
FRAME_RE = re.compile(r"(\d+)\.(\d{6}):((?:[0-9a-f]{4}:)+)trace:frametime:\w+ "
                      r"(?:swapchain (?:\(nil\)|(?:0x)?[0-9A-Fa-f]{1,16}) hwnd (\(nil\)|(?:0x)?[0-9A-Fa-f]{1,16})"
                      r"|hdc (?:\(nil\)|(?:0x)?[0-9A-Fa-f]{1,16}))\s*$")
# "123.456789:0128:012c:trace:fps:win32u_vkQueuePresentKHR 0x7f.. @ approx 59.94fps, total 59.80fps" (OpenGL: no pointer)
FPS_RE = re.compile(r"(?:(\d+\.\d{3}(?:\d{3})?):)?((?:[0-9a-f]{4}:)*)trace:fps:\S+ (?:(\S+) )?@ approx (\d+(?:\.\d+)?)fps")


def log(msg):
    print(time.strftime("%H:%M:%S ") + "frames: " + msg, flush=True)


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


def parse_frame_line(line):
    """(microseconds, (process, window)) of a frametime line, else None. OpenGL swaps of a process count as one
    window: a game may get a new device context handle for every frame."""
    m = FRAME_RE.search(line)
    if not m or line.count("trace:frametime:") > 1:     # two run together: a frame is missing
        return None
    ids = m.group(3).split(":")
    pid = ids[0] if len(ids) > 2 else ""            # with +pid: process and thread id
    return int(m.group(1)) * 1000000 + int(m.group(2)), (pid, m.group(4) or "gl")


def parse_fps_line(line):
    """(Wine's time in seconds or None, counter id, fps) of an fps line, else None."""
    m = FPS_RE.search(line)
    if not m:
        return None
    ids = m.group(2).split(":")
    pid = ids[0] if len(ids) > 2 else ""            # the counter is per process
    return (float(m.group(1)) if m.group(1) else None, pid or m.group(3) or "gl", float(m.group(4)))


class Stats:
    """Frame time statistics in bounded memory: a histogram, the stutter window and frames per second of the clock."""

    def __init__(self):
        self.hist = {}                  # bin -> [frames, sum of their times]
        self.frames, self.total, self.stutters = 0, 0.0, 0
        self.recent, self.ordered = collections.deque(), []
        self.counts = {}                # whole second -> frames; None = unknown

    def add(self, dt, end):
        if len(self.recent) >= 30:
            med = self.ordered[len(self.ordered) // 2]
            if dt > STUTTER_FACTOR * med and dt > med + STUTTER_EXTRA:
                self.stutters += 1
        self.recent.append(dt)
        bisect.insort(self.ordered, dt)
        if len(self.recent) > STUTTER_WINDOW:
            del self.ordered[bisect.bisect_left(self.ordered, self.recent.popleft())]
        e = self.hist.setdefault(int(dt / BIN), [0, 0.0])
        e[0] += 1
        e[1] += dt
        self.frames += 1
        self.total += dt
        sec = int(end)
        if self.counts.get(sec, 0) is not None:
            self.counts[sec] = self.counts.get(sec, 0) + 1

    def low(self, part):
        """The frame rate of the slowest `part` of the frames, or None when there are too few frames to have one."""
        if self.frames * part < 1 - 1e-9:
            return None
        want = max(1, math.ceil(self.frames * part - 1e-9))
        got, spent = 0, 0.0
        for b in sorted(self.hist, reverse=True):
            n, s = self.hist[b]
            take = min(n, want - got)
            got += take
            spent += s * take / n
            if got >= want:
                break
        return got / spent if spent > 0 else None


class Frames:
    """The lines of one game session. Feed complete lines; result() at the end."""

    def __init__(self, after=0):
        self.after = after              # microseconds: older lines belong to an earlier run
        self.newest = 0
        self.streams = {}               # (process, window) -> [time of its last frame or None, Stats]
        self.lines = self.bad = 0
        self.fps = {}                   # counter -> [time of its last line, lines seen, windows, frames, seconds]

    def feed(self, line):
        if "trace:frametime:" in line:
            self.lines += 1
            p = parse_frame_line(line)
            if p is None:
                self.bad += 1
                for s in self.streams.values():
                    s[0] = None         # a frame may be missing: the next interval is not one
                return
            t, key = p
            if t <= self.after:
                return
            s = self.streams.get(key)
            if s is None:
                if len(self.streams) >= MAX_STREAMS:
                    del self.streams[min(self.streams, key=lambda k: self.streams[k][1].frames)]
                s = self.streams[key] = [None, Stats()]
            if s[0] is not None:
                if t <= s[0]:
                    return              # repeated (a rewritten log) or damaged
                if t - s[0] <= PAUSE_GAP * 1000000:
                    s[1].add((t - s[0]) / 1000000, t / 1000000)
            s[0] = t
            self.newest = max(self.newest, t)
        elif "trace:fps:" in line:
            p = parse_fps_line(line)
            if p is None or p[0] is None or p[0] * 1000000 <= self.after:
                return
            t, key, fps = p
            c = self.fps.setdefault(key, [None, 0, 0, 0.0, 0.0])
            if c[0] is not None:
                if t <= c[0]:
                    return
                # a counter's first line is meaningless, so the first window ends at its third
                if c[1] >= 2 and 1.0 < t - c[0] < 5.0:
                    c[2] += 1
                    c[3] += fps * (t - c[0])
                    c[4] += t - c[0]
            c[0] = t
            c[1] += 1
            self.newest = max(self.newest, int(t * 1000000))

    def result(self):
        """{"source": "frametime" | "fps" | None, "measured", "reason", and the numbers that source gives}."""
        r = lambda v: None if v is None else round(v, 2)
        damaged = self.bad > MAX_BAD * self.lines
        main = max((s[1] for s in self.streams.values()), key=lambda s: s.frames, default=None)
        if main and not damaged and main.frames >= MIN_FRAMES and main.total >= MIN_SECONDS:
            return {"source": "frametime", "measured": True, "reason": "from every presented frame",
                    "frames": main.frames, "duration_s": round(main.total, 1), "avg_fps": r(main.frames / main.total),
                    "low1_fps": r(main.low(0.01)), "low01_fps": r(main.low(0.001)), "stutters": main.stutters}
        c = max(self.fps.values(), key=lambda c: c[2], default=None)
        if c and c[2] >= MIN_WINDOWS and c[4] >= MIN_SECONDS:
            return {"source": "fps", "measured": True, "reason": "average only, from Wine's frame counter",
                    "duration_s": round(c[4], 1), "avg_fps": r(c[3] / c[4])}
        return {"source": None, "measured": False,
                "reason": "the frame lines were damaged" if damaged else "too few frame lines"}


class Tail:
    """New complete lines of a log that another process may truncate or replace at any time. Never blocks."""

    def __init__(self, path):
        self.path, self.fd, self.rest, self.mark = path, None, b"", b""
        self.seen = False               # the file has existed

    def open(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        except OSError:
            return False
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return False
        self.fd, self.mark, self.seen = fd, b"", True
        return True

    def drain(self):
        """What is new in the open file. It was truncated if it got shorter or the bytes before our place changed."""
        try:
            pos = os.lseek(self.fd, 0, os.SEEK_CUR)
            if pos and (os.fstat(self.fd).st_size < pos or os.pread(self.fd, len(self.mark), pos - len(self.mark)) != self.mark):
                os.lseek(self.fd, 0, os.SEEK_SET)
                self.rest, self.mark = b"", b""
            parts, size = [], 0
            while size < READ_LIMIT:
                b = os.read(self.fd, 65536)
                if not b:
                    break
                parts.append(b)
                size += len(b)
        except OSError:
            return b""
        data = b"".join(parts)
        if data:
            self.mark = (self.mark + data)[-64:]
        return data

    def read(self):
        if self.fd is None and not self.open():
            return []
        data = self.rest + self.drain()
        try:
            new, old = os.lstat(self.path), os.fstat(self.fd)
            replaced = (new.st_ino, new.st_dev) != (old.st_ino, old.st_dev)
        except OSError:
            replaced = False            # gone for now: keep the old one until a new one is there
        if replaced:
            data += self.drain()        # what was written before it was replaced
            os.close(self.fd)
            self.fd = None
            if self.open():
                data += self.drain()
        cut = data.rfind(b"\n") + 1
        self.rest = data[cut:][-65536:]
        return data[:cut].decode("utf-8", "replace").splitlines()

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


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
            ok = bool(s.get("measured"))
            fps = lambda k: "%.1f fps" % s[k] if ok and number(s.get(k)) is not None else "-"
            feats = [FEATURE_WORDS[k] for k in FEATURE_WORDS if (s.get("features") or {}).get(k)]
            out.append({"name": name, "avg": fps("avg_fps") if ok else "not measured",
                        "low1": fps("low1_fps"), "low01": fps("low01_fps"),
                        "stutters": str(s["stutters"]) if ok and number(s.get("stutters")) is not None else "-",
                        "length": "%d min" % round((number(s.get("duration_s")) or 0) / 60),
                        "features": ", ".join(feats) or "none", "note": str(s.get("reason", ""))})
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
            continue
    return sorted(out, key=lambda r: r["name"].lower())


def applied_features():
    """{feature: applied now} as the root service reports it; empty when it cannot be asked."""
    try:
        f = norn_switches.Client().status()["features"]
        return {k: bool(f[k]["applied"]) for k in norn_switches.FEATURES}
    except Exception:
        return {}


class Session:
    def __init__(self, appid, path, now, after):
        self.appid, self.start = appid, now
        self.tail = Tail(path)
        self.frames = Frames(after)
        self.features = {}
        self.asked = None


class Monitor:
    """Driven by the watcher's loop: follows the log of every running game and stores a result when it ends."""

    def __init__(self, dry=False, clock=None, names=None, preload=None, features=None):
        self.dry = dry
        self.clock = clock or time.monotonic
        self.names = names
        self.preload = preload or (lambda: norn_cache.load_settings()["enabled"])
        self.features = features or applied_features
        self.sessions = {}              # reaper (pid, start) -> Session
        self.upto = {}                  # appid -> microseconds already used by a stored session
        self.asking = None

    def tick(self, games):
        """games: {reaper (pid, start): AppId} of the Steam games running now."""
        for k in [k for k in self.sessions if k not in games]:
            self.finish(k)
        for k, appid in games.items():
            path = wine_log_path(appid)
            if k not in self.sessions and path:
                self.sessions[k] = Session(appid, path, self.clock(), self.upto.get(appid, 0))
        for s in self.sessions.values():
            for line in s.tail.read():
                s.frames.feed(line)
            if s.tail.seen:
                self.sample(s)

    def sample(self, s):
        """Ask now and then, in a thread of its own, which features are applied: the call may take seconds."""
        now = self.clock()
        if (s.asked is not None and now - s.asked < FEATURES_EVERY) or (self.asking and self.asking.is_alive()):
            return
        s.asked = now

        def ask():
            for k, v in self.features().items():
                s.features[k] = s.features.get(k, False) or v

        self.asking = threading.Thread(target=ask, daemon=True, name="frame-features")
        self.asking.start()

    def finish(self, k):
        s = self.sessions.pop(k)
        for line in s.tail.read():
            s.frames.feed(line)
        s.tail.close()
        self.upto[s.appid] = max(self.upto.get(s.appid, 0), s.frames.newest)
        # no log at all: the game was not started through the wrapper, which is not a result
        if self.dry or not s.tail.seen or self.clock() - s.start < MIN_SECONDS:
            return
        record = dict(s.frames.result(), when=int(time.time()),
                      features={f: bool(s.features.get(f)) for f in norn_switches.FEATURES})
        record["features"]["preload"] = bool(self.preload())
        name = (self.names or gp.GameNames()).name(str(s.appid))
        try:
            store(game_key(s.appid), name, record)
        except OSError as e:
            log("could not save the frame times: %s" % e)
            return
        log("AppId=%d: %s" % (s.appid, "%s fps average, %s" % (record["avg_fps"], record["reason"]) if record["measured"]
                              else "not measured: " + record["reason"]))

    def shutdown(self):
        for k in list(self.sessions):
            self.finish(k)
