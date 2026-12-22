"""Shared bits for norn-watch and norn-gui: config, /proc scan, match rules, Steam library
names, gamemode D-Bus and the status collector (no Qt here, so it can be tested without a display)."""
# norn-managed-file
import fnmatch
import glob
import json
import os
import re
import stat
import struct
import subprocess
import tempfile
import time

APP_NAME = "Norn"          # display name; the one place it is set in Python code
APP_ID = "norn"            # config directory and unit-name stem

GAMEMODE = "com.feralinteractive.GameMode"
GAMEMODE_PATH = "/com/feralinteractive/GameMode"
UID = os.getuid()
ROOT_UNIT = "%s@%d.service" % (APP_ID, UID)      # system service (root helper)
WATCH_UNIT = "%s-watch.service" % APP_ID         # user service (watcher)
CG = "/sys/fs/cgroup"
USERCG = "%s/user.slice/user-%d.slice/user@%d.service" % (CG, UID, UID)
GAMING = USERCG + "/gaming.slice"

# never moved or registered, by comm
PROTECTED_COMM = {"systemd", "dbus-daemon", "dbus-broker", "dbus-broker-lau", "dbus-broker-launch",
                  "plasmashell", "kwin_wayland"}
OWN_NAMES = {APP_ID + "-watch.py", APP_ID + "-watch", APP_ID + "-gui.py", APP_ID + "-gui"}


# ---- config ---------------------------------------------------------------------------------

def config_path():
    return os.environ.get("NORN_CONFIG") or os.path.expanduser("~/.config/%s/companions.json" % APP_ID)


def load(path=None):
    """Return (companions, status); status is 'ok', 'missing' or 'corrupt'. Never raises."""
    path = path or config_path()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return [], "missing"
    except (OSError, ValueError):
        return [], "corrupt"
    try:
        out = []
        for c in data["companions"]:
            m = str(c["match"]).strip()
            if m:
                out.append({"name": str(c.get("name") or m), "match": m, "enabled": bool(c.get("enabled", True))})
        return out, "ok"
    except (KeyError, TypeError, AttributeError):
        return [], "corrupt"


def temp_writer(path, mode="w", encoding="utf-8"):
    """(file object, name) for a temporary file next to path with a name no other thread or process uses (mkstemp); the caller
    writes, then os.replace()s it, or calls drop() on failure."""
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".tmp", dir=os.path.dirname(path) or ".")
    return os.fdopen(fd, mode, encoding=None if "b" in mode else encoding), tmp


def drop(tmp):
    try:
        os.unlink(tmp)
    except OSError:
        pass


def save(companions, path=None):
    """Atomic save. A file that cannot be parsed is first renamed to <path>.bad, never overwritten."""
    path = path or config_path()
    if load(path)[1] == "corrupt":
        os.replace(path, path + ".bad")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    f, tmp = temp_writer(path)
    try:
        with f:
            json.dump({"companions": companions}, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        drop(tmp)
        raise


# ---- /proc ----------------------------------------------------------------------------------

class Proc:
    __slots__ = ("pid", "ppid", "start", "comm", "argv", "exe", "nice", "rss")


def scan(uid=UID, proc="/proc"):
    """Cheap scan of this user's processes: {pid: Proc}. Processes that vanish mid-read are skipped."""
    out = {}
    page = os.sysconf("SC_PAGE_SIZE")
    try:
        entries = list(os.scandir(proc))
    except OSError:
        return out
    for e in entries:
        if not e.name.isdigit():
            continue
        try:
            if e.stat().st_uid != uid:
                continue
            with open("%s/%s/stat" % (proc, e.name), "rb") as f:
                raw = f.read().decode("utf-8", "replace")
            lp, rp = raw.find("("), raw.rfind(")")
            rest = raw[rp + 2:].split()
            p = Proc()
            p.pid = int(e.name)
            p.comm = raw[lp + 1:rp]
            p.ppid = int(rest[1])
            p.nice = int(rest[16])
            p.start = int(rest[19])
            p.rss = int(rest[21]) * page
            with open("%s/%s/cmdline" % (proc, e.name), "rb") as f:
                p.argv = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
            try:
                p.exe = os.readlink("%s/%s/exe" % (proc, e.name))
                if p.exe.endswith(" (deleted)"):
                    p.exe = p.exe[:-10]
            except OSError:
                p.exe = ""
        except (OSError, ValueError, IndexError):
            continue
        out[p.pid] = p
    return out


def cgroup_path(pid):
    try:
        with open("/proc/%d/cgroup" % pid) as f:
            for line in f:
                if line.startswith("0::"):
                    return line[3:].strip()
    except OSError:
        pass
    return None


def in_gaming_slice(cg):
    return bool(cg) and "/gaming.slice/" in cg + "/"


# ---- the scopes layout (Steam Deck): no gaming.slice, each game a scope of its own in app.slice ----------------------

NOT_ON_DECK = "not available on the Steam Deck yet"
GAME_SCOPE_RE = re.compile(r"/user@\d+\.service/app\.slice/app-steam-app\d+-\d+\.scope/")
# where the watcher leaves a process in the scopes layout: a game, a companion already moved, Steam itself, the compositor
KEEP_RE = re.compile(r"/app\.slice/(app-steam-app\d+-\d+\.scope|norn-companion-[a-z0-9-]+-\d+\.scope|"
                     r"steam-launcher\.service)/|/session\.slice/")


def conf_path():
    return os.environ.get("NORN_CONF") or "/etc/%s.conf" % APP_ID


def root_settings(path, owner=None):
    """{KEY: value} of a settings file of the root part, read by its rules (a regular file owned by root that others
    cannot write); {} without such a file."""
    out = {}
    try:
        st = os.lstat(path)
        want = int(os.environ.get("NORN_CONF_OWNER", "0")) if owner is None else owner
        if not stat.S_ISREG(st.st_mode) or st.st_uid != want or st.st_mode & 0o022:
            return out
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except (OSError, ValueError):
        return out
    for line in lines:
        k, sep, v = line.strip().partition("=")
        if sep:
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1].strip()
            out[k.strip()] = v
    return out


