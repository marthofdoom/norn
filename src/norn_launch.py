"""norn-run: "norn-run COMMAND..." works out a game's environment and core layout, then execs COMMAND. It must
never stop a game from starting: any error, or more than a second of preparation, execs COMMAND unchanged.
Nothing is ever evaluated by a shell. The rules and their sources are in docs/LAUNCH-RULES.md."""
# norn-managed-file
import json
import os
import re
import signal
import sys
import time

LIMIT_S = 1.0
MARK_ENV = b"NORN_RUN_ACTIVE"
VERBS = ("waitforexitandrun", "run", "runinprefix")
KNOWN_MAJORS = (9, 10, 11)          # Proton versions whose scripts were read; anything else counts as unknown
FAMILIES = (("ge", r"GE-Proton(\d+)-\d+"), ("cachyos", r"cachyos-(\d+)\.0-\d+(?:-slr)?"),
            ("umu", r"UMU-Proton-(\d+)\.0-\w+"), ("valve", r"(?:proton|experimental)-(\d+)\.0-[\w-]+"))
FRAMES_MAX = 1 << 20                # the raw frame log is rotated to <name>.1 beyond this
MARKERS = (b":trace:fps:", b":trace:frametime:")    # lines holding one of these belong to the frame log
FRAMETIME_CHANNEL = b"\xffframetime\0"        # how Wine lays out the channel: a flags byte, then the name
# what a win32u.so with the frame-time interface holds (not the file's magic: the compiler splits that in 32-bit code)
INTERFACE_MARK = b"PROTON_FRAMETIME_DIR"
# Python changes these when it starts (or we do), and exec would pass the change on to the game
CHANGED_SIGNALS = (signal.SIGPIPE, signal.SIGXFSZ, signal.SIGALRM)
_armed = False                      # the time limit may raise only while this is set


def config_path():
    return os.environ.get("NORN_LAUNCH_CONFIG") or os.path.expanduser("~/.config/norn/launch.json")


def load_config(path=None):
    """{"measure_frames": bool, "layout": L, "games": {appid: {"layout": L}}}. A missing file gives the defaults;
    a file that cannot be read or holds wrong types raises ValueError/OSError (norn-run then changes nothing)."""
    import norn_layout as nl
    cfg = {"measure_frames": False, "layout": None, "games": {}}
    try:
        with open(path or config_path(), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return cfg
    if not isinstance(data, dict) or not isinstance(data.get("games", {}), dict):
        raise ValueError("bad config")
    cfg.update({k: data[k] for k in cfg if k in data})
    if not isinstance(cfg["measure_frames"], bool):
        raise ValueError("bad measure_frames")
    for v in [cfg["layout"]] + [g.get("layout") for g in cfg["games"].values() if isinstance(g, dict)]:
        if v is not None and not nl.valid(v):
            raise ValueError("bad layout")
    return cfg


def save_config(cfg, path=None):
    path = path or config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def appid_of(argv, env):
    for a in argv:
        if a.startswith("AppId="):
            return a[6:]
    for k in (b"SteamAppId", b"SteamGameId"):
        v = env.get(k, b"")
        if v.isdigit() and v != b"0":
            n = int(v)                          # a non-Steam shortcut's SteamGameId carries the AppId in its upper half
            return str(n >> 32 if n >= 1 << 32 else n)
    return None


def find_proton(argv):
    """The directory of the Proton script this command runs, or None. Only looks; never changes which one runs."""
    for i, a in enumerate(argv[:-1]):
        if os.path.basename(a) == "proton" and argv[i + 1] in VERBS and os.path.isfile(a):
            return os.path.dirname(os.path.abspath(a))
    return None


def proton_info(directory):
    """{"dir", "version", "family", "major"}; family is "unknown" for anything not recognised exactly."""
    info = {"dir": directory, "version": None, "family": "unknown", "major": None}
    try:
        with open(os.path.join(directory, "version"), encoding="utf-8", errors="replace") as f:
            fields = f.read(200).split()
    except OSError:
        return info
    if not fields:
        return info
    info["version"] = fields[-1]
    for family, pat in FAMILIES:
        m = re.fullmatch(pat, fields[-1])
        if m and int(m.group(1)) in KNOWN_MAJORS:
            info["family"], info["major"] = family, int(m.group(1))
            break
    return info


def nonzero(v):
    """Proton's own reading of a switch variable."""
    return len(v) > 0 and v != b"0"


def _read(path, limit=1 << 20):
    try:
        with open(path, "rb") as f:
            return f.read(limit)
    except FileNotFoundError:
        return b""


def proton_limits_cpus(directory, appid):
    """True when this Proton sets its own CPU topology for this game: its script's default_cpu_limit table, or a
    protonfixes game fix (which steps aside when WINE_CPU_TOPOLOGY is already set). Such a compatibility fix is
    left in charge."""
    if not appid or not appid.isdigit():
        return False
    m = re.search(rb"^default_cpu_limit = \{(.*?)^\}", _read(os.path.join(directory, "proton")), re.M | re.S)
    if m and re.search(rb'"%s"\s*:' % appid.encode(), m.group(1)):
        return True
    fixes = os.path.join(directory, "protonfixes")
    try:
        names = [n for n in os.listdir(fixes) if n.startswith("gamefixes")]
    except FileNotFoundError:
        return False
    return any(b"cpu_topology" in _read(os.path.join(fixes, n, appid + ".py")) for n in names)


def frames_path(env, appid):
    """Where a game's raw frame lines go: the interface for readers (docs/LAUNCH-RULES.md)."""
    run = env.get(b"XDG_RUNTIME_DIR")
    if not run or not appid or not appid.isdigit():
        return None
    return os.path.join(os.fsdecode(run), "norn", "wine-fps", appid + ".log")


def cache_path():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "norn", "wine-channels.json")


