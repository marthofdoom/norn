"""Frame times of a game run through Proton, from what Wine itself writes. Nothing is loaded into or attached to the
game by Norn.

The launch wrapper sets WINEDEBUG=+microsecs,+pid,+fps (and +frametime where the game's Proton has that channel) and
writes the matching lines, unchanged, to  $XDG_RUNTIME_DIR/norn/wine-fps/<AppId>.log  (NORN_WINE_FPS_DIR overrides
the directory). It keeps that file bounded and may replace or truncate it at any time.

  frametime lines   one per present call: average, 1% low, 0.1% low and stutters
  fps lines only    Wine's average over about 1.5 s: the average, nothing else
  neither           not measured

1% low (0.1% low): the number of frames in the slowest 1% (0.1%) divided by the sum of their frame times. Stutter: a
frame longer than twice the median of the 120 before it and at least 8 ms longer. Intervals over 1 s are pauses
(loading), not frames. A game has one result per session. A window qualifies with enough frames and at least a tenth
of the longest one's time; from the moment the last of those appeared, the one that drew the most frames is the game,
and its whole session is reported. So neither a launcher nor a small later window wins or mixes in."""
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
MAX_STREAMS = 32                # windows, and fps counters, followed per game
MIN_SHARE = 0.1                 # of the longest window's time, for a later one to be taken instead
# Wine computes counter * 1000000 in signed 64 bits (counter: 100 ns of CLOCK_MONOTONIC_RAW), so after 10.7 days up
# the printed microseconds are off by a multiple of 2**64 / 10**7, and half the time negative
WRAP_TICKS, TICKS = 1 << 64, 10 ** 7
WRAP_AGE = 86400 * 10 ** 6      # a wrapped line is decoded only if it then is at most this old
KEEP = 20                       # sessions kept per game
STALE_AFTER = 60                # a log last written this long before its session is an earlier run's
AVERAGE_ONLY = ("average only, from Wine's frame counter. Lows and stutters need GE-Proton with Norn's frame-time patch, "
                "which no release has yet")
READ_LIMIT = 16 << 20           # bytes read from a log in one pass
FEATURES_EVERY = 30             # seconds between looks at which features are applied
# the header starts the line: seconds and microseconds, or the two halves of a wrapped (negative) value
FRAME_RE = re.compile(r"\s*(\d{1,10})\.(\d{10}|\d{6}):((?:[0-9a-f]{4,8}:)+)trace:frametime:\w{1,64} "
                      r"(?:swapchain (?:\(nil\)|(?:0x)?[0-9A-Fa-f]{1,16}) hwnd (\(nil\)|(?:0x)?[0-9A-Fa-f]{1,16})"
                      r"|hdc (?:\(nil\)|(?:0x)?[0-9A-Fa-f]{1,16}))\s*$")
# "123.456789:0128:012c:trace:fps:win32u_vkQueuePresentKHR 0x7f.. @ approx 59.94fps, total 59.80fps" (OpenGL: no pointer)
FPS_RE = re.compile(r"\s*(?:(\d{1,10})\.(\d{10}|\d{6}|\d{3}):)?((?:[0-9a-f]{4,8}:)*)trace:fps:\S{1,64} "
                    r"(?:(\S{1,32}) )?@ approx (\d{1,10}(?:\.\d{1,10})?)fps")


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


def wine_now():
    """The clock of Wine's time stamps, in microseconds."""
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW) // 1000


def stamp(sec, frac):
    """Microseconds of a header as Wine printed it: "%u.%06u" of a signed value's quotient and remainder."""
    s, f = (v - (1 << 32) if v >= 1 << 31 else v for v in (int(sec), int(frac)))
    return s * 1000000 + f


def unwrap(t, now):
    """(true microseconds, "") of a printed time, or (None, "bad") for one that cannot have been written by now and
    (None, "wrapped") for one that could mean several times. now None: unknown, only unwrapped values are taken."""
    if now is None:
        return (t, "") if t >= 0 else (None, "wrapped")
    k = (now - t) * TICKS // WRAP_TICKS             # whole wraps that fit between the printed value and now
    true = t + k * WRAP_TICKS // TICKS
    if k < 0 or true < 0:
        return None, "bad"
    if k and now - true > WRAP_AGE:
        return None, "wrapped"
    return true, ""