def forced_layout():
    """The layout a unit states itself (the Deck's: Environment=NORN_LAYOUT=scopes), or ""."""
    return os.environ.get("NORN_LAYOUT", "")


def conf_layout(path=None, owner=None):
    """The LAYOUT setting the root helper acts on: "scopes", or "slice" (also without a settings file), or None for a
    value it does not know. With a forced layout it is that one, or None (apply nothing) unless the file says the same."""
    v = root_settings(path or conf_path(), owner).get("LAYOUT", "slice")
    if forced_layout():
        return v if v == forced_layout() and v in ("slice", "scopes") else None
    return v if v in ("slice", "scopes") else None


def sd_preload_on():
    """SD_PRELOAD as norn.conf and the stored switches say, and the master switch on. Read from the files themselves
    (both are world readable): the watcher needs it while the root helper is not running."""
    conf = root_settings(conf_path())
    if not conf:
        return False
    sw = root_settings("%s/%d.switches" % (os.environ.get("NORN_SWITCH_DIR") or "/var/lib/norn", UID))
    return sw.get("PROTECT") != "off" and sw.get("SD_PRELOAD", conf.get("SD_PRELOAD")) == "on"


def in_game_scope(cg):
    return bool(cg) and bool(GAME_SCOPE_RE.search(cg + "/"))


def stays_in_place(cg):
    return bool(cg) and bool(KEEP_RE.search(cg + "/"))


def is_reaper(p):
    return ("SteamLaunch" in p.argv and any(a.endswith("/reaper") for a in p.argv[:2])
            and any(a.startswith("AppId=") for a in p.argv))


def appid(p):
    for a in p.argv:
        if a.startswith("AppId="):
            return a[6:]
    return "?"


def base(path):
    return re.split(r"[\\/]", path)[-1]


INTERPRETER_RE = re.compile(
    r"^(python[0-9.]*|bash|sh|dash|zsh|fish|ksh|csh|tcsh|perl[0-9.]*|ruby[0-9.]*|node|nodejs|java|php[0-9.]*|"
    r"lua[0-9.]*|mono|dotnet|env|wine(64)?(-preloader)?|wine64-preloader|proton|flatpak|bwrap)$", re.I)


def is_interpreter(path):
    """True if this name or path is only a language runtime, shell or loader, never an app by itself."""
    return bool(INTERPRETER_RE.match(base(path.strip())))


CODE_FLAG_RE = re.compile(r"^-[A-Za-z]*[cem][A-Za-z]*$")      # -c, -e, -m, also combined as in -lc
NO_CODE_FLAGS = re.compile(r"^(java|mono|dotnet)$", re.I)           # -cp, -Xmx... are not inline code


