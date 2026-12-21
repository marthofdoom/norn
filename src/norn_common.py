"""Shared bits for norn-watch and norn-gui: config, /proc scan, match rules, Steam library
names, gamemode D-Bus and the status collector (no Qt here, so it can be tested without a display)."""
# norn-managed-file
import json
import os
import re
import subprocess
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


def save(companions, path=None):
    """Atomic save. A file that cannot be parsed is first renamed to <path>.bad, never overwritten."""
    path = path or config_path()
    if load(path)[1] == "corrupt":
        os.replace(path, path + ".bad")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"companions": companions}, f, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---- /proc ----------------------------------------------------------------------------------

class Proc:
    __slots__ = ("pid", "ppid", "start", "comm", "argv", "exe", "nice", "rss")


def scan(uid=UID):
    """Cheap scan of this user's processes: {pid: Proc}. Processes that vanish mid-read are skipped."""
    out = {}
    page = os.sysconf("SC_PAGE_SIZE")
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return out
    for e in entries:
        if not e.name.isdigit():
            continue
        try:
            if e.stat().st_uid != uid:
                continue
            with open("/proc/%s/stat" % e.name, "rb") as f:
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
            with open("/proc/%s/cmdline" % e.name, "rb") as f:
                p.argv = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
            try:
                p.exe = os.readlink("/proc/%s/exe" % e.name)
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


class GameNames:
    """AppId -> display name from appmanifest files in every library. Found names are cached."""

    def __init__(self, home=None):
        self.home = home
        self.names = {}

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

    def __init__(self, names=None):
        self.bus = None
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
                self.bus = session_bus()
            if not gm_has_owner(self.bus):
                return False, set(), 0
            pids = {int(g[0]) for g in gm_call(self.bus, "ListGames", "", ())}
            return True, pids, len(pids)
        except Exception:
            self.bus = None
            return None, set(), 0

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
        for pid, p in procs.items():
            if is_reaper(p):
                roots[pid] = ("Game", self.names.name(appid(p)))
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
        order = {"Game": 0, "Companion": 1, "Steam": 2}
        rows.sort(key=lambda r: (order.get(r[2], 3), r[0].lower()))
        d["rows"] = rows
        return d