def parse_frame_line(line):
    """(printed microseconds, (process, window)) of a frametime line, else None. OpenGL swaps of a process count as
    one window: a game may get a new device context handle for every frame."""
    m = FRAME_RE.match(line)
    if not m or line.count("trace:frametime:") > 1:     # two run together: a frame is missing
        return None
    ids = m.group(3).split(":")
    pid = ids[0] if len(ids) > 2 else ""            # with +pid: process and thread id
    return stamp(m.group(1), m.group(2)), (pid, m.group(4) or "gl")


def parse_fps_line(line):
    """(Wine's printed time in seconds or None, counter id, fps) of an fps line, else None."""
    m = FPS_RE.match(line)
    if not m:
        return None
    ids = m.group(3).split(":")
    pid = ids[0] if len(ids) > 2 else ""            # the counter is per process
    if not m.group(1):
        t = None
    elif len(m.group(2)) == 3:                      # +timestamp: milliseconds
        t = float(m.group(1) + "." + m.group(2))
    else:
        t = stamp(m.group(1), m.group(2)) / 1000000
    return (t, pid or m.group(4) or "gl", float(m.group(5)))


class Stats:
    """Frame time statistics in bounded memory: a histogram, the stutter window and frames per second of the clock."""

    def __init__(self, counts=False):
        self.hist = {}                  # bin -> [frames, sum of their times]
        self.frames, self.total, self.stutters = 0, 0.0, 0
        self.recent, self.ordered = collections.deque(), []
        self.counts = {} if counts else None    # whole second -> frames; None = unknown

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
        if self.counts is not None and self.counts.get(sec, 0) is not None:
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