def proc_cwd(pid):
    try:
        return os.readlink("/proc/%d/cwd" % pid)
    except OSError:
        return None


def script_arg(p):
    """For a process run by an interpreter: the script (first non-option argument), else None.
    None too when the interpreter was given code to run (-c, -e, -m) rather than a script."""
    if not p.argv or not (is_interpreter(p.exe or "") or is_interpreter(p.argv[0])):
        return None
    code_ok = not NO_CODE_FLAGS.match(base(p.exe or p.argv[0])) and not NO_CODE_FLAGS.match(base(p.argv[0]))
    for a in p.argv[1:]:
        if code_ok and CODE_FLAG_RE.match(a):
            return None
        if not a.startswith("-"):
            return a
    return None


def resolved_script(p):
    """script_arg made absolute against the process's working directory when it was given relative."""
    sc = script_arg(p)
    if sc and not os.path.isabs(sc):
        cwd = proc_cwd(p.pid)
        if cwd:
            sc = os.path.join(cwd, sc)
    return os.path.normpath(sc) if sc and os.path.isabs(sc) else sc


def matches(rule, p):
    """Companion match rule. Exact only: path rules vs exe/argv0/script, name rules vs basename of
    exe/argv0/script/comm. A rule naming only an interpreter never matches."""
    if not rule or is_interpreter(rule):
        return False
    argv0 = p.argv[0] if p.argv else ""
    script = resolved_script(p)
    if "/" in rule:
        real = os.path.realpath(rule)
        return (rule == p.exe or rule == argv0 or (p.exe != "" and real == p.exe)
                or (script is not None and (rule == script or real == os.path.realpath(script))))
    r = rule.lower()
    names = [base(p.exe), base(argv0), p.comm]
    if script:
        names.append(base(script))
    return any(n and n.lower() == r and not is_interpreter(n) for n in names)


def is_protected(p):
    if p.pid == 1 or p.comm in PROTECTED_COMM or base(p.exe) in PROTECTED_COMM:
        return True
    return any(base(a) in OWN_NAMES for a in p.argv[:3])


def ancestors(procs, pid):
    out = set()
    while pid in procs and pid not in out:
        out.add(pid)
        pid = procs[pid].ppid
    return out


def descendants(procs, root):
    kids = {}
    for p in procs.values():
        kids.setdefault(p.ppid, []).append(p.pid)
    out, todo = [], [root]
    while todo:
        x = todo.pop()
        out.append(x)
        todo.extend(kids.get(x, []))
    return out


# ---- real game vs launcher ------------------------------------------------------------------

LAUNCHERS = {"modorganizer.exe", "vortex.exe"}      # tool managers: a Steam tree holding one is not a game by itself
IGNORE = {"services.exe", "winedevice.exe", "plugplay.exe", "svchost.exe", "explorer.exe", "rpcss.exe",
          "tabtip.exe", "conhost.exe", "wineboot.exe", "start.exe", "steam.exe", "iexplore.exe", "xalia.exe",
          "usvfs_proxy_*.exe", "nxmhandler.exe", "qtwebengineprocess.exe", "crashhandler*.exe",
          "crashreport*.exe", "crashpad_handler.exe", "bugsplat*.exe", "winedbg.exe", "werfault.exe",
          "rundll32.exe", "cmd.exe", "msiexec.exe", "winemenubuilder.exe", "msedgewebview2.exe", "regedit.exe",
          # modding tools: xEdit variants (with or without a version suffix, as in "SSEEdit 4.exe"), then the rest
          "xedit*.exe", "tes3edit*.exe", "tes4edit*.exe", "tes5edit*.exe", "tes5vredit*.exe", "sseedit*.exe",
          "fo3edit*.exe", "fnvedit*.exe", "fo4edit*.exe", "fo4vredit*.exe", "sf1edit*.exe", "zedit*.exe",
          "dyndolod*.exe", "texgen*.exe", "xlodgen*.exe", "sselodgen*.exe", "loot.exe", "nemesis*.exe",
          "pandora*.exe", "pgpatcher*.exe", "parallaxgen*.exe", "fnis*.exe", "generatefnisforusers.exe",
          "bodyslide*.exe", "outfitstudio*.exe", "wrye bash*.exe", "wryebash*.exe", "synthesis*.exe",
          "cathedral assets optimizer*.exe", "cathedralassetsoptimizer*.exe", "nifskope*.exe",
          "creationkit*.exe"}
