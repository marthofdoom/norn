"""RAM cache per game: learns which parts of a game's files get loaded during a session and reads the best ones
into the page cache before the next start, from a low-priority process inside gaming.slice. No root, no memory
locking. The pieces: settings and profile storage, file listing, cachestat() scans, the preloader with its budget
and pressure checks, the hit-rate measurement (a rotating 20% of the profile is held back), the storage wait
measurement, and the manager the watcher runs (one child process per game session so detection never stalls).
No Qt here, so it can be tested without a display."""
# norn-managed-file
import argparse
import ctypes
import errno
import hashlib
import json
import math
import os
import platform
import re
import select
import signal
import stat
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import norn_common as gp

CHUNK = 1 << 20                 # learning and preloading unit
PAGE = os.sysconf("SC_PAGE_SIZE")
MAX_FILES = 600000              # candidate files per session (real modlists have 260,000 to 350,000); more are ignored and shown
MAX_DEPTH = 40
PROFILE_CAP = 48 << 20          # bytes of a saved profile; the lowest scores are dropped to fit
PROFILE_LOAD_MAX = 64 << 20     # a larger file is treated as corrupt
VERSION = 1
SCORE_START, SCORE_PROBABLE, SCORE_CAP = 1.0, 0.4, 3.0   # new chunk; chunk cached before the first scan (probably early); ceiling
PROBABLE = 2                    # profile mark of a probable early chunk (0 and 1 are "not early" / "early"); PROBABLE + n = n launches old
PROBABLE_LAUNCHES = 3           # a probable chunk never seen used is dropped after this many launches
COLD_START = 0.25               # probable chunks are added only when less than this share of the candidate chunks was cached at the first scan
PROBABLE_ENTRY_BYTES = 120      # saved size of one profile entry, for the cap on probable chunks
PROBABLE_CAP_SHARE = 0.20       # probable chunks per session are at most this share of the profile cap
UNUSED = 0.5                    # factor for an observed chunk the game did not load
SCORE_FLOOR = 0.3               # below this a chunk is dropped: two unused observations from the start
WITH_SHARE = 0.25               # a "with preload" measurement needs at least this share of min(budget, what the profile wanted)
BUCKETS = 5                     # one bucket in five is held back each launch: 20%
FINAL_SCAN_S = 60               # after the game exits the final scan may run this long
IO_SAMPLE_S = 10                # seconds between samples of the storage wait and the game's memory
AUTO_MAX_FRACTION = 0.25        # the automatic budget is at most this part of RAM
PLAY_SCAN_S = 180               # "the first 3 minutes"
RECHECK = 256 << 20             # memory is looked at again after this much preloading
FADVISE_STEP = 128 << 10        # bytes per posix_fadvise call: one call does not read a whole chunk
BATCH = 16                      # chunks between event and pressure checks
MIN_RESERVE = 8 << 30
RESERVE_FRACTION = 0.15
LOW_HIT, HIT_SESSIONS = 0.30, 3  # estimated hit rate below LOW_HIT over this many sessions halves the budget
MIN_HELD = 20                   # held-back chunks needed for a hit-rate estimate
PRESSURE_LIMITS = {"memory": 10.0, "io": 30.0}      # "some avg10" percent at which preloading pauses
PAUSE_GIVE_UP_S = 20            # pressure that lasts this long ends the preload
WAIT_FEW, WAIT_MANY = 0.02, 0.10    # share of time waiting on storage: below WAIT_FEW is "not holding back", above WAIT_MANY "slowing"
WAIT_SESSIONS = 3               # sessions in a row with "not holding back" halve the budget
HISTORY = 8
SYSCALL_CACHESTAT = 451         # one number for every architecture (the unified syscall table, Linux 6.5)
SYSCALL_IOPRIO_SET = {"x86_64": 251, "aarch64": 30, "riscv64": 30, "i686": 289, "i386": 289, "ppc64le": 273,
                      "ppc64": 273, "s390x": 282, "armv7l": 314}
KEY_RE = re.compile(r"^[A-Za-z0-9._+-]{1,120}\Z")


def log(msg):
    print(time.strftime("%H:%M:%S ") + "cache: " + msg, flush=True)


# ---- settings and storage -----------------------------------------------------------------------

def settings_path():
    return os.environ.get("NORN_CACHE_CONFIG") or os.path.expanduser("~/.config/%s/cache.json" % gp.APP_ID)


def load_settings(path=None):
    """{"enabled": bool (default on), "limit_gib": number or None (automatic)}. Never raises."""
    out = {"enabled": True, "limit_gib": None}
    try:
        with open(path or settings_path(), encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d.get("enabled"), bool):
            out["enabled"] = d["enabled"]
        v = d.get("limit_gib")
        if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v <= 4096:
            out["limit_gib"] = float(v)
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return out


def save_settings(d, path=None):
    path = path or settings_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    f, tmp = gp.temp_writer(path)
    try:
        with f:
            json.dump({"enabled": bool(d.get("enabled", True)), "limit_gib": d.get("limit_gib")}, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        gp.drop(tmp)
        raise


def cache_dir():
    d = os.environ.get("NORN_CACHE_DIR")
    if d:
        return d
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(state, gp.APP_ID, "cache")


def ensure_dir(d):
    os.makedirs(d, mode=0o700, exist_ok=True)
    try:
        if stat.S_IMODE(os.stat(d).st_mode) != 0o700:
            os.chmod(d, 0o700)
    except OSError:
        pass


def write_private(path, data):
    """Atomic write, mode 0600, fsynced."""
    ensure_dir(os.path.dirname(path))
    f, tmp = gp.temp_writer(path, "wb")                 # mkstemp: unique name, mode 0600
    try:
        with f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        gp.drop(tmp)
        raise


def paths(key, d=None):
    d = d or cache_dir()
    return {n: os.path.join(d, "%s.%s" % (key, n)) for n in ("profile.json", "summary.json", "forgotten")}


def empty_profile():
    return {"v": VERSION, "sessions": 0, "salt": os.urandom(8).hex(), "files": {}, "hits": [], "waits": [],
            "stats": {"with": [], "without": []}, "last_preload": None, "peak": 0, "capped": False}


def no_constants(name):
    raise ValueError("not a number: " + name)          # Infinity and NaN are not valid data here


def clean_rows(rows, keys):
    """The dictionaries of a history list that have only finite numbers (or None / bool) under the keys given."""
    out = []
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict):
            ok = {}
            for k, v in r.items():
                if isinstance(v, bool) or v is None or (isinstance(v, (int, float)) and math.isfinite(v)):
                    ok[k] = v
            if all(k in ok for k in keys):
                out.append(ok)
    return out[-HISTORY:]


def load_profile(key, d=None):
    """The stored profile, or a fresh one. Corrupt, oversized, malformed (Infinity, deep nesting, wrong types) or
    unknown-version data is set aside once as .bad and never raises."""
    p = paths(key, d)["profile.json"]
    try:
        if os.path.getsize(p) > PROFILE_LOAD_MAX:
            raise ValueError("too large")
        with open(p, encoding="utf-8") as f:
            raw = json.load(f, parse_constant=no_constants)
        if not isinstance(raw, dict) or raw.get("v") != VERSION:
            raise ValueError("version")
        prof = empty_profile()
        prof.update(sessions=max(int(raw["sessions"]), 0), salt=str(raw["salt"])[:32])
        for f_, e in raw["files"].items():
            ch = {}
            for idx, score, early in e["c"]:
                if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < 1 << 40 and \
                        isinstance(score, (int, float)) and not isinstance(score, bool) and 0 <= score <= SCORE_CAP * 10:
                    ch[idx] = [float(score), early if isinstance(early, int) and 0 <= early <= PROBABLE + PROBABLE_LAUNCHES else int(bool(early))]
            if isinstance(f_, str) and ch and isinstance(e["s"], int) and isinstance(e["m"], int):
                prof["files"][f_] = {"s": e["s"], "m": e["m"], "c": ch}
        prof["hits"] = clean_rows(raw.get("hits"), ("held", "used"))
        prof["waits"] = clean_rows(raw.get("waits"), ())
        st = raw.get("stats", {})
        prof["stats"] = {k: clean_rows(st.get(k), ()) for k in ("with", "without")}
        lp = raw.get("last_preload")
        num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
        if isinstance(lp, dict) and isinstance(lp.get("why"), str) and num(lp.get("bytes")) and num(lp.get("at")):
            prof["last_preload"] = {"at": lp["at"], "bytes": lp["bytes"], "seconds": lp["seconds"] if num(lp.get("seconds")) else 0,
                                    "why": lp["why"][:80]}
        pk = raw.get("peak", 0)
        prof["peak"] = int(pk) if isinstance(pk, (int, float)) and not isinstance(pk, bool) and 0 <= pk < 1 << 50 else 0
        prof["capped"] = raw.get("capped") is True
        return prof
    except FileNotFoundError:
        return empty_profile()
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError, MemoryError):
        try:
            os.replace(p, p + ".bad")
        except OSError:
            pass
        return empty_profile()