def has_interface(directory):
    """Whether this Proton's win32u.so publishes frame times by itself (the frame-time interface)."""
    return _marks(directory)[1]


def _marks(directory):
    """(the "frametime" debug channel, the interface) of this Proton's win32u.so files. Searched once per build (path, size and modification time), then remembered. Running into
    the time limit here means "no" for this start only: nothing is remembered, and the rest of the preparation goes on
    under a new limit."""
    try:
        return _search_marks(directory)
    except _Late:
        if signal.getsignal(signal.SIGALRM) is _late:
            _arm(LIMIT_S / 2)
        return False, False


def _search_marks(directory):
    libs = []
    try:
        for lib in os.listdir(os.path.join(directory, "files")):
            wine = os.path.join(directory, "files", lib, "wine")
            if lib.startswith("lib") and os.path.isdir(wine):
                libs += [os.path.join(wine, a, "win32u.so") for a in os.listdir(wine) if a.endswith("-unix")]
    except OSError:
        return False, False
    try:
        with open(cache_path(), encoding="utf-8") as f:
            cache = dict(json.load(f))
    except (OSError, ValueError, TypeError):
        cache = {}
    found, published, changed = False, False, False
    for so in sorted(libs):
        try:
            st = os.stat(so)
            key = [st.st_mtime_ns, st.st_size]
            if not isinstance(cache.get(so), list) or cache[so][:2] != key or len(cache[so]) < 4:
                with open(so, "rb") as f:
                    data = f.read()
                cache[so] = key + [FRAMETIME_CHANNEL in data, INTERFACE_MARK in data]
                changed = True
            found = found or cache[so][2] is True
            published = published or cache[so][3] is True
        except (OSError, IndexError):
            continue
    if changed:
        try:
            os.makedirs(os.path.dirname(cache_path()), exist_ok=True)
            tmp = "%s.tmp%d" % (cache_path(), os.getpid())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cache, f)
            os.replace(tmp, cache_path())
        except OSError:
            pass
    return found, published


def own_winedebug(value):
    """True when a WINEDEBUG value (bytes) turns anything on: any entry that is not a plain "-channel" or
    "class-channel" switch-off."""
    return any(not re.fullmatch(rb"(?:[^:,]*:)?(?:fixme|err|warn|trace)?-[^+-]+", t)
               for t in value.split(b",") if t)


def winedebug_with_fps(env, proton):
    """The new WINEDEBUG value (bytes) that adds the frame channels, or None when the user's own choice or log
    would be touched: a WINEDEBUG of theirs that turns anything on is never added to. None also for a Proton with the
    frame-time interface, which needs nothing added."""
    channel, interface = _marks(proton["dir"])       # one search: each has its own share of the time limit
    if interface:
        return None
    if nonzero(env.get(b"PROTON_LOG", b"")):
        return None                             # Proton sends Wine's output to the user's log file then
    settings = _read(os.path.join(proton["dir"], "user_settings.py"))
    if b"WINEDEBUG" in settings or b"PROTON_LOG" in settings:
        return None
    channels = [b"microsecs", b"pid", b"fps"]
    if channel:
        channels.append(b"frametime")
    cur = env.get(b"WINEDEBUG")
    if cur is None:
        return b",".join([b"-all"] + [b"+" + c for c in channels])      # -all is Proton's own default
    if not cur or own_winedebug(cur) or any(t.endswith(b"-" + c) for t in cur.split(b",") for c in channels):
        return None
    return b",".join([cur] + [b"+" + c for c in channels])