TRUNC = 15      # Linux truncates comm to 15 characters


def launchers_path():
    return os.environ.get("NORN_LAUNCHERS") or os.path.expanduser("~/.config/%s/launchers.json" % APP_ID)


def load_launchers(path=None):
    """(launcher names, ignore patterns), lower case: the built-in lists plus {"launchers":[],"ignore":[]} from
    the user's file. A missing or corrupt file just means the built-in lists."""
    lau, ign = set(LAUNCHERS), set(IGNORE)
    try:
        with open(path or launchers_path(), encoding="utf-8") as f:
            data = json.load(f)
        for key, dest in (("launchers", lau), ("ignore", ign)):
            for x in data.get(key, []):
                if isinstance(x, str) and x.strip():
                    dest.add(base(x.strip()).lower())
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return lau, ign


def _name_in(name, patterns):
    """name matches one of the patterns (fnmatch). A name of exactly 15 characters may have been cut by the
    kernel (comm), so it also matches a pattern whose fixed start it begins with, or that begins with it."""
    for pat in patterns:
        if fnmatch.fnmatchcase(name, pat):
            return True
        if len(name) == TRUNC and not name.endswith(".exe"):
            lit = re.split(r"[*?\[]", pat, maxsplit=1)[0]
            if lit and (lit.startswith(name) or (len(lit) >= 6 and name.startswith(lit))):
                return True
    return False


def proc_names(p):
    """Lower-case basenames a process goes by: exe, argv[0] (split on / and \\) and comm."""
    out = set()
    for n in (base(p.exe or ""), base(p.argv[0]) if p.argv else "", p.comm):
        if n:
            out.add(n.lower())
    return out


def is_launcher(p, launchers):
    return any(_name_in(n, launchers) for n in proc_names(p))


def is_game_exe(p, ignore):
    """A Windows program that is neither plumbing nor a tool: some name ends in .exe and none is ignored."""
    names = proc_names(p)
    return any(n.endswith(".exe") for n in names) and not any(_name_in(n, ignore) for n in names)


def game_pids(procs, root, launchers, ignore):
    """The processes of a Steam tree that make it an active game: every process when no launcher is involved,
    otherwise only the real game programs. A launcher named in the reaper's own arguments (a shortcut that starts
    one) counts from the first tick, before any child exists."""
    tree = [procs[x] for x in descendants(procs, root) if x in procs]
    named = any(_name_in(base(a).lower(), launchers) for a in procs[root].argv) if root in procs else False
    if not named and not any(is_launcher(p, launchers) for p in tree):
        return [p.pid for p in tree]
    return [p.pid for p in tree if is_game_exe(p, ignore | launchers)]


def tree_active(procs, root, launchers, ignore):
    """A Steam tree is an active game unless it holds a launcher; then only while a real .exe runs under it."""
    return bool(game_pids(procs, root, launchers, ignore))


def signal_path(run_dir=None):
    d = run_dir or os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid()
    return os.path.join(d, APP_ID, "game-active")


def signal_fresh(path=None, now=None):
    """The root helper's rule for the game-active file, for display: a regular file, not a symlink, modified
    less than 15 s ago and not more than 5 s in the future."""
    path = path or signal_path()
    try:
        st = os.lstat(path)
    except (OSError, TypeError):
        return False
    age = (now if now is not None else time.time()) - st.st_mtime
    return stat.S_ISREG(st.st_mode) and -5 <= age < 15


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30] or "app"


# ---- gamemode D-Bus -------------------------------------------------------------------------

def session_bus():
    import dbus
    return dbus.SessionBus()


def gm_has_owner(bus):
    return bool(bus.call_blocking("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                                  "NameHasOwner", "s", (GAMEMODE,), timeout=2))


def gm_call(bus, method, sig, args, timeout=5):
    return bus.call_blocking(GAMEMODE, GAMEMODE_PATH, GAMEMODE, method, sig, args, timeout=timeout)


# ---- Steam libraries and game names ---------------------------------------------------------

def parse_vdf(text):
    """Parse Valve KeyValues text into nested dicts. Tolerant: bad input gives what was read so far."""
    tokens = re.findall(r'"((?:[^"\\]|\\.)*)"|([{}])', text)
    pos = 0

    def unesc(s):
        return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), s)

    def block():
        nonlocal pos
        out = {}
        while pos < len(tokens):
            s, brace = tokens[pos]
            pos += 1
            if brace == "}":
                return out
            if brace == "{" or pos >= len(tokens):
                continue
            key = unesc(s)
            s2, brace2 = tokens[pos]
            pos += 1
            if brace2 == "{":
                out[key] = block()
            elif not brace2:
                out[key] = unesc(s2)
        return out
    return block()