def dump_profile(prof, cap=PROFILE_CAP):
    """JSON bytes of the profile. When it is over cap, only the top N chunks by rank (score, then seen in the first 3
    minutes, then a fixed order) are kept, N shrinking until it fits; never fewer than one, so it is never empty. Built
    from one small string per file, so a profile of 350,000 files does not need a second copy of itself in memory."""
    head = {"v": VERSION, "sessions": prof["sessions"], "salt": prof["salt"], "hits": prof["hits"], "waits": prof["waits"],
            "stats": prof["stats"], "last_preload": prof["last_preload"], "peak": prof.get("peak", 0),
            "capped": bool(prof.get("capped"))}
    top = json.dumps(head, separators=(",", ":"))[:-1] + ',"files":{'
    enc = json.JSONEncoder(separators=(",", ":")).encode

    def piece(f_, e, only=None):
        c = [[i, round(v[0], 3), int(v[1])] for i, v in sorted(e["c"].items()) if only is None or i in only]
        return "%s:%s" % (enc(f_), enc({"s": e["s"], "m": e["m"], "c": c})) if c else None

    def build(keep=None):
        parts = [x for x in (piece(f_, e, keep.get(f_) if keep is not None else None) for f_, e in prof["files"].items()
                             if keep is None or f_ in keep) if x]
        return (top + ",".join(parts) + "}}").encode()

    data = build()
    if len(data) <= cap:
        return data
    ranked = sorted(((-v[0], not v[1], f_, i) for f_, e in prof["files"].items() for i, v in e["c"].items()))
    n = len(ranked)
    while True:
        n = max(1, min(n - 1, int(n * cap / len(data) * 0.9)))
        keep = {}
        for _s, _e, f_, i in ranked[:n]:
            keep.setdefault(f_, set()).add(i)
        data = build(keep)
        if len(data) <= cap or n <= 1:
            return data


def chunk_total(prof):
    return sum(len(e["c"]) for e in prof["files"].values())


def mean_stat(rows, key):
    vals = [r[key] for r in rows if isinstance(r.get(key), (int, float))]
    return sum(vals) / len(vals) if vals else None


def hit_estimate(prof):
    """(weighted hit rate over the last HIT_SESSIONS measured sessions or None, number of sessions used)."""
    rows = [h for h in prof["hits"] if h.get("held", 0) >= MIN_HELD][-HIT_SESSIONS:]
    held = sum(h["held"] for h in rows)
    return (sum(h["used"] for h in rows) / held if held else None), len(rows)


def verdict(frac):
    if frac is None:
        return None
    return "none" if frac < WAIT_FEW else ("some" if frac <= WAIT_MANY else "slow")


VERDICT_TEXT = {"none": "storage is not holding this game back", "some": "some waiting",
                "slow": "storage is slowing loading"}
VERDICT_SHORT = {"none": "not holding back", "some": "some waiting", "slow": "slowing loading"}


def budget_scale(prof):
    """(factor, reasons): the preload budget is halved for a low measured hit rate, and halved again when storage was not
    holding the game back for WAIT_SESSIONS sessions. Only sessions without a preload and with a mostly cold start count for
    the second: a warm cache or our own preload would make any storage look fast. Both are said in the log and the window."""
    f, why = 1.0, []
    rate, n = hit_estimate(prof)
    if rate is not None and n >= HIT_SESSIONS and rate < LOW_HIT:
        f *= 0.5
        why.append("at most %d%% of the held-back files were used over %d sessions" % (rate * 100, n))
    recent = [verdict(w["frac"]) for w in prof["waits"] if isinstance(w.get("frac"), (int, float)) and w.get("preloaded") is False
              and w.get("cold") is True][-WAIT_SESSIONS:]
    if len(recent) >= WAIT_SESSIONS and all(v == "none" for v in recent):
        f *= 0.5
        why.append("storage did not hold the game back in the last %d cold sessions without a preload" % WAIT_SESSIONS)
    return f, why


def summary(key, name, prof):
    rate, n = hit_estimate(prof)
    scale, why = budget_scale(prof)
    stats = {}
    for k in ("with", "without"):
        stats[k] = {"n": len(prof["stats"][k]), "majflt": mean_stat(prof["stats"][k], "majflt"),
                    "read_bytes": mean_stat(prof["stats"][k], "read_bytes")}
    waits = [w for w in prof["waits"] if w.get("frac") is not None]
    last = waits[-1] if waits else None
    guessed = sum(1 for e in prof["files"].values() for v in e["c"].values() if v[1] >= PROBABLE)
    return {"v": VERSION, "key": key, "name": name, "sessions": prof["sessions"], "chunks": chunk_total(prof),
            "profile_bytes": (chunk_total(prof) - guessed) * CHUNK, "probable_bytes": guessed * CHUNK, "last_preload": prof["last_preload"], "hit_rate": rate,
            "hit_sessions": n, "capped": bool(prof.get("capped")), "budget_scale": scale, "budget_reasons": why, "stats": stats,
            "wait": last, "verdict": verdict(last["frac"]) if last else None, "updated": time.time()}


def write_summary(key, name, prof, d=None):
    write_private(paths(key, d)["summary.json"], json.dumps(summary(key, name, prof)).encode())


def summaries(d=None):
    """All stored summaries (small files), for the window. Corrupt ones are skipped."""
    d = d or cache_dir()
    out = []
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return out
    for n in names:
        if not n.endswith(".summary.json"):
            continue
        try:
            with open(os.path.join(d, n), encoding="utf-8") as f:
                s = json.load(f)
            if isinstance(s, dict) and KEY_RE.match(str(s.get("key", ""))) and s.get("v") == VERSION:
                out.append(s)
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda s: str(s.get("name", "")).lower())


def forget(key, d=None):
    """Delete what was learned for one game. A tombstone stops a session that is running now from saving it again."""
    if not KEY_RE.match(key or ""):
        return False
    p = paths(key, d)
    write_private(p["forgotten"], b"")
    for n in ("profile.json", "summary.json"):
        for suffix in ("", ".bad"):
            try:
                os.unlink(p[n] + suffix)
            except OSError:
                pass
    return True


# ---- system calls: cachestat, I/O priority ------------------------------------------------------

class Range(ctypes.Structure):
    _fields_ = [("off", ctypes.c_uint64), ("len", ctypes.c_uint64)]


class CStat(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint64) for n in ("nr_cache", "nr_dirty", "nr_writeback", "nr_evicted", "nr_recently_evicted")]


class Sys:
    """Everything the session needs from the system; tests replace the methods."""
    pressure_dir = "/proc/pressure"
    meminfo = "/proc/meminfo"

    def __init__(self):
        self._libc = None

    def libc(self):
        if self._libc is None:
            self._libc = ctypes.CDLL(None, use_errno=True)
        return self._libc

    def cachestat(self, fd, off, length):
        """Pages of [off, off+length) in the page cache (length 0: to the end of the file). Raises OSError."""
        r, c = Range(off, length), CStat()
        if self.libc().syscall(SYSCALL_CACHESTAT, fd, ctypes.byref(r), ctypes.byref(c), 0) != 0:
            e = ctypes.get_errno()
            raise OSError(e, os.strerror(e))
        return c.nr_cache

    def fadvise(self, fd, off, length):
        """Ask the kernel to read the range ahead. One WILLNEED call reads at most a few hundred KiB (measured: 512 KiB
        on a 128 KiB read-ahead device, however long the range), so the range goes in FADVISE_STEP pieces."""
        end = off + length
        while off < end:
            n = min(FADVISE_STEP, end - off)
            os.posix_fadvise(fd, off, n, os.POSIX_FADV_WILLNEED)
            off += n

    def now(self):
        return time.monotonic()

    def wall(self):
        return time.time()

    def in_slice(self):
        if os.environ.get("NORN_CACHE_ASSUME_SLICE"):         # test hook: the real check needs a systemd user session
            return True
        return gp.in_gaming_slice(gp.cgroup_path(os.getpid()))

    def lower_priority(self):
        """High nice and the lowest I/O class. Returns a short text of what took effect."""
        out = []
        try:
            os.setpriority(os.PRIO_PROCESS, 0, 19)
            out.append("nice 19")
        except OSError:
            pass
        nr = SYSCALL_IOPRIO_SET.get(platform.machine())
        if nr:
            for cls, lvl, nm in ((3, 0, "idle"), (2, 7, "best-effort 7")):
                if self.libc().syscall(nr, 1, 0, (cls << 13) | lvl) == 0:
                    out.append("I/O " + nm)
                    break
        return ", ".join(out) or "default priority"

    def mem_available(self):
        """(MemAvailable, MemTotal) in bytes; None where unreadable."""
        got = {}
        try:
            with open(self.meminfo) as f:
                for line in f:
                    k, _, v = line.partition(":")
                    if k in ("MemAvailable", "MemTotal"):
                        got[k] = int(v.split()[0]) * 1024
        except (OSError, ValueError, IndexError):
            pass
        return got.get("MemAvailable"), got.get("MemTotal")

    def pressure_files(self):
        """(label, path) of the files whose pressure pauses a preload."""
        return [("memory", self.pressure_dir + "/memory"), ("io", self.pressure_dir + "/io"),
                ("memory", gp.GAMING + "/memory.pressure"), ("io", gp.GAMING + "/io.pressure")]

    def io_path(self, reaper):
        return io_pressure_path(reaper)

    def io_totals(self, path):
        """The io.pressure total= counters (some, full) of one file; None where it is missing."""
        return psi_totals(path) if path else None

    def game_anon(self):
        """Anonymous memory (the game's own, not page cache) charged to gaming.slice now, or None."""
        try:
            with open(gp.GAMING + "/memory.stat") as f:
                for line in f:
                    if line.startswith("anon "):
                        return int(line.split()[1])
        except (OSError, ValueError, IndexError):
            pass
        return None

    def proc_tree(self, root):
        procs = gp.scan()
        return [p for p in gp.descendants(procs, root) if p in procs]

    def proc_counters(self, pid):
        """(major faults, read bytes) of one process; None where unreadable."""
        try:
            with open("/proc/%d/stat" % pid, "rb") as f:
                raw = f.read().decode("utf-8", "replace")
            maj = int(raw[raw.rfind(")") + 2:].split()[7])
            rb = None
            with open("/proc/%d/io" % pid) as f:
                for line in f:
                    if line.startswith("read_bytes:"):
                        rb = int(line.split()[1])
            return maj, rb
        except (OSError, ValueError, IndexError):
            return None