def make_plan(argv, env, sys_root="/sys", config=None):
    """What to change: {"env": {bytes: bytes}, "cpus": set or None, "frames": (path, keep) or None,
    "stale": path or None (the frame log of an earlier start when this one is not measured), "why": [...]}.
    Reads only; raises on anything broken."""
    import norn_layout as nl
    out = {"env": {}, "cpus": None, "frames": None, "stale": None, "why": []}
    if env.get(MARK_ENV) or nonzero(env.get(b"NORN_DISABLE", b"")):
        return out
    cfg = load_config(config)
    appid = appid_of(argv, env)
    directory = find_proton(argv)
    proton = proton_info(directory) if directory else None
    known = proton is not None and proton["family"] != "unknown"

    game = cfg["games"].get(appid) if appid else None
    layout = (game.get("layout") if isinstance(game, dict) else None) or cfg["layout"]
    user_topology = b"WINE_CPU_TOPOLOGY" in env or b"PROTON_CPU_TOPOLOGY" in env
    if proton is not None:
        user_topology = user_topology or b"CPU_TOPOLOGY" in _read(os.path.join(directory, "user_settings.py"))
    if layout != nl.ALL and not user_topology:
        online, cores = nl.topology(sys_root)
        if layout is None:
            layout = nl.choose_layout(appid, online, cores)
        got = nl.plan(layout, online, cores, os.sched_getaffinity(0))
        if got and not (proton is not None and proton_limits_cpus(directory, appid)):
            out["cpus"] = got[0]
            out["why"].append("cores: %s" % got[1])
            if known:                           # unknown builds and native games get the affinity only
                out["env"][b"WINE_CPU_TOPOLOGY"] = got[1].encode()

    path = frames_path(env, appid)
    if path and cfg["measure_frames"] and known:
        value = winedebug_with_fps(env, proton)
        if value is not None:
            out["env"][b"WINEDEBUG"] = value
            out["frames"] = (path, MARKERS)
    if not out["frames"]:
        out["stale"] = path
    return out


# ---- the frame filter -----------------------------------------------------------------------

def write_frames(path, lines):
    """Append the raw lines, keeping the file and one older copy bounded."""
    with open(path, "ab") as f:
        f.write(lines)
        size = f.tell()
    if size > FRAMES_MAX:
        os.replace(path, path + ".1")
        with open(path, "ab"):
            pass                                # readers find the new file at once


def _write_all(fd, data):
    try:
        while data:
            data = data[os.write(fd, data):]
    except OSError:
        pass                                    # keep draining: a full or closed log must not stop the game


def pump(src, dst, path, drop):
    """Copy src to dst until end of file and append every frame line, unchanged, to path. Lines holding a marker
    in drop are left out of dst: the user did not ask for them."""
    buf = b""
    while True:
        try:
            data = os.read(src, 65536)
        except InterruptedError:
            continue
        except OSError:
            data = b""
        buf += data
        cut = len(buf) if not data or len(buf) > 65536 else buf.rfind(b"\n") + 1
        chunk, buf = buf[:cut], buf[cut:]
        if any(m in chunk for m in MARKERS):
            rest, frames = [], []
            for line in chunk.splitlines(True):
                if any(m in line for m in MARKERS):
                    frames.append(line)
                if not any(m in line for m in drop):
                    rest.append(line)
            try:
                write_frames(path, b"".join(frames))
            except OSError:
                pass
            chunk = b"".join(rest)
        _write_all(dst, chunk)
        if not data:
            return