def steam_roots(home=None):
    """Steam installation folders that exist: native, the ~/.steam link and Flatpak."""
    home = home or os.path.expanduser("~")
    cands = [home + "/.local/share/Steam", home + "/.steam/steam",
             home + "/.var/app/com.valvesoftware.Steam/.local/share/Steam",
             home + "/.var/app/com.valvesoftware.Steam/.steam/steam"]
    seen, out = set(), []
    for c in cands:
        if os.path.isdir(c):
            r = os.path.realpath(c)
            if r not in seen:
                seen.add(r)
                out.append(c)
    return out


def steam_libraries(home=None):
    """Every library folder listed in each Steam root's libraryfolders.vdf, plus the roots themselves."""
    libs, seen = [], set()

    def add(path):
        if path and os.path.isdir(path):
            r = os.path.realpath(path)
            if r not in seen:
                seen.add(r)
                libs.append(path)

    for root in steam_roots(home):
        add(root)
        for rel in ("steamapps/libraryfolders.vdf", "config/libraryfolders.vdf"):
            try:
                with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as f:
                    data = parse_vdf(f.read())
            except OSError:
                continue
            entries = next((v for k, v in data.items() if k.lower() == "libraryfolders"), data)
            for v in entries.values() if isinstance(entries, dict) else []:
                add(v.get("path") if isinstance(v, dict) else v)
    return libs


def is_non_steam(app):
    """Shortcuts added by hand get an AppId with the high bit of the 32-bit id set (sometimes shifted up 32)."""
    try:
        n = int(app)
    except ValueError:
        return False
    if n >= 1 << 32:
        n >>= 32
    return bool(n & 0x80000000)


def fallback_name(app):
    return ("Non-Steam game (AppId %s)" if is_non_steam(app) else "Steam game (AppId %s)") % app


def parse_binary_vdf(data, max_depth=12):
    """Parse Valve binary KeyValues (0x00 map, 0x01 string, 0x02 int32, 0x08 end) into nested dicts with
    lower-case keys. Tolerant: truncation or an unknown type stops the parse and keeps what was read.
    Every step consumes at least one byte and depth is capped, so garbage cannot loop."""
    n = len(data)

    def cstr(pos):
        end = data.find(b"\0", pos)
        if end < 0:
            return None, n
        return data[pos:end].decode("utf-8", "replace"), end + 1

    def block(pos, depth):
        out = {}
        while pos < n:
            t = data[pos]
            pos += 1
            if t == 8:
                return out, pos, True
            if t not in (0, 1, 2):
                return out, n, False
            key, pos = cstr(pos)
            if key is None:
                return out, n, False
            key = key.lower()
            if t == 0:
                if depth >= max_depth:
                    return out, n, False
                out[key], pos, ok = block(pos, depth + 1)
                if not ok:
                    return out, n, False
            elif t == 1:
                val, pos = cstr(pos)
                if val is None:
                    return out, n, False
                out[key] = val
            else:
                if pos + 4 > n:
                    return out, n, False
                out[key] = struct.unpack_from("<i", data, pos)[0]
                pos += 4
        return out, pos, False
    return block(0, 0)[0]


def shortcut_names(data):
    """{unsigned appid: AppName} from the bytes of a shortcuts.vdf."""
    out = {}

    def walk(d):
        if not isinstance(d, dict):
            return
        if isinstance(d.get("appid"), int) and isinstance(d.get("appname"), str) and d["appname"]:
            out[d["appid"] & 0xFFFFFFFF] = d["appname"]
        for v in d.values():
            if isinstance(v, dict):
                walk(v)
    try:
        walk(parse_binary_vdf(data))
    except (struct.error, RecursionError, ValueError):
        pass
    return out