def probe_object():
    """An open file descriptor that this process owns, holding one page of data."""
    if hasattr(os, "memfd_create"):
        try:
            fd = os.memfd_create("norn-probe")
            os.write(fd, b"\0" * PAGE)
            return fd
        except OSError:
            pass
    import tempfile
    d = cache_dir()
    ensure_dir(d)
    fd, path = tempfile.mkstemp(prefix="probe", dir=d)
    try:
        os.write(fd, b"\0" * PAGE)
        return fd
    finally:
        os.unlink(path)


def cachestat_probe(sysobj=None):
    """"" when cachestat() works here, else why not (the feature is then switched off)."""
    s = sysobj or Sys()
    # the kernel refuses cachestat() on a file the caller neither owns nor can write, so this program's own file (root-owned
    # in the .deb) proves nothing: probe an object of ours, a page of an anonymous memory file (else a temp file we own)
    try:
        fd = probe_object()
    except OSError as e:
        return "cannot make a test file: %s" % e
    try:
        s.cachestat(fd, 0, 0)
        return ""
    except OSError as e:
        if e.errno == errno.ENOSYS:
            return "this kernel has no cachestat() (needs Linux 6.5 or newer)"
        if e.errno == errno.EPERM:
            return "cachestat() is blocked here (not permitted)"
        return "cachestat() failed: %s" % e
    finally:
        os.close(fd)


# ---- pressure and storage wait --------------------------------------------------------------------

def psi_avg10(path):
    """The 'some avg10' percent of a pressure file, or None."""
    try:
        with open(path) as f:
            for line in f:
                if line.startswith("some "):
                    for tok in line.split():
                        if tok.startswith("avg10="):
                            return float(tok[6:])
    except (OSError, ValueError):
        pass
    return None


def pressure_reason(sysobj):
    """"" when preloading may go on, else which pressure is too high."""
    for label, path in sysobj.pressure_files():
        v = psi_avg10(path)
        if v is not None and v >= PRESSURE_LIMITS[label]:
            return "%s pressure %.0f%%" % (label, v)
    return ""


def psi_totals(path):
    """{"some": microseconds, "full": microseconds} from the total= counters of a pressure file; None where the file
    is missing or unreadable."""
    out = {}
    try:
        with open(path) as f:
            for line in f:
                kind, _, rest = line.partition(" ")
                for tok in rest.split():
                    if tok.startswith("total="):
                        out[kind] = int(tok[6:])
    except (OSError, ValueError):
        return None
    return out if "some" in out and "full" in out else None


def wait_seconds(a, b):
    """(some, full) seconds waited between two psi_totals reads. None if either read is missing or a counter went
    backwards (the group was recreated): unknown, never a made-up number."""
    if not a or not b:
        return None
    d = {k: b[k] - a[k] for k in ("some", "full")}
    return None if min(d.values()) < 0 else (d["some"] / 1e6, d["full"] / 1e6)


def io_pressure_path(reaper):
    """The game's own cgroup if it has one below gaming.slice, else gaming.slice itself."""
    cg = gp.cgroup_path(reaper) if reaper else None
    if gp.in_gaming_slice(cg):
        p = gp.CG + cg + "/io.pressure"
        if os.path.exists(p):
            return p
    return gp.GAMING + "/io.pressure"


# ---- candidate files ------------------------------------------------------------------------------

def acceptable_root(path, home=None):
    """A directory worth caching: absolute, not the filesystem root, not the home directory or a parent of it."""
    home = os.path.realpath(home or os.path.expanduser("~"))
    if not path or not os.path.isabs(path):
        return False
    p = os.path.normpath(path)
    if p == "/" or (home + "/").startswith(p.rstrip("/") + "/"):
        return False
    try:
        return stat.S_ISDIR(os.lstat(p).st_mode)          # a root that is itself a symlink is not followed
    except OSError:
        return False


def tidy_roots(roots, home=None):
    """Existing acceptable roots, normalised, without duplicates and without roots inside another root."""
    got = []
    for r in roots:
        r = os.path.normpath(r) if r else r
        if acceptable_root(r, home) and r not in got:
            got.append(r)
    return [r for r in got if not any(o != r and (r + "/").startswith(o + "/") for o in got)]


def iter_files(roots, cap=MAX_FILES, uid=None, tick=None, state=None):
    """Streams (path, size, mtime_ns) of regular, non-empty files owned by the user, never following a symlink (a link is
    skipped whatever it points at). Walk order is by name so a cap cuts the same files every time. tick() is called
    every directory and every 256 entries (it may raise Stop). state["capped"] is set when the cap cut the walk."""
    uid = os.getuid() if uid is None else uid
    n = 0
    for root in roots:
        todo = [(root, 0)]
        while todo:
            d, depth = todo.pop()
            if tick:
                tick()
            try:
                ents = sorted(os.scandir(d), key=lambda e: e.name)
            except OSError:
                continue
            subs = []
            for k, e in enumerate(ents):
                if tick and k % 256 == 255:
                    tick()
                try:
                    if e.is_symlink():
                        continue
                    if e.is_dir(follow_symlinks=False):
                        if depth < MAX_DEPTH:
                            subs.append((e.path, depth + 1))
                    elif e.is_file(follow_symlinks=False):
                        st = e.stat(follow_symlinks=False)
                        if st.st_uid == uid and st.st_size > 0:
                            if n >= cap:
                                if state is not None:
                                    state["capped"] = True
                                return
                            n += 1
                            yield e.path, st.st_size, st.st_mtime_ns
                except OSError:
                    continue
            del ents
            todo.extend(reversed(subs))


def list_files(roots, cap=MAX_FILES, uid=None, tick=None):
    """([(path, size, mtime_ns)], capped): iter_files collected into a list (tests and small folders)."""
    state = {}
    out = list(iter_files(roots, cap, uid, tick, state))
    return out, bool(state.get("capped"))


class Stop(Exception):
    """The session was told to stop (or its parent went away) during a long step."""