def start_filter(path, drop):
    """Put a filter process behind our stderr (which the game inherits). Raises without having changed anything."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path, "wb"):
        pass                                    # one file per start of the game
    if os.path.lexists(path + ".1"):
        os.unlink(path + ".1")
    err = os.dup(2)
    r, w = os.pipe()
    try:
        pid = os.fork()
    except OSError:
        for fd in (err, r, w):
            os.close(fd)
        raise
    if pid == 0:
        try:
            try:
                if os.fork():                   # twice: the filter is not a child of the game
                    os._exit(0)
            except OSError:
                os._exit(1)
            for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGPIPE):
                signal.signal(s, signal.SIG_IGN)
            null = os.open(os.devnull, os.O_RDWR)
            for fd in (0, 1, 2):
                os.dup2(null, fd)
            for name in os.listdir("/proc/self/fd"):    # hold nothing open that Steam might wait on
                if int(name) > 2 and int(name) not in (r, err):
                    try:
                        os.close(int(name))
                    except OSError:
                        pass
            pump(r, err, path, drop)
        finally:
            os._exit(0)
    try:
        if os.waitpid(pid, 0)[1] != 0:          # no filter: a pipe without a reader must never become stderr
            raise OSError("the frame filter did not start")
        os.dup2(w, 2)
    finally:
        for fd in (err, r, w):
            os.close(fd)


# ---- main -----------------------------------------------------------------------------------

def original_env():
    """The environment exactly as we got it (Python may add to its own copy, for example LC_CTYPE)."""
    try:
        with open("/proc/self/environ", "rb") as f:
            raw = f.read()
        return dict(e.split(b"=", 1) for e in raw.split(b"\0") if b"=" in e)
    except OSError:
        return dict(os.environb)


class _Late(BaseException):
    pass


def _late(*_):
    global _armed
    if _armed:
        _armed = False
        raise _Late()


def _arm(seconds):
    global _armed
    _armed = True
    signal.setitimer(signal.ITIMER_REAL, seconds)


def std_fds_open():
    try:
        for fd in (0, 1, 2):
            os.fstat(fd)
        return True
    except OSError:
        return False


def prepare(argv, env):
    """The environment to exec with. Applies affinity and the frame filter. Raises on any failure, the time limit
    included; the caller then puts things back and starts the command unchanged."""
    global _armed
    signal.signal(signal.SIGALRM, _late)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
    _arm(LIMIT_S)
    p = make_plan(argv, env)
    add = dict(p["env"])
    if p["stale"]:                              # or the watcher would take the old lines for this start's
        for old in (p["stale"], p["stale"] + ".1"):
            try:
                os.unlink(old)
            except OSError:
                pass
    if p["frames"]:
        try:
            if not std_fds_open():              # our pipe would take the place of a closed one
                raise OSError("standard input, output or error is closed")
            start_filter(*p["frames"])
        except OSError:
            add.pop(b"WINEDEBUG", None)
    if p["cpus"]:
        try:
            os.sched_setaffinity(0, p["cpus"])
        except OSError:
            add.pop(b"WINE_CPU_TOPOLOGY", None)
    new = dict(env)
    new.update(add)
    new[MARK_ENV] = b"1"
    _armed = False
    signal.setitimer(signal.ITIMER_REAL, 0)
    return new


def restore_signals(ignored, mask):
    """Dispositions and mask as they were inherited. ignored: the SigIgn bits the shell stub saw before Python
    started (0 when unknown)."""
    for s in CHANGED_SIGNALS:
        signal.signal(s, signal.SIG_IGN if ignored >> (s - 1) & 1 else signal.SIG_DFL)
    if mask is not None:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def main(argv=None):
    global _armed
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--check"]:         # the shell stub asks whether this program can run at all
        return 0
    ignored = 0
    if argv[:1] == ["--sigign"]:        # from the shell stub
        try:
            ignored = int(argv[1], 16)
        except (IndexError, ValueError):
            pass
        argv = argv[2:]
    if not argv:
        sys.stderr.write("usage: norn-run COMMAND [ARG...]   (Steam launch options: norn-run %command%)\n")
        return 2
    env = original_env()
    mask = cpus = None
    try:
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, ())
        cpus = os.sched_getaffinity(0)
        new = prepare(argv, env)
    except BaseException as e:          # including the time limit: start the game unchanged
        _armed = False
        try:
            signal.setitimer(signal.ITIMER_REAL, 0)
            if cpus:
                os.sched_setaffinity(0, cpus)
            sys.stderr.write("norn-run: starting the game unchanged (%r)\n" % (e,))
        except Exception:
            pass
        new = env
    try:
        restore_signals(ignored, mask)
        os.execvpe(argv[0], argv, new)
    except Exception as e:              # let the shell have a go, with everything as it was
        try:
            if cpus:
                os.sched_setaffinity(0, cpus)
            sys.stderr.write("norn-run: %s: %s\n" % (argv[0], e))
        except Exception:
            pass
        os.execve("/bin/sh", ["/bin/sh", "-c", 'exec "$@"', "sh"] + argv, env)


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    sys.exit(main())