class GameNames:
    """AppId -> display name: appmanifest files in every library, then non-Steam shortcuts. Manifest names are
    cached; shortcuts.vdf files are re-read only when their modification time changes."""

    def __init__(self, home=None):
        self.home = home
        self.names = {}
        self.shortcuts = {}         # path -> (mtime_ns, size, {appid: name})

    def shortcut_map(self):
        out, seen = {}, set()
        for root in steam_roots(self.home):
            for path in sorted(glob.glob(os.path.join(glob.escape(root), "userdata", "*", "config", "shortcuts.vdf"))):
                seen.add(path)
                try:
                    st = os.stat(path)
                    key = (st.st_mtime_ns, st.st_size)
                    if path not in self.shortcuts or self.shortcuts[path][:2] != key:
                        with open(path, "rb") as f:
                            self.shortcuts[path] = key + (shortcut_names(f.read()),)
                except OSError:
                    continue
                for k, v in self.shortcuts[path][2].items():
                    out.setdefault(k, v)
        for gone in [p for p in self.shortcuts if p not in seen]:
            del self.shortcuts[gone]
        return out

    def name(self, app):
        if app in self.names:
            return self.names[app]
        for lib in steam_libraries(self.home):
            try:
                with open("%s/steamapps/appmanifest_%s.acf" % (lib, app), encoding="utf-8", errors="replace") as f:
                    state = parse_vdf(f.read()).get("AppState", {})
            except OSError:
                continue
            n = state.get("name") if isinstance(state, dict) else None
            if n:
                self.names[app] = n
                return n
        try:
            n = int(app)
            if n >= 1 << 32:        # a 64-bit id carries the 32-bit one in its upper half
                n >>= 32
            if n >= 0:
                got = self.shortcut_map().get(n)
                if got:
                    return got
        except ValueError:
            pass
        return fallback_name(app)


# ---- status collector (used by the GUI; no Qt) ---------------------------------------------

NA = "not available"
SERVICE_TTL = 6


def num(path):
    try:
        with open(path) as f:
            v = f.read().split()[0]
        return 1 << 62 if v == "max" else int(v)
    except (OSError, ValueError, IndexError):
        return None