def open_checked(path, size=None, mtime=None):
    """An fd for a regular file owned by the user that has not changed (size, mtime), never through a link; or None."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and (size is None or (st.st_size, st.st_mtime_ns) == (size, mtime)):
            return fd
    except OSError:
        pass
    os.close(fd)
    return None


def cached_chunks(sysobj, fd, size):
    """Set of chunk numbers of the file that are (mostly) in the page cache."""
    n = (size + CHUNK - 1) // CHUNK
    pages = (size + PAGE - 1) // PAGE
    total = sysobj.cachestat(fd, 0, 0)
    if total <= 0:
        return set()
    if total >= pages:
        return set(range(n))
    if n == 1:
        return {0} if total * 2 >= pages else set()
    out = set()
    for i in range(n):
        ln = min(CHUNK, size - i * CHUNK)
        if sysobj.cachestat(fd, i * CHUNK, ln) * 2 >= (ln + PAGE - 1) // PAGE:
            out.add(i)
    return out


_SETS = {}


def shared(chunks):
    """Equal small sets are stored once (a game folder has hundreds of thousands of one-chunk files)."""
    if len(chunks) > 4:
        return chunks
    k = frozenset(chunks)
    return _SETS.setdefault(k, k)


def snapshot(sysobj, roots, tick=None, cap=MAX_FILES, keep=(), stats=None, ref=None, ignore=(), since=None, names=None,
             out=None):
    """({path: (size, mtime_ns)}, {path: set of cached chunks}, capped, files seen), streamed so a modlist of 350,000 files
    costs little memory: info holds only the files named in keep (the profile), cached only files with cached chunks.
    With ref (the first scan) cached holds only chunks that were not cached there and are not in ignore: nothing else is
    ever looked at, because a chunk that was cached at the start tells nothing about the game. ignore also applies to the
    first scan itself, when it is taken again after a switch to another profile (our own earlier preload is not "cached before"). names interns the paths
    (one string per file for the whole session). With since, out["fresh"] gets the files modified at or after that time."""
    info, cached, state, n = {}, {}, {}, 0
    fresh = set()
    for p, size, mt in iter_files(roots, cap, None, tick, state):
        n += 1
        if names is not None:
            p = names.setdefault(p, p)
        if stats is not None:
            stats["chunks"] = stats.get("chunks", 0) + (size + CHUNK - 1) // CHUNK
        if since is not None and mt / 1e9 >= since:
            fresh.add(p)
        fd = open_checked(p, size, mt)
        if fd is None:
            continue
        try:
            c = cached_chunks(sysobj, fd, size)
            if ref is not None and c:
                c = c - ref.get(p, frozenset()) if p in ref else c
            if ignore and c:
                c = {i for i in c if (p, i) not in ignore}
            if c:
                cached[p] = shared(c)
            if p in keep:
                info[p] = (size, mt)
        except OSError:
            pass
        finally:
            os.close(fd)
    if out is not None:
        out["fresh"] = fresh
    return info, cached, bool(state.get("capped")), n


# ---- plain words for the window ---------------------------------------------------------------------

NOT_YET = "not measured yet"


def when(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if isinstance(ts, (int, float)) else "?"


def pair(a, b, fmt_fn):
    """'with / without' (the column header says which is which); a side not measured yet says "not yet"."""
    if a is None and b is None:
        return NOT_YET
    return "%s / %s" % (fmt_fn(a) if a is not None else "not yet", fmt_fn(b) if b is not None else "not yet")


def wait_sentence(w):
    """The storage wait in words, with the verdict. The numbers include everything that waited in the measured group."""
    if not w or w.get("first3_some") is None:
        return NOT_YET
    span = w.get("first3_s") or 0
    if span < 170:          # the game ended before the 3 minute scan: the first part is the whole session
        return "waited on storage for %.0f s of the whole session (it ran %d s, under 3 minutes)" % (w["first3_some"], span)
    out = "waited on storage for %.0f s of the first 3 minutes" % w["first3_some"]
    if w.get("session_some") is not None:
        out += " and %.0f s in the whole session" % w["session_some"]
    return out


def format_row(s):
    """Column texts and a detail text for one summary, in plain words."""
    lp = s.get("last_preload")
    st = s.get("stats") or {}
    wt = s.get("wait")
    v = s.get("verdict")
    rate = s.get("hit_rate")
    detail = ["%s: %s%s." % (s.get("name", "?"), wait_sentence(wt),
                             " - " + VERDICT_TEXT[v] if v in VERDICT_TEXT else "")]
    detail.append("That wait covers everything in the measured group (other programs there, and the preloader's own "
                  "reads), nothing is subtracted.")
    if wt and wt.get("first3_some") is not None and (wt.get("first3_s") or 0) < 170:
        detail.append("The last session ran under 3 minutes, so the first-3-minutes numbers cover the whole session.")
    if rate is not None:
        detail.append("The hit rate is an upper estimate: the kernel also reads ahead beside what the game asks for, so some "
                      "held-back pieces count as used that the game never needed.")
    if s.get("capped"):
        detail.append("This game has more than %s files; only the first %s (in name order) are used." % (format(MAX_FILES, ","), format(MAX_FILES, ",")))
    for r in s.get("budget_reasons") or []:
        detail.append("The preload budget is halved: %s." % r)
    return {
        "name": str(s.get("name", "?")) + (" (over the file limit)" if s.get("capped") else ""), "key": s.get("key", ""),
        "sessions": str(s.get("sessions", 0)),
        "profile": gp.fmt(s.get("profile_bytes", 0)) + (" + %s guessed" % gp.fmt(s["probable_bytes"]) if s.get("probable_bytes") else ""),
        "last": NOT_YET if not lp else "%s, %s, %s" % (gp.fmt(lp.get("bytes", 0)), when(lp.get("at")), lp.get("why", "?")),
        "hit": NOT_YET if rate is None else "up to %d%% (%d sessions)" % (rate * 100, s.get("hit_sessions", 0)),
        "faults": pair((st.get("with") or {}).get("majflt"), (st.get("without") or {}).get("majflt"), lambda x: "{:,.0f}".format(x)),
        "read": pair((st.get("with") or {}).get("read_bytes"), (st.get("without") or {}).get("read_bytes"), lambda x: gp.fmt(int(x))),
        "storage": VERDICT_SHORT.get(v, NOT_YET) if wt else NOT_YET,
        "detail": " ".join(detail)}


def l3_text(status):
    """The current L3 shares and occupancy in words, from the root service's answer (GetStatus)."""
    if not status:
        return "The root service did not answer, so the L3 split is %s." % NOT_YET
    if status.get("helper") != "ok":
        return "The root service is not running, so the L3 split is %s." % NOT_YET
    f = (status.get("features") or {}).get("cache_split") or {}
    if not f.get("supported"):
        return "L3 split: %s." % (f.get("reason") or "not supported")
    l3 = status.get("l3") or {}
    if not f.get("applied") or not l3:
        return "The L3 split is not in place now (%s)." % (f.get("reason") or "no game running")
    n, tot = l3.get("ways_background"), l3.get("ways_total")
    mode = "adapts between %d and %d ways" % (l3.get("ways_min", n), l3.get("ways_max", n)) \
        if l3.get("mode") == "auto" else "fixed in /etc/norn.conf"
    lines = ["Background work holds %d of %d ways (%s); the game keeps the other %d and may use all %d." % (n, tot, mode, tot - n, tot)]
    if l3.get("note"):
        lines.append("Staying at the default: %s." % l3["note"])
    for g, label in (("game", "Game"), ("background", "Background")):
        o, sh, bw = l3.get(g + "_occupancy_mib"), l3.get(g + "_share_mib"), l3.get(g + "_bandwidth_mib_s")
        lines.append("%s: occupancy %s of a %s share, memory traffic %s." % (
            label, "%s MiB" % format(o, ",") if o is not None else NOT_YET, "%s MiB" % format(sh, ",") if sh is not None else NOT_YET,
            "%s MiB/s" % format(bw, ",") if bw is not None else NOT_YET))
    return "\n".join(lines)


# ---- game roots: install folder, Proton prefix, Mod Organizer 2 folders ---------------------------------

def drive_root(prefix, letter):
    """Where a Wine drive letter points: the dosdevices link of the prefix (one level), C: falls back to drive_c."""
    link = os.path.join(prefix, "dosdevices", letter.lower() + ":")
    try:
        t = os.readlink(link)
        return os.path.normpath(t if os.path.isabs(t) else os.path.join(os.path.dirname(link), t))
    except OSError:
        return os.path.join(prefix, "drive_c") if letter.lower() == "c" else None


def qt_value(v):
    """A QSettings string value: @ByteArray(...) wrapper and quotes removed, doubled backslashes undone."""
    v = (v or "").strip()
    if v.startswith("@ByteArray(") and v.endswith(")"):
        v = v[11:-1]
    if len(v) >= 2 and v[0] == v[-1] == '"':
        v = v[1:-1]
    return v.replace("\\\\", "\\")


def win_to_linux(value, prefix, base_dir):
    """A path from ModOrganizer.ini as a Linux path, or None. Handles %BASE_DIR%, Z: (the root), other drive letters
    through the prefix, plain Linux paths and relative paths (relative to base_dir)."""
    p = qt_value(value)
    if "%BASE_DIR%" in p.upper():
        p = re.sub("%BASE_DIR%", lambda m: base_dir or "", p, flags=re.I)
    if not p:
        return None
    m = re.match(r"^([A-Za-z]):[\\/]*(.*)$", p)
    if m:
        root = "/" if m.group(1).lower() == "z" else (drive_root(prefix, m.group(1)) if prefix else None)
        return os.path.normpath(os.path.join(root, m.group(2).replace("\\", "/"))) if root else None
    if p.startswith("/"):
        return os.path.normpath(p.replace("\\", "/"))
    return os.path.normpath(os.path.join(base_dir or "", p.replace("\\", "/"))) if base_dir else None


INI_KEYS = ("gamepath", "base_directory", "mod_directory", "overwrite_directory")


def parse_ini(text):
    """{lower-case key: raw value} for the keys we use; sections are ignored, the first occurrence wins."""
    out = {}
    for line in text.splitlines():
        k, sep, v = line.partition("=")
        k = k.strip().lower()
        if sep and k in INI_KEYS and k not in out:
            out[k] = v.strip()
    return out


