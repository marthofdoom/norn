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
FRAMES_MAX = 64 * 1024              # the frame file is cut to its newer half beyond this
FPS_RE = re.compile(rb":trace:fps:.*@ approx ([0-9.]+)fps, total ([0-9.]+)fps")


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
            return v.decode()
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
    """Where the frame rate of a game is written: the interface for readers (docs/LAUNCH-RULES.md)."""
    run = env.get(b"XDG_RUNTIME_DIR")
    if not run or not appid or not appid.isdigit():
        return None
    return os.path.join(os.fsdecode(run), "norn", "frames", appid + ".log")


def winedebug_with_fps(env, proton):
    """The new WINEDEBUG value (bytes) that adds the fps channel without changing what the user sees or logs, or
    None when that cannot be promised."""
    if nonzero(env.get(b"PROTON_LOG", b"")):
        return None                             # Proton sends Wine's output to the user's log file then
    settings = _read(os.path.join(proton["dir"], "user_settings.py"))
    if b"WINEDEBUG" in settings or b"PROTON_LOG" in settings:
        return None
    cur = env.get(b"WINEDEBUG")
    if cur is None:
        return b"-all,+fps"                     # Proton's own default, plus fps
    if not cur or any(t.endswith(b"-fps") for t in cur.split(b",")):
        return None
    return cur if has_fps(cur) else cur + b",+fps"


def has_fps(value):
    return any(t.endswith(b"+fps") for t in (value or b"").split(b","))


def make_plan(argv, env, sys_root="/sys", config=None):
    """What to change: {"env": {bytes: bytes}, "cpus": set or None, "frames": (path, keep) or None, "why": [...]}.
    Reads only; raises on anything broken."""
    import norn_layout as nl
    out = {"env": {}, "cpus": None, "frames": None, "why": []}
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

    if cfg["measure_frames"] and known:
        path = frames_path(env, appid)
        value = winedebug_with_fps(env, proton) if path else None
        if value is not None:
            out["env"][b"WINEDEBUG"] = value
            out["frames"] = (path, has_fps(env.get(b"WINEDEBUG")))
    return out


# ---- the frame filter -----------------------------------------------------------------------

def write_frame(path, line):
    m = FPS_RE.search(line)
    if not m:
        return
    with open(path, "ab") as f:
        f.write(b"%.3f %s %s\n" % (time.time(), m.group(1), m.group(2)))
        size = f.tell()
    if size > FRAMES_MAX:
        with open(path, "rb") as f:
            data = f.read()[-FRAMES_MAX // 2:]
        with open(path + ".tmp", "wb") as f:
            f.write(data[data.find(b"\n") + 1:])
        os.replace(path + ".tmp", path)


def _write_all(fd, data):
    try:
        while data:
            data = data[os.write(fd, data):]
    except OSError:
        pass                                    # keep draining: a full or closed log must not stop the game


def pump(src, dst, path, keep):
    """Copy src to dst until end of file, noting every fps line in path. Those lines are dropped from dst unless
    the user asked for them (keep)."""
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
        if b":trace:fps:" in chunk:
            rest = []
            for line in chunk.splitlines(True):
                if b":trace:fps:" in line:
                    try:
                        write_frame(path, line)
                    except (OSError, ValueError):
                        pass
                    if not keep:
                        continue
                rest.append(line)
            chunk = b"".join(rest)
        _write_all(dst, chunk)
        if not data:
            return


def start_filter(path, keep):
    """Put a filter process behind our stderr (which the game inherits). Raises without having changed anything."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path, "wb"):
        pass                                    # one file per start of the game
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
            if os.fork():                       # twice: the filter is not a child of the game
                os._exit(0)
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
            pump(r, err, path, keep)
        finally:
            os._exit(0)
    os.waitpid(pid, 0)
    os.dup2(w, 2)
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
    raise _Late()


def prepare(argv, env):
    """The environment to exec with. Applies affinity and the frame filter; any failure leaves env as given."""
    new = dict(env)
    try:
        signal.signal(signal.SIGALRM, _late)
        signal.setitimer(signal.ITIMER_REAL, LIMIT_S)
        p = make_plan(argv, env)
        add = dict(p["env"])
        if p["frames"]:
            try:
                start_filter(*p["frames"])
            except OSError:
                add.pop(b"WINEDEBUG", None)
        if p["cpus"]:
            try:
                os.sched_setaffinity(0, p["cpus"])
            except OSError:
                add.pop(b"WINE_CPU_TOPOLOGY", None)
        new.update(add)
        new[MARK_ENV] = b"1"
    except BaseException as e:          # including the time limit: start the game unchanged
        try:
            sys.stderr.write("norn-run: starting the game unchanged (%r)\n" % (e,))
        except Exception:
            pass
        new = dict(env)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    return new


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--check"]:         # the shell stub asks whether this program can run at all
        return 0
    if not argv:
        sys.stderr.write("usage: norn-run COMMAND [ARG...]   (Steam launch options: norn-run %command%)\n")
        return 2
    env = original_env()
    new = prepare(argv, env)
    for s in (signal.SIGPIPE, signal.SIGXFSZ, signal.SIGALRM):     # Python changed these; exec would keep that
        signal.signal(s, signal.SIG_DFL)
    try:
        os.execvpe(argv[0], argv, new)
    except OSError as e:
        sys.stderr.write("norn-run: %s: %s\n" % (argv[0], e.strerror))
        return 127


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    sys.exit(main())