def text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def fmt(n):
    if n is None:
        return NA
    return "%.1f GiB" % (n / 2**30) if n >= 2**30 else "%d MiB" % (n // 2**20)


def is_wine_or_flatpak(p):
    a0 = p.argv[0] if p.argv else ""
    return "\\" in a0 or a0.lower().endswith(".exe") or base(p.exe).startswith("wine") or p.exe.startswith("/app/")


def suggest(p):
    """(name, match) for a process, or ("", "") if nothing safe can be offered: basename for Wine/Flatpak,
    the script path for script apps, the executable path otherwise. Bare interpreters are never offered."""
    if is_wine_or_flatpak(p):
        n = base(p.argv[0]) if p.argv else p.comm
        out = (n, n)
    elif script_arg(p):
        sc = resolved_script(p)
        out = (base(sc), sc)
    else:
        out = (base(p.exe), p.exe)
    return ("", "") if is_interpreter(out[1]) else out


def similar(text, procs):
    """Running processes whose exe, argv[0], script or comm basename merely contains text (case-insensitive):
    deduplicated suggest() results (name, match), exact name matches first, then alphabetical. Only a hint
    for the user; matching itself stays exact. Interpreters and protected processes are skipped."""
    t = (text or "").strip().lower()
    if not t or "/" in t or is_interpreter(t):
        return []
    out = {}
    for p in procs.values():
        if is_protected(p):
            continue
        sc = resolved_script(p)
        names = [base(p.exe), base(p.argv[0]) if p.argv else "", p.comm] + ([base(sc)] if sc else [])
        if not any(n and t in n.lower() and not is_interpreter(n) for n in names):
            continue
        name, match = suggest(p)
        if match:
            out.setdefault((name, match), matches(text.strip(), p) or out.get((name, match), False))
    return sorted(out, key=lambda k: (not out[k], k[0].lower(), k[1]))


def systemctl_active(user, unit):
    cmd = ["systemctl"] + (["--user"] if user else []) + ["is-active", unit]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
        return r.stdout.strip() == "active"
    except (OSError, subprocess.SubprocessError):
        return None


class Collector:
    """Gathers everything the window shows. Safe to call from a worker thread; keep one per thread.
    The scan/cgroup/service/gamemode hooks are plain attributes so tests can replace them."""

    def __init__(self, names=None, bus_factory=None):
        self.bus = None
        self.bus_factory = bus_factory
        self.svc = (0, None, None)
        self.names = names or GameNames()
        self.scan = scan
        self.cgroup_of = cgroup_path
        self.service_active = systemctl_active
        self.gamemode = self._gamemode

    def _gamemode(self):
        """(active, registered pids, client count) or (None, ...) when D-Bus is unavailable."""
        try:
            if self.bus is None:
                self.bus = (self.bus_factory or session_bus)()
            if not gm_has_owner(self.bus):
                return False, set(), 0
            pids = {int(g[0]) for g in gm_call(self.bus, "ListGames", "", ())}
            return True, pids, len(pids)
        except Exception:
            self.bus = None
            return None, set(), 0

    def active_games(self):
        """Names of the games that are really running now (the window's tooltip); much cheaper than collect()."""
        procs = self.scan()
        launchers = load_launchers()
        return sorted({self.names.name(appid(p)) for pid, p in procs.items()
                       if is_reaper(p) and tree_active(procs, pid, *launchers)})

    def collect(self):
        d = {}
        comps, cstat = load()
        d["comps"], d["cstat"] = comps, cstat
        d["gm"], reg, d["gm_clients"] = self.gamemode()
        d["governor"] = text("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")
        now = time.monotonic()
        if now - self.svc[0] > SERVICE_TTL:
            self.svc = (now, self.service_active(False, ROOT_UNIT), self.service_active(True, WATCH_UNIT))
        d["svc_root"], d["svc_user"] = self.svc[1], self.svc[2]
        d["slice_ram"] = num(GAMING + "/memory.current")
        vram = text(GAMING + "/dmem.current")
        d["slice_vram"] = None
        if vram:
            try:
                d["slice_vram"] = sum(int(l.split()[1]) for l in vram.splitlines() if len(l.split()) > 1)
            except ValueError:
                pass
        low = num(USERCG + "/memory.low")
        d["protect"] = None if low is None else low > 0
        weight = num(GAMING + "/cpu.weight")

        procs = self.scan()
        cg = {pid: self.cgroup_of(pid) for pid in procs}
        enabled = [c for c in comps if c["enabled"]]
        roots = {}          # stage 1: games and companions
        launchers = load_launchers()
        for pid, p in procs.items():
            if is_reaper(p):
                roots[pid] = ("Game" if tree_active(procs, pid, *launchers) else "Launcher", self.names.name(appid(p)))
            elif not is_protected(p):
                for c in enabled:
                    if matches(c["match"], p):
                        roots[pid] = ("Companion", c["name"])
                        break
        d["running"] = {c["match"] for c in comps if any(matches(c["match"], p) for p in procs.values())}
        d["similar"] = {c["match"]: [n for n, _m in similar(c["match"], procs)][:2]
                        for c in comps if c["match"] not in d["running"]}
        d["similar"] = {k: v for k, v in d["similar"].items() if v}

        memo1, memo2 = {}, {}

        def own1(pid):
            if pid not in memo1:
                par = procs[pid].ppid
                up = own1(par) if par in procs and par != pid else None
                memo1[pid] = up or (pid if pid in roots else None)
            return memo1[pid]

        def own2(pid):
            if pid not in memo2:
                par = procs[pid].ppid
                if par in procs and par != pid and own1(par) is None and in_gaming_slice(cg[par]):
                    memo2[pid] = own2(par)
                else:
                    memo2[pid] = pid
            return memo2[pid]

        groups = {}
        members = {}
        for pid in procs:
            o = own1(pid)
            if o is None and in_gaming_slice(cg[pid]):
                o = own2(pid)
                if o not in groups:
                    groups[o] = ("Steam", procs[o].comm)
            elif o is not None:
                groups.setdefault(o, roots[o])
            if o is not None:
                members.setdefault(o, []).append(pid)
        for pid in reg:
            if pid in procs and not any(pid in m for m in members.values()):
                members[pid] = [pid]
                groups[pid] = ("GameMode", procs[pid].comm)

        rows = []
        for root, pids in members.items():
            src, name = groups[root]
            p = procs[root]
            slice_row = in_gaming_slice(cg[root])
            rows.append((name, root, src, "yes" if any(x in reg for x in pids) else "no", p.nice,
                         str(weight) if slice_row and weight is not None else "-",
                         text("/proc/%d/oom_score_adj" % root) or "-", sum(procs[x].rss for x in pids)))
        order = {"Game": 0, "Launcher": 1, "Companion": 2, "Steam": 3}
        rows.sort(key=lambda r: (order.get(r[2], 3), r[0].lower()))
        d["rows"] = rows
        return d