def mo2_roots(ini_path, prefix):
    """(roots, instance directory) from a ModOrganizer.ini: mod, overwrite and game (stock game) folders."""
    inst = os.path.dirname(os.path.abspath(ini_path))
    try:
        with open(ini_path, encoding="utf-8", errors="replace") as f:
            vals = parse_ini(f.read(65536 * 4))
    except OSError:
        return [], inst
    base = win_to_linux(vals["base_directory"], prefix, inst) if "base_directory" in vals else inst
    base = base or inst
    roots = []
    for key, default in (("mod_directory", "%BASE_DIR%/mods"), ("overwrite_directory", "%BASE_DIR%/overwrite"),
                         ("gamepath", None)):
        v = vals.get(key, default)
        r = win_to_linux(v, prefix, base) if v else None
        if r:
            roots.append(r)
    return roots, inst


def find_mo2_ini(mo2_pid, prefix, proc="/proc"):
    """The ModOrganizer.ini of a running Mod Organizer 2: its working directory, its own path from the command line,
    else the newest global instance in the prefix."""
    cands = []
    try:
        cands.append(os.path.join(os.readlink("%s/%d/cwd" % (proc, mo2_pid)), "ModOrganizer.ini"))
    except OSError:
        pass
    try:
        with open("%s/%d/cmdline" % (proc, mo2_pid), "rb") as f:
            for a in f.read().decode("utf-8", "replace").split("\0"):
                if a.lower().endswith("modorganizer.exe"):
                    lp = win_to_linux(a, prefix, None)
                    if lp:
                        cands.append(os.path.join(os.path.dirname(lp), "ModOrganizer.ini"))
    except OSError:
        pass
    for c in cands:
        try:
            st = os.lstat(c)
            if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid():
                return c
        except OSError:
            continue
    if prefix:
        import glob
        g = glob.glob(os.path.join(glob.escape(prefix), "drive_c", "users", "*", "AppData", "Local", "ModOrganizer", "*", "ModOrganizer.ini"))
        g = [x for x in g if os.path.isfile(x) and not os.path.islink(x)]
        if g:
            return max(g, key=lambda x: os.stat(x).st_mtime)
    return None


def session_id(pid, proc="/proc"):
    try:
        with open("%s/%d/stat" % (proc, pid), "rb") as f:
            raw = f.read().decode("utf-8", "replace")
        return int(raw[raw.rfind(")") + 2:].split()[3])
    except (OSError, ValueError, IndexError):
        return None


def find_mo2(procs, reaper, proc="/proc"):
    """The pid of a Mod Organizer 2 process that belongs to this game's session: under its reaper, or sharing its
    session id. None if there is none."""
    cands = [p for p in procs.values() if gp.is_launcher(p, {"modorganizer.exe"})]
    if not cands:
        return None
    tree = set(gp.descendants(procs, reaper))
    for p in sorted(cands, key=lambda p: p.pid):
        if p.pid in tree:
            return p.pid
    sid = session_id(reaper, proc)
    for p in sorted(cands, key=lambda p: p.pid):
        if sid is not None and session_id(p.pid, proc) == sid:
            return p.pid
    return None


def shortcut_entry(appid, home=None):
    """The shortcuts.vdf entry (name, exe, start dir) of a non-Steam shortcut, or None."""
    import glob
    try:
        n = int(appid)
    except ValueError:
        return None
    n = (n >> 32 if n >= 1 << 32 else n) & 0xFFFFFFFF
    for root in gp.steam_roots(home):
        for path in sorted(glob.glob(os.path.join(glob.escape(root), "userdata", "*", "config", "shortcuts.vdf"))):
            try:
                with open(path, "rb") as f:
                    data = gp.parse_binary_vdf(f.read(8 << 20))
            except OSError:
                continue
            found = []

            def walk(d):
                if isinstance(d.get("appid"), int) and d["appid"] & 0xFFFFFFFF == n:
                    found.append(d)
                for v in d.values():
                    if isinstance(v, dict):
                        walk(v)
            walk(data)
            if found:
                e = found[0]
                return {"name": str(e.get("appname", "")), "exe": str(e.get("exe", "")).strip('"'),
                        "dir": str(e.get("startdir", "")).strip('"')}
    return None


def short_hash(text, n=10):
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:n]


def resolve_game(appid, mo2_pid=None, home=None, proc="/proc"):
    """{"key", "roots", "notes"} for a Steam game or shortcut: install folder, Proton prefix and, with Mod Organizer 2,
    its mod, overwrite and stock game folders. The key is the AppId (for a shortcut its identity) plus the MO2
    instance folder, so each modlist has its own profile."""
    libs = gp.steam_libraries(home)
    roots, notes, prefix = [], [], None
    key = "steam-%s" % re.sub(r"[^0-9]", "", appid)
    if gp.is_non_steam(appid):
        ent = shortcut_entry(appid, home)
        key = "shortcut-%s" % re.sub(r"[^0-9]", "", appid)
        if ent:
            key += "-" + short_hash(ent["name"] + "\0" + ent["exe"], 8)
            if ent["dir"]:
                roots.append(ent["dir"])
    else:
        for lib in libs:
            try:
                with open("%s/steamapps/appmanifest_%s.acf" % (lib, appid), encoding="utf-8", errors="replace") as f:
                    inst = gp.parse_vdf(f.read()).get("AppState", {}).get("installdir")
            except OSError:
                continue
            if inst and "/" not in inst and inst not in (".", ".."):
                roots.append("%s/steamapps/common/%s" % (lib, inst))
                break
    for lib in libs:
        pfx = "%s/steamapps/compatdata/%s/pfx" % (lib, re.sub(r"[^0-9]", "", appid))
        if os.path.isdir(pfx):
            prefix = pfx
            roots.append(pfx)
            break
    if mo2_pid:
        ini = find_mo2_ini(mo2_pid, prefix, proc)
        if ini:
            more, inst = mo2_roots(ini, prefix)
            roots += more
            key += "+mo2-" + short_hash(os.path.realpath(inst))
            notes.append("Mod Organizer 2 instance: %s" % os.path.basename(inst))
        else:
            notes.append("Mod Organizer 2 is running but its ModOrganizer.ini was not found")
    return {"key": key, "roots": tidy_roots(roots, home), "notes": notes}


# ---- the session: learn, preload, measure ---------------------------------------------------------------

def bucket(salt, path, idx):
    return int.from_bytes(hashlib.blake2b(("%s\0%s\0%d" % (salt, path, idx)).encode("utf-8", "replace"), digest_size=4).digest(),
                          "little") % BUCKETS


def held_bucket(prof):
    """The bucket held back this launch: it rotates by one each session, so every chunk is held once in BUCKETS launches."""
    return prof["sessions"] % BUCKETS


def prune(prof, info):
    """Drop entries of files that are gone or whose size or mtime changed. Returns how many files were dropped."""
    gone = [p for p, e in prof["files"].items() if p not in info or info[p] != (e["s"], e["m"])]
    for p in gone:
        del prof["files"][p]
    return len(gone)


def preload_order(prof, hold=True):
    """[(path, chunk, size_of_file)] best first: chunks confirmed in the first 3 minutes, then probable early chunks
    (guessed from a cold start, not yet confirmed), then the rest; each group by score. The held-back bucket is left out."""
    held = held_bucket(prof) if hold and prof["sessions"] > 0 else None
    rows = []
    for p, e in prof["files"].items():
        for i, (score, early) in e["c"].items():
            if held is not None and bucket(prof["salt"], p, i) == held:
                continue
            rows.append((0 if early == 1 else (1 if early >= PROBABLE else 2), -score, p, i, e["s"]))
    rows.sort()
    return [(p, i, s) for _e, _s, p, i, s in rows]


def held_set(prof):
    held = held_bucket(prof)
    return {(p, i) for p, e in prof["files"].items() for i in e["c"] if bucket(prof["salt"], p, i) == held} \
        if prof["sessions"] > 0 else set()


def file_stat(p):
    try:
        st = os.stat(p, follow_symlinks=False)
        return st.st_size, st.st_mtime_ns
    except OSError:
        return None