class Stream:
    """The frames of one window."""

    def __init__(self, first):
        self.first = self.last = first  # microseconds
        self.joined = True              # the interval from the last frame to the next one is a frame
        self.stats = Stats(counts=True)

    def since(self, start):
        """Frames drawn from the given moment (microseconds) on, to the second."""
        return sum(n for sec, n in self.stats.counts.items() if sec >= start // 1000000)


class Counter:
    """The fps lines of one of Wine's counters."""

    def __init__(self):
        self.first, self.last = None, None      # seconds
        self.joined = False
        self.lines = self.windows = 0
        self.frames = self.seconds = 0.0
        self.counts = {}                        # whole second -> frames of the windows ending in it

    def since(self, start):
        return sum(n for sec, n in self.counts.items() if sec >= int(start))


def game_of(items, enough, length):
    """The game's window: of those with enough data and a fair share of the longest one's time, the one that drew the
    most frames from the moment the last of them appeared."""
    longest = max((length(x) for x in items), default=0)
    good = [x for x in items if enough(x) and length(x) >= MIN_SHARE * longest]
    start = max((x.first for x in good), default=0)
    return max(good, key=lambda x: x.since(start), default=None)


class Frames:
    """The lines of one game session. Feed complete lines; result() at the end."""

    def __init__(self, after=0, now=wine_now):
        self.after = after              # microseconds: older lines belong to an earlier run
        self.now = now                  # -> Wine's clock now, or None for a log from another time
        self.newest = 0
        self.streams = {}               # (process, window) -> Stream
        self.fps = {}                   # counter -> Counter
        self.lines = self.bad = self.wrapped = 0
        self.sink = None                # sink(window, microseconds, seconds) is given every frame (the live tuner)

    def gap(self):
        """Lines may be missing here: the next interval of a window or counter is not one."""
        for s in list(self.streams.values()) + list(self.fps.values()):
            s.joined = False

    def feed(self, line):
        if "trace:frametime:" in line:
            self.lines += 1
            p = parse_frame_line(line)
            t, why = unwrap(p[0], self.now()) if p else (None, "bad")
            if t is None:
                if why == "bad":
                    self.bad += 1
                else:
                    self.wrapped += 1
                self.gap()
                return
            if t <= self.after:
                return
            s = self.streams.get(p[1])
            if s is None:
                if len(self.streams) >= MAX_STREAMS:
                    del self.streams[min(self.streams, key=lambda k: self.streams[k].stats.frames)]
                s = self.streams[p[1]] = Stream(t)
            else:
                if t <= s.last:
                    return              # repeated (a rewritten log) or damaged
                if s.joined and t - s.last <= PAUSE_GAP * 1000000:
                    s.stats.add((t - s.last) / 1000000, t / 1000000)
                    if self.sink:
                        self.sink(p[1], t, (t - s.last) / 1000000)
            s.last, s.joined = t, True
            self.newest = max(self.newest, t)
        elif "trace:fps:" in line:
            p = parse_fps_line(line)
            if p is None or p[0] is None:
                return
            usec, _why = unwrap(round(p[0] * 1000000), self.now())
            if usec is None or usec <= self.after:
                return
            t, key, fps = usec / 1000000, p[1], p[2]
            c = self.fps.get(key)
            if c is None:
                if len(self.fps) >= MAX_STREAMS:
                    del self.fps[min(self.fps, key=lambda k: self.fps[k].windows)]
                c = self.fps[key] = Counter()
                c.first = t
            elif t <= c.last:
                return
            # a counter's first line is meaningless, so the first window ends at its third
            elif c.joined and c.lines >= 2 and 1.0 < t - c.last < 5.0:
                c.windows += 1
                c.frames += fps * (t - c.last)
                c.seconds += t - c.last
                c.counts[int(t)] = c.counts.get(int(t), 0) + fps * (t - c.last)
            c.last, c.joined = t, True
            c.lines += 1
            self.newest = max(self.newest, usec)

    def result(self):
        """{"source": "frametime" | "fps" | None, "measured", "reason", and the numbers that source gives}."""
        r = lambda v: None if v is None else round(v, 2)
        damaged = self.bad > MAX_BAD * self.lines
        s = game_of(list(self.streams.values()),
                   lambda s: s.stats.frames >= MIN_FRAMES and s.stats.total >= MIN_SECONDS, lambda s: s.stats.total)
        if s and not damaged:
            main = s.stats
            return {"source": "frametime", "measured": True, "reason": "from every present call",
                    "frames": main.frames, "duration_s": round(main.total, 1), "avg_fps": r(main.frames / main.total),
                    "low1_fps": r(main.low(0.01)), "low01_fps": r(main.low(0.001)), "stutters": main.stutters}
        c = game_of(list(self.fps.values()), lambda c: c.windows >= MIN_WINDOWS and c.seconds >= MIN_SECONDS,
                   lambda c: c.seconds)
        if c:
            return {"source": "fps", "measured": True, "reason": AVERAGE_ONLY,
                    "duration_s": round(c.seconds, 1), "avg_fps": r(c.frames / c.seconds)}
        if self.wrapped > MAX_BAD * self.lines:
            why = ("this PC has been up for over 10.67 days (sleep not counted), where Wine's time stamps are wrong: "
                   "reboot, or use a Proton with the fix")
        else:
            why = "the frame lines were damaged" if damaged else "too few frame lines"
        return {"source": None, "measured": False, "reason": why}


class Tail:
    """New complete lines of a log that another process may truncate or replace at any time. Never blocks."""

    def __init__(self, path):
        self.path, self.fd, self.rest, self.mark = path, None, b"", b""
        self.seen = False               # the file has existed
        self.cut = False                # it was truncated: lines are missing before the newest ones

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
                self.rest, self.mark, self.cut = b"", b"", True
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
        new_data = self.drain()         # first: a truncation drops what was left of the old line
        data = self.rest + new_data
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


FEATURE_WORDS = {"core_split": "core split", "cache_split": "cache split", "pause": "paused jobs", "preload": "preload",
                 "preload_enabled": "preload enabled"}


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
            on = dict(s.get("features") or {})
            if on.get("preload"):
                on.pop("preload_enabled", None)
            feats = [FEATURE_WORDS[k] for k in FEATURE_WORDS if on.get(k)]
            out.append({"name": name, "avg": fps("avg_fps") if ok else "not measured",
                        "low1": fps("low1_fps"), "low01": fps("low01_fps"),
                        "stutters": str(s["stutters"]) if ok and number(s.get("stutters")) is not None else "-",
                        "length": "%d min" % round((number(s.get("duration_s")) or 0) / 60),
                        "features": ", ".join(feats) or "none", "note": str(s.get("reason", ""))})
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
            continue
    return sorted(out, key=lambda r: r["name"].lower())


def preloaded(key, since):
    """Whether files of this game were preloaded since the given wall time (norn_cache's summaries say)."""
    for s in norn_cache.summaries():
        lp = s.get("last_preload")
        base = str(s.get("key")).split("+")[0]      # without the Mod Organizer 2 instance
        if (base == key or base.startswith(key + "-")) and isinstance(lp, dict) \
                and (number(lp.get("bytes")) or 0) > 0 and (number(lp.get("at")) or 0) >= since:
            return True
    return False


def applied_features():
    """{feature: applied now} as the root service reports it; empty when it cannot be asked."""
    try:
        f = norn_switches.Client().status()["features"]
        return {k: bool(f[k]["applied"]) for k in norn_switches.FEATURES}
    except Exception:
        return {}


class Session:
    def __init__(self, appid, path, now, after, clock):
        self.appid, self.start = appid, now
        self.tail = Tail(path)
        self.frames = Frames(after, clock)
        self.wall = time.time()
        self.features = {}
        self.asked = None


def stale(path, since):
    try:
        return os.lstat(path).st_mtime < since - STALE_AFTER
    except OSError:
        return False                    # gone by now: what was read of it counts


class Monitor:
    """Driven by the watcher's loop: follows the log of every running game and stores a result when it ends."""

    def __init__(self, dry=False, clock=None, names=None, preload=None, features=None, now=None, happened=None):
        self.dry = dry
        self.clock = clock or time.monotonic
        self.names = names
        self.preload = preload or (lambda: norn_cache.load_settings()["enabled"])
        self.features = features or applied_features
        self.now = now or wine_now
        self.happened = happened or preloaded
        self.sessions = {}              # reaper (pid, start) -> Session
        self.sink = None                # sink(reaper, window, microseconds, seconds) for every frame followed
        self.upto = {}                  # appid -> microseconds already used by a stored session
        self.asking = None

    def tick(self, games):
        """games: {reaper (pid, start): AppId} of the Steam games running now."""
        for k in [k for k in self.sessions if k not in games]:
            self.finish(k)
        for k, appid in games.items():
            path = wine_log_path(appid)
            if k not in self.sessions and path:
                self.sessions[k] = Session(appid, path, self.clock(), self.used(appid, path), self.now)
                if self.sink:
                    self.sessions[k].frames.sink = lambda w, t, dt, k=k: self.sink(k, w, t, dt)
        for s in self.sessions.values():
            self.follow(s)
            if s.tail.seen:
                self.sample(s)

    def used(self, appid, path):
        """The newest time of this game's log that is already part of a session, also one of an earlier watcher. It is
        kept beside the log, which shares its clock: both are gone after a reboot."""
        try:
            with open(path[:-4] + ".upto", "rb") as f:
                v = int(f.read(32))
        except (OSError, ValueError):
            v = 0
        return max(self.upto.get(appid, 0), v if 0 < v <= self.now() else 0)

    def follow(self, s):
        lines = s.tail.read()
        if s.tail.cut:
            s.tail.cut = False
            s.frames.gap()
        for line in lines:
            s.frames.feed(line)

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
        self.follow(s)
        s.tail.close()
        self.upto[s.appid] = max(self.upto.get(s.appid, 0), s.frames.newest)
        if s.tail.seen and not self.dry:
            try:
                norn_cache.write_private(s.tail.path[:-4] + ".upto", b"%d" % self.upto[s.appid])
            except OSError as e:
                log("could not note how far the log was read: %s" % e)
        # no log, or one nothing wrote to: the game was not measured through the wrapper, which is not a result
        if self.dry or not s.tail.seen or self.clock() - s.start < MIN_SECONDS or stale(s.tail.path, s.wall):
            return
        record = dict(s.frames.result(), when=int(time.time()),
                      features={f: bool(s.features.get(f)) for f in norn_switches.FEATURES})
        record["features"]["preload"] = bool(self.happened(game_key(s.appid), s.wall - 5))
        record["features"]["preload_enabled"] = bool(self.preload())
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