def learn(prof, info, s0, s1, s2, preloaded, skipped, early_all=False, stat=None, probable_cap=1 << 40, cold=None,
          looked=None):
    """Fold one session into the profile. s1 and s2 hold only chunks that were not cached at the first scan s0 (see
    snapshot); stat(path) gives (size, mtime_ns) of a file that is not in info.
    Chunks we did not observe (cached at the start, or preloaded by us) keep their score: their state says nothing about
    the game. Chunks we did observe (cold, not preloaded: held back, or beyond the budget) go up by 1 (capped) when the
    game loaded them and are halved when it did not, and drop below SCORE_FLOOR. New chunks that became cached start at
    SCORE_START; chunks already cached at the start that are not in the profile are probable early reads (the scan may have
    come after the game began reading) and start lower, at SCORE_PROBABLE, with their own mark: at most probable_cap of them
    per session (smaller files first, then shallower paths, then path order), never above their start score unless seen used.
    A probable chunk ages (one launch older) only when it was really observed unused: not cached at the first scan, not
    preloaded, not skipped, and not loaded; it is dropped after PROBABLE_LAUNCHES such launches. Seen in the first scan
    again on a cold start it starts over (age 0). probable_cap 0 adds none (a warm start); cold defaults to probable_cap > 0.
    looked: the files the 3-minute scan really looked at, None for all of them. A profile file it did not look at keeps its
    early marks and is not judged unused: it may have been read early and evicted before the final scan."""
    if cold is None:
        cold = probable_cap > 0

    def meta(p):
        return info.get(p) or (stat(p) if stat else None)

    def skip(p, i):
        return i in s0.get(p, ()) or (p, i) in preloaded or (p, i) in skipped

    for p, e in list(prof["files"].items()):
        a, b = s1.get(p, ()), s2.get(p, ())
        judged = looked is None or p in looked
        for i, v in list(e["c"].items()):
            if v[1] >= PROBABLE:
                if skip(p, i):
                    if cold and i in s0.get(p, ()):
                        v[1] = PROBABLE                              # seen in the first scan again: the guess stands
                elif i in a or i in b:
                    v[0] = min(v[0] + 1.0, SCORE_CAP)               # seen used: an ordinary chunk from now on
                    if judged:
                        v[1] = int(early_all or i in a)
                elif judged:
                    v[1] += 1                                        # observed and not loaded
                    if v[1] - PROBABLE >= PROBABLE_LAUNCHES:
                        del e["c"][i]
                continue
            if skip(p, i):
                continue
            if i in a or i in b:
                v[0] = min(v[0] + 1.0, SCORE_CAP)
                if judged:
                    v[1] = early_all or i in a
            elif judged:
                v[0] *= UNUSED
                if v[0] < SCORE_FLOOR:
                    del e["c"][i]
        if not e["c"]:
            del prof["files"][p]
    for snap in (s1, s2):
        for p, cs in snap.items():
            m = None
            for i in cs:
                if skip(p, i) or (p in prof["files"] and i in prof["files"][p]["c"]):
                    continue
                m = m or meta(p)
                if m is None:
                    break
                e = prof["files"].setdefault(p, {"s": m[0], "m": m[1], "c": {}})
                e["c"][i] = [SCORE_START, early_all or i in s1.get(p, ())]
    cand = []
    for p, cs in s0.items() if probable_cap > 0 else ():
        m = None
        for i in cs:
            if (p, i) in preloaded or (p, i) in skipped or (p in prof["files"] and i in prof["files"][p]["c"]):
                continue
            m = m or meta(p)
            if m is None:
                break
            cand.append((m[0], p.count("/"), p, i, m))
    cand.sort(key=lambda c: c[:4])
    for _sz, _d, p, i, m in cand[:probable_cap]:
        e = prof["files"].setdefault(p, {"s": m[0], "m": m[1], "c": {}})
        e["c"][i] = [SCORE_PROBABLE, PROBABLE]


def start_chunks(prof, s0, candidate_chunks, mem_total):
    """(cached, total) chunks for the warm-or-cold decision at the first scan. With a profile: its own chunks, how many of
    them are cached. Without one: everything cached, against the candidate chunks but at most what fits in RAM (a game
    folder far larger than memory can never look warm)."""
    if prof["files"]:
        total = chunk_total(prof)
        return sum(1 for p, e in prof["files"].items() for i in e["c"] if i in s0.get(p, ())), total
    total = candidate_chunks if not mem_total else min(candidate_chunks, mem_total // CHUNK)
    return sum(len(c) for c in s0.values()), total


def hit_numbers(prof, held, s0, s1, s2):
    """(held and measurable, used) over the held-back chunks: measurable means not cached at the start. Used means cached
    at a scan, which includes what the kernel's own read-ahead pulled in next to what the game read, so the share is an
    upper estimate."""
    seen = set()
    for snap in (s1, s2):
        for p, cs in snap.items():
            seen.update((p, i) for i in cs)
    meas = [k for k in held if k[1] not in s0.get(k[0], ())]
    return len(meas), sum(1 for k in meas if k in seen)


class FinalTimeout(Stop):
    """The final scan after the game exited ran over FINAL_SCAN_S."""


class Session:
    """One game session in the child process. io.poll(timeout) returns the event lines that arrived ("play", "exit",
    "stop", "mo2 PID") and waits up to timeout seconds for one; it is the only place the session sleeps, so events are
    noticed at once. play: the game became active. exit: it ended; the final scan and save still run (bounded by
    FINAL_SCAN_S), so a stop or the end of the pipe after it changes nothing. stop: abort, nothing is learned. mo2 PID: a
    Mod Organizer 2 showed up after the start; resolver(pid) gives the new key and folders."""

    def __init__(self, key, name, roots, io, sysobj=None, limit_bytes=None, cdir=None, reaper=None, log_fn=log, resolver=None):
        self.key, self.name, self.roots, self.io = key, name, roots, io
        self.sys = sysobj or Sys()
        self.limit = limit_bytes
        self.cdir = cdir or cache_dir()
        self.reaper = reaper
        self.log = log_fn
        self.resolver = resolver
        self.prof = empty_profile()
        self.played = None          # monotonic time of "play"
        self.first_done = False
        self.looked = None          # see learn()
        self.stopped = False
        self.exited = False
        self.exit_at = None
        self.pending_mo2 = None
        self.preloaded, self.skipped = set(), set()
        self.loaded = 0
        self.last = None
        self.counters0 = {}
        self.t_start = self.sys.wall()
        self.io_path = None
        self.io0 = self.io1 = self.io_last = None       # (time, totals) pairs; io0 is the start
        self.peak = 0
        self.last_sample = 0.0
        self.todo = None
        self.why = ""
        self.cold = True
        self.allowed0 = 0           # the budget this launch's preload started with
        self.wanted0 = 0            # the bytes the profile asked to preload
        self.switched = False       # moved to a Mod Organizer 2 profile after the start: the counters mix two preloads

    # events -----------------------------------------------------------------------------------------
    def pump(self, timeout=0):
        for ev in self.io.poll(timeout):
            if ev == "play" and self.played is None:
                self.played = self.sys.now()
                self.on_play()
            elif ev == "exit":
                if not self.exited:
                    self.exited, self.exit_at = True, self.sys.now()
            elif ev == "stop":
                if not self.exited:                          # after exit the final scan is allowed to finish
                    self.stopped = True
            elif ev.startswith("mo2 ") and ev[4:].isdigit():
                self.pending_mo2 = int(ev[4:])
        if self.stopped:
            raise Stop()

    def tick(self):
        """Called inside long scans and walks: events are seen, and the final scan has a time limit."""
        self.pump(0)
        if self.exited and self.sys.now() - self.exit_at > FINAL_SCAN_S:
            raise FinalTimeout()

    def on_play(self):
        self.io_path = self.sys.io_path(self.reaper)             # resolved once: counters of two files are never subtracted
        t = self.sys.io_totals(self.io_path)
        self.io0 = (self.sys.now(), t) if t else None
        self.io_last = self.io0
        self.counters0 = self.read_counters()
        self.last_sample = self.sys.now()

    def sample(self):
        """Every IO_SAMPLE_S while the game runs: the storage wait counters (the last good one is the fallback if the file
        is gone at the end) and the game's anonymous memory (for the next budget)."""
        if self.played is None or self.sys.now() - self.last_sample < IO_SAMPLE_S:
            return
        self.last_sample = self.sys.now()
        t = self.sys.io_totals(self.io_path)
        if t:
            self.io_last = (self.sys.now(), t)
        a = self.sys.game_anon()
        if a is not None:
            self.peak = max(self.peak, a)

    def read_counters(self):
        out = {}
        if self.reaper:
            for pid in self.sys.proc_tree(self.reaper):
                c = self.sys.proc_counters(pid)
                if c and c[1] is not None:
                    out[pid] = c
        return out

    def counter_delta(self):
        now = self.read_counters()
        if not now:
            return None
        return (sum(max(c[0] - self.counters0.get(p, (0, 0))[0], 0) for p, c in now.items()),
                sum(max(c[1] - self.counters0.get(p, (0, 0))[1], 0) for p, c in now.items()))

    def save(self, summary_only=False):
        p = paths(self.key, self.cdir)
        try:
            if os.path.exists(p["forgotten"]) and os.stat(p["forgotten"]).st_mtime >= self.t_start - 1:
                return False                 # forgotten while this session ran
            if not summary_only:
                data = dump_profile(self.prof)
                if data:
                    write_private(p["profile.json"], data)
            write_summary(self.key, self.name, self.prof, self.cdir)
            return True
        except OSError as e:
            self.log("could not save the profile of %s: %s" % (self.name, e))
            return False

    def budget(self):
        """Bytes this session may still preload: the user's limit (automatic: at most AUTO_MAX_FRACTION of RAM) and what
        memory leaves above the reserve and above the game's recorded peak (its anonymous memory) that it has not reached
        yet. MemAvailable counts the page cache we filled as available, so what we hold is subtracted from the bound."""
        a, total = self.sys.mem_available()
        if a is None or total is None:
            return 0
        peak = max(self.prof.get("peak", 0), self.peak)
        room = a - max(MIN_RESERVE, int(total * RESERVE_FRACTION)) - max(peak - (self.sys.game_anon() or 0), 0)
        cap = self.limit if self.limit is not None else total * AUTO_MAX_FRACTION
        return int(max(min(room, cap) - self.loaded, 0))

    # the run ----------------------------------------------------------------------------------------
    def run(self):
        try:
            self.run_inner()
        except FinalTimeout:
            self.log("%s: the final scan took longer than %d s; nothing learned from this session" % (self.name, FINAL_SCAN_S))
        except Stop:
            self.log("%s: stopped; nothing learned from this session" % self.name)
        return 0

    def begin(self):
        """Load the profile for the current key, take the first scan (the baseline, before anything of ours is read) and
        start the preload."""
        self.prof = load_profile(self.key, self.cdir)
        self.stats0 = {}
        self.names = {}                 # one string per path for the whole session
        self.info0, self.s0, capped = self.scan_baseline()
        self.capped = capped
        self.log("%s: first scan done, %d files with cached parts" % (self.name, len(self.s0)))
        if capped:
            self.log("%s: more than %d files; only the first %d (in name order) are considered" % (self.name, MAX_FILES, MAX_FILES))
        dropped = prune(self.prof, self.info0)
        if dropped:
            self.log("%s: %d changed or missing files dropped from the profile" % (self.name, dropped))
        warm, total = start_chunks(self.prof, self.s0, self.stats0.get("chunks", 0), self.sys.mem_available()[1])
        self.cold = total == 0 or warm / total < COLD_START
        self.probable_cap = 0
        order = preload_order(self.prof) if self.prof["files"] else []
        self.held = held_set(self.prof) if self.prof["files"] else set()
        self.scale, why = budget_scale(self.prof)
        if why:
            self.log("%s: preload budget reduced to %d%%: %s" % (self.name, self.scale * 100, "; ".join(why)))
        self.todo = None
        self.why = ""
        if order:
            self.preload_start(order)

    def scan_baseline(self):
        """The first scan: (the profile's files, what is cached now, whether the walk was cut)."""
        info, cached, capped, _n = snapshot(self.sys, self.roots, self.tick, keep=self.prof["files"], stats=self.stats0,
                                            names=self.names, ignore=self.preloaded)
        return info, cached, capped

    def judge(self, s1, s2):
        """(what counts as cached before the game, whether the start was cold, (held and measurable, used))."""
        return self.s0, self.cold, hit_numbers(self.prof, self.held, self.s0, s1, s2)

    def check_mo2(self):
        """A Mod Organizer 2 appeared after the start (before the game): switch to its profile and folders."""
        pid, self.pending_mo2 = self.pending_mo2, None
        if pid is None or self.played is not None or not self.resolver:
            return
        res = self.resolver(pid)
        if not res or not res.get("roots") or res["key"] == self.key or not KEY_RE.match(res["key"]):
            return
        self.log("%s: Mod Organizer 2 opened; using its profile and folders" % self.name)
        if self.todo is not None:
            self.end_preload("switched to the Mod Organizer 2 profile")
        self.key, self.roots = res["key"], res["roots"]
        self.switched = True
        self.begin()

    def run_inner(self):
        self.prio = self.sys.lower_priority()
        self.pump(0)
        self.begin()
        while True:
            self.pump(0 if self.preloading() else 0.5)
            if self.exited:
                break
            self.check_mo2()
            self.sample()
            if self.played is not None and not self.first_done and self.sys.now() - self.played >= PLAY_SCAN_S:
                self.first_scan()
            if self.preloading():
                self.preload_step()
        self.finish()

    # preload ----------------------------------------------------------------------------------------
    def preload_start(self, todo):
        self.todo = todo
        self.pos = 0
        self.pre_t0 = self.sys.now()
        self.pre_bytes = 0
        self.why = ""
        self.paused_since = None
        self.recheck_at = RECHECK
        for _ in range(5):                  # the watcher moves this process into gaming.slice just after starting it
            if self.sys.in_slice():
                break
            self.pump(1)
        else:
            self.end_preload("not in gaming.slice")
            return
        self.allowed = self.allowed0 = int(self.budget() * self.scale)
        self.wanted0 = sum(max(0, min(CHUNK, size - i * CHUNK)) for _p, i, size in todo)
        self.log("%s: preloading up to %.1f GiB of %d chunks (%s)" % (self.name, self.allowed / 2**30, len(todo), self.prio))
        if self.allowed <= 0:
            self.end_preload("no memory to spare")

    def preloading(self):
        return self.todo is not None and not self.why

    def end_preload(self, why):
        self.why = why
        self.last = {"at": self.sys.wall(), "bytes": self.pre_bytes, "seconds": round(self.sys.now() - self.pre_t0, 1),
                     "why": why}
        self.prof["last_preload"] = self.last
        self.log("%s: preload ended after %.1f GiB: %s" % (self.name, self.pre_bytes / 2**30, why))
        self.todo = None
        self.save(summary_only=True)

    def preload_step(self):
        reason = pressure_reason(self.sys)
        if reason:
            if self.paused_since is None:
                self.paused_since = self.sys.now()
                self.log("%s: preload paused (%s)" % (self.name, reason))
            if self.sys.now() - self.paused_since >= PAUSE_GIVE_UP_S:
                self.end_preload("stopped: " + reason)
            else:
                self.pump(2)
            return
        self.paused_since = None
        for _ in range(BATCH):
            if self.pos >= len(self.todo):
                self.end_preload("finished")
                return
            p, i, size = self.todo[self.pos]
            self.pos += 1
            fd = open_checked(p, size, self.prof["files"][p]["m"]) if p in self.prof["files"] else None
            if fd is None:
                continue
            try:
                ln = min(CHUNK, size - i * CHUNK)
                if ln <= 0:
                    continue
                if self.sys.cachestat(fd, i * CHUNK, ln) * 2 >= (ln + PAGE - 1) // PAGE:
                    self.skipped.add((p, i))
                    continue
                if self.pre_bytes + ln > self.allowed:
                    self.end_preload("budget reached")
                    return
                self.sys.fadvise(fd, i * CHUNK, ln)
                self.preloaded.add((p, i))
                self.pre_bytes += ln
                self.loaded += ln
            except OSError:
                continue
            finally:
                os.close(fd)
            if self.pre_bytes >= self.recheck_at:
                self.recheck_at += RECHECK
                self.allowed = min(self.allowed, self.pre_bytes + int(self.budget() * self.scale))
                if self.budget() <= 0:
                    self.end_preload("limit or memory reserve reached")
                    return

    # measuring -------------------------------------------------------------------------------------
    def io_now(self):
        """(time, totals) of the wait counters from the file chosen at the start, else the last good sample."""
        t = self.sys.io_totals(self.io_path)
        return (self.sys.now(), t) if t else self.io_last

    def first_scan(self):
        """About 3 minutes into the game: what is cached now, the faults, bytes read and storage wait so far."""
        self.first_done = True
        _i, self.s1, _c, _n = snapshot(self.sys, self.roots, self.tick, keep=(), ref=self.s0,
                                       ignore=self.preloaded | self.skipped, names=self.names)
        self.c1 = self.counter_delta()
        self.io1 = self.io_now()
        self.t1 = self.sys.now()
        n, used = hit_numbers(self.prof, self.held, self.s0, self.s1, {})
        if n >= MIN_HELD:
            self.log("%s: so far at most %d%% of the held-back files were used (%d of %d)" % (self.name, used * 100 // n, used, n))

    def finish(self):
        if self.todo is not None:
            self.end_preload("game exited")
        if self.played is None:
            self.log("%s: the game never started; nothing learned" % self.name)
            return
        out = {}
        info2, s2, capped, _n = snapshot(self.sys, self.roots, self.tick, keep=self.prof["files"], ref=self.s0,
                                         ignore=self.preloaded | self.skipped, since=self.t_start - 1, names=self.names, out=out)
        early_all = not self.first_done
        s1 = self.s1 if self.first_done else s2
        io2 = self.io_now()
        s0, cold, (n, used) = self.judge(s1, s2)
        rate = used / n if n >= MIN_HELD else None          # too few held-back chunks to say anything
        # files written during the session (saves, logs, caches) were not loaded: left out
        fresh = out["fresh"]
        drop = lambda snap: {p: c for p, c in snap.items() if p not in fresh} if fresh else snap
        cap = min(max(self.budget(), 0) // CHUNK, int(PROFILE_CAP * PROBABLE_CAP_SHARE / PROBABLE_ENTRY_BYTES)) if cold else 0
        learn(self.prof, info2, drop(s0), drop(s1), drop(s2), self.preloaded, self.skipped, early_all, file_stat, cap, cold,
              self.looked)
        self.prof["sessions"] += 1
        self.prof["capped"] = capped or self.capped
        self.prof["peak"] = max(self.prof.get("peak", 0), self.peak)
        if n >= MIN_HELD:
            self.prof["hits"] = (self.prof["hits"] + [{"held": n, "used": used}])[-HISTORY:]
        delta = self.counter_delta() if not self.first_done else self.c1
        if delta:
            row = {"majflt": delta[0], "read_bytes": delta[1]}
            # a row counts as "with" only when at least WITH_SHARE of what could be preloaded (the smaller of the budget and what
            # the profile wanted) really was, and as "without" only when nothing was; a partial preload says nothing about either
            side = "without" if self.loaded == 0 else ("with" if self.loaded >= WITH_SHARE * min(self.allowed0, self.wanted0) else None)
            if side and not self.switched:           # after a switch the counters cover the first profile's preload too
                self.prof["stats"][side].append(row)
            for k in self.prof["stats"]:
                self.prof["stats"][k] = self.prof["stats"][k][-HISTORY:]
        # storage wait: some = at least one task waiting, full = all of them; all of gaming.slice (or the game's own
        # group) is included: other programs there and the preloader itself too
        first = self.io1 if self.first_done else io2
        if self.io0 and first and io2:
            w3, wall = wait_seconds(self.io0[1], first[1]), wait_seconds(self.io0[1], io2[1])
            span3 = first[0] - self.io0[0]
            if w3 is not None and span3 > 0:
                self.prof["waits"] = (self.prof["waits"] + [{
                    "first3_some": round(w3[0], 2), "first3_full": round(w3[1], 2), "first3_s": round(span3, 1),
                    "frac": w3[0] / span3, "session_some": round(wall[0], 2) if wall else None,
                    "session_full": round(wall[1], 2) if wall else None, "session_s": round(io2[0] - self.io0[0], 1),
                    "preloaded": self.loaded > 0, "cold": self.cold}])[-HISTORY:]
        self.log("%s: session learned; %d chunks in the profile%s" % (
            self.name, chunk_total(self.prof), "" if rate is None else "; at most %d%% of the held-back files were used" % (rate * 100)))
        self.save()


# ---- the child process --------------------------------------------------------------------------

class StdinEvents:
    """Event lines from the watcher on stdin; end of input or SIGTERM means stop."""

    def __init__(self, fd=0):
        self.fd, self.buf, self.eof = fd, b"", False
        self.flag = []
        signal.signal(signal.SIGTERM, lambda *_: self.flag.append(1))
        signal.signal(signal.SIGINT, lambda *_: self.flag.append(1))

    def poll(self, timeout):
        out = []
        if self.flag or self.eof:
            return ["stop"]
        try:
            r, _w, _x = select.select([self.fd], [], [], timeout)
            if r:
                data = os.read(self.fd, 4096)
                if not data:
                    self.eof = True
                    return ["stop"]
                self.buf += data
        except (OSError, ValueError, InterruptedError):
            pass
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            out.append(line.decode("utf-8", "replace").strip())
        if self.flag:
            out.append("stop")
        return out


def child_main(spec):
    reason = cachestat_probe()
    if reason:
        log("switched off: %s" % reason)
        return 1
    appid = str(spec.get("appid", ""))
    if not re.fullmatch(r"[0-9]+", appid):
        return 1
    res = resolve_game(appid, spec.get("mo2"))
    name = gp.GameNames().name(appid)
    if not res["roots"] or not KEY_RE.match(res["key"]):
        log("%s: no folders to learn from" % name)
        return 0
    for n in res["notes"]:
        log("%s: %s" % (name, n))
    lim = spec.get("limit_gib")
    sess = Session(res["key"], name, res["roots"], StdinEvents(), limit_bytes=int(lim * 2**30) if lim else None,
                   reaper=spec.get("reaper"), resolver=lambda pid: resolve_game(appid, pid))
    return sess.run()


# ---- the manager the watcher runs --------------------------------------------------------------------

class Child:
    def __init__(self, proc):
        self.proc = proc

    def send(self, line):
        try:
            self.proc.stdin.write((line + "\n").encode())
            self.proc.stdin.flush()
        except (OSError, ValueError):
            pass

    def alive(self):
        return self.proc.poll() is None

    def reap(self):
        """True once the process has ended; wait() collects it so no zombie is left."""
        try:
            self.proc.wait(timeout=0)
            return True
        except subprocess.TimeoutExpired:
            return False

    def close(self):
        try:
            self.proc.stdin.close()
        except (OSError, ValueError):
            pass


def spawn_child(spec, env=None, stdout=None):
    script = os.path.realpath(__file__)
    pr = subprocess.Popen([sys.executable, script, "session", "--spec", json.dumps(spec)], stdin=subprocess.PIPE,
                          stdout=stdout, env=env, close_fds=True, start_new_session=False)
    return Child(pr)


class CacheManager:
    """Runs inside the watcher's tick: only decides, spawns and signals; the work happens in child processes, one
    per game session. adopt(pid) moves a child into gaming.slice. Cheap when the setting is off."""
    GRACE_TICKS = 0             # a child starts at the first tick that shows a game; a Mod Organizer 2 seen later is passed on

    def __init__(self, dry=False, adopt=None, spawn=None, settings=None, probe=None, log_fn=log):
        self.dry, self.adopt, self.spawn = dry, adopt, spawn or spawn_child
        self.settings = settings or load_settings
        self.probe = probe or cachestat_probe
        self.log = log_fn
        self.seen = {}          # reaper key -> {"ticks", "child", "played", "spent"}
        self.closing = []       # children told to end; wait()ed for on each update so none stays a zombie
        self.disabled = None
        self.said = set()

    def say(self, msg):
        if msg not in self.said:
            self.said.add(msg)
            self.log(msg)

    def retire(self, ch):
        ch.close()
        self.closing.append(ch)

    def reap(self, wait_s=0):
        """Collect the children that have ended; after wait_s seconds (at shutdown) give up on the rest."""
        end = time.monotonic() + wait_s
        while True:
            self.closing = [c for c in self.closing if not c.reap()]
            if not self.closing or time.monotonic() >= end:
                return
            time.sleep(0.05)

    def update(self, procs, games, launchers=None):
        self.reap()
        st = self.settings()
        if not st["enabled"]:
            self.stop_all()
            return
        if self.disabled is None:
            self.disabled = self.probe()
            if self.disabled:
                self.say("RAM cache switched off: %s" % self.disabled)
        if self.disabled:
            return
        live = set()
        for pid, p in procs.items():
            if not gp.is_reaper(p):
                continue
            k = (pid, p.start)
            live.add(k)
            s = self.seen.setdefault(k, {"ticks": 0, "child": None, "played": False, "spent": False, "done": False,
                                         "mo2": None})
            s["ticks"] += 1
            active = pid in games
            ch = s["child"]
            if ch is not None and not ch.alive():
                s["child"], ch, s["done"] = None, None, True        # it ended by itself: not started again for this play
            if not active:
                s["done"] = False
            if ch is None and not s["done"] and s["ticks"] > self.GRACE_TICKS:
                mo2 = find_mo2(procs, pid)
                if active or (mo2 and not s["spent"]):
                    s["child"], s["played"], s["spent"], s["mo2"] = self.start(pid, gp.appid(p), mo2, st), False, True, mo2
                    s["done"] = s["child"] is None             # a dry run: said once
                    ch = s["child"]
            if ch is not None and not s["played"] and s["mo2"] is None:
                mo2 = find_mo2(procs, pid)
                if mo2:
                    s["mo2"] = mo2
                    ch.send("mo2 %d" % mo2)
            if ch is not None:
                if active and not s["played"]:
                    s["played"] = True
                    ch.send("play")
                elif not active and s["played"]:
                    ch.send("exit")
                    self.retire(ch)
                    s["child"], s["played"] = None, False
        for k in [k for k in self.seen if k not in live]:
            s = self.seen.pop(k)
            if s["child"] is not None:
                s["child"].send("exit" if s["played"] else "stop")
                self.retire(s["child"])

    def start(self, pid, appid, mo2, st):
        if self.dry:
            self.log("would learn and preload game AppId=%s%s" % (appid, " (Mod Organizer 2 open)" if mo2 else ""))
            return None
        ch = self.spawn({"reaper": pid, "appid": appid, "mo2": mo2, "limit_gib": st["limit_gib"]})
        if self.adopt and ch is not None:
            self.adopt(ch.proc.pid)
        return ch

    def stop_all(self):
        for s in self.seen.values():
            ch = s["child"]
            if ch is not None:
                ch.send("stop")
                self.retire(ch)
        self.seen = {}

    def shutdown(self):
        self.stop_all()
        self.reap(2)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("session", help="run one game session (started by the watcher)")
    s.add_argument("--spec", required=True)
    sub.add_parser("probe", help="say whether cachestat() works here")
    a = ap.parse_args(argv)
    if a.cmd == "probe":
        r = cachestat_probe()
        print(r or "cachestat works")
        return 1 if r else 0
    try:
        spec = json.loads(a.spec)
    except ValueError:
        return 2
    return child_main(spec) if isinstance(spec, dict) else 2


if __name__ == "__main__":
    sys.exit(main())
