"""Health check: read-only look at the settings that matter for games. No Qt; returns plain JSON-serialisable
rows so a window that cannot see the host can show what a user service collected. Never changes anything."""
# norn-managed-file
import glob
import grp
import json
import os
import re
import shutil
import stat
import subprocess
import time

import norn_common as gp
import norn_verify


def packaged():
    """True when running from the .deb (programs in /usr/libexec/norn): the fixes are named with norn-setup, not install.sh."""
    return os.path.abspath(__file__).startswith("/usr/libexec/norn/")


def user_name():
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError):
        return "YOUR-USER"

OK, ATTENTION, INFO, NA = "OK", "Attention", "Info", "Not available"
INTENTIONAL = "OK (intentional)"
GIB4 = 4 << 30
MAP_COUNT_MIN = 1048576
PROTECT_AFTER = 10              # seconds a game runs before missing protection is called that
CONF_PATH = "/etc/norn.conf"


def health_path():
    return os.environ.get("NORN_HEALTH") or os.path.expanduser("~/.config/%s/health.json" % gp.APP_ID)


def load_intentional(path=None):
    """Set of row ids marked intentional. Missing or corrupt file: none."""
    try:
        with open(path or health_path(), encoding="utf-8") as f:
            return {str(x) for x in json.load(f)["intentional"]}
    except (OSError, ValueError, KeyError, TypeError):
        return set()


def save_intentional(ids, path=None):
    path = path or health_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"intentional": sorted(ids)}, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def apply_intentional(rows, ids):
    """Rows with Attention turned into 'OK (intentional)' when marked; every row also gets "marked"."""
    out = []
    for r in rows:
        r = dict(r)
        r["marked"] = r["id"] in ids and r["status"] in (ATTENTION, INTENTIONAL)
        if r["marked"] and r["status"] == ATTENTION:
            r["status"] = INTENTIONAL
        out.append(r)
    return out


def row(rid, item, status, found, todo=""):
    return {"id": rid, "item": item, "status": status, "found": found, "todo": todo}


def run_cmd(cmd):
    """stdout of a command, or None if it is missing or fails."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def usable_display(env=os.environ):
    """Whether a Qt program started here would find a local Wayland or X server."""
    wayland = env.get("WAYLAND_DISPLAY")
    if wayland:
        path = os.path.join(env.get("XDG_RUNTIME_DIR") or "/nonexistent", wayland)
        try:
            if stat.S_ISSOCK(os.stat(path).st_mode):
                return True
        except OSError:
            pass
    m = re.fullmatch(r"(?:unix)?:([0-9]+)(?:\.[0-9]+)?", env.get("DISPLAY") or "")
    return bool(m) and os.path.exists("/tmp/.X11-unix/X" + m.group(1))


def game_scope(pid):
    import norn_sdcache         # the scopes layout only; not part of the Flatpak's window
    return norn_sdcache.scope_of(pid)


def helper_status():
    """The root helper's status, or None when it cannot be asked or is not current."""
    try:
        import norn_switches
        st = norn_switches.Client().status()
        return st if st.get("helper") == "ok" else None
    except Exception:
        return None


def user_groups():
    try:
        return {grp.getgrgid(g).gr_name for g in os.getgroups()}
    except KeyError:
        return set()


class Health:
    """Collects the rows. root is a prefix for /sys, /proc, /dev and /etc (tests point it at a fake tree); the
    command hooks are plain attributes so tests can replace them."""

    def __init__(self, root="", usercg=None):
        self.root = root
        self.run = run_cmd
        self.which = shutil.which
        self.groups = user_groups
        self.service_active = gp.systemctl_active
        self.display = usable_display
        self.scope_of = game_scope
        self.helper = helper_status
        self.gaming_mode = lambda: (os.environ.get("XDG_CURRENT_DESKTOP") == "gamescope"
                                    or self.service_active(True, "gamescope-session.target") is True)
        self.group_exists = lambda n: bool(self._grp(n))
        self.usercg = usercg if usercg is not None else gp.USERCG
        self.signal = gp.signal_path()
        self.conf_owner = 0     # the helper refuses a file not owned by this uid
        self.conf_file = root + CONF_PATH if root else gp.conf_path()
        if not root:
            self.conf_owner = int(os.environ.get("NORN_CONF_OWNER", "0"))
        self.gm_query = norn_verify.gamemode_query
        self.names = gp.GameNames()

    @staticmethod
    def _grp(name):
        try:
            return grp.getgrnam(name)
        except KeyError:
            return None

    def p(self, path):
        return self.root + path

    def rd(self, path):
        return gp.text(self.p(path))

    # ---- items -------------------------------------------------------------------------------
    def gpu(self):
        """(device dir, vram total, visible vram) of the amdgpu card with the most video memory, or None."""
        best = None
        for c in glob.glob(self.p("/sys/class/drm/card[0-9]*")):
            if not re.search(r"card[0-9]+$", c):
                continue
            tot = gp.num(c + "/device/mem_info_vram_total")
            vis = gp.num(c + "/device/mem_info_vis_vram_total")
            if tot and vis is not None and (best is None or tot > best[1]):
                best = (c + "/device", tot, vis)
        return best

    def rebar(self):
        g = self.gpu()
        item = "Resizable BAR"
        if not g:
            return row("rebar", item, NA, "No AMD GPU with video memory information was found.",
                       "Other GPUs are not checked.")
        dev, tot, vis = g
        if vis >= tot:
            return row("rebar", item, OK, "The CPU can address all %s of video memory." % gp.fmt(tot))
        found = "The CPU can address only %s of %s video memory." % (gp.fmt(vis), gp.fmt(tot))
        resizable = os.path.exists(dev + "/resource0_resize")
        start = None
        try:
            with open(dev + "/resource") as f:
                start = int(f.readline().split()[0], 16)
        except (OSError, ValueError, IndexError):
            pass
        if start is not None and start < GIB4:
            return row("rebar", item, ATTENTION, found + " The GPU's BAR 0 sits below 4 GiB.",
                       "Firmware is the likely blocker: turn on Above 4G Decoding and Resizable BAR in the "
                       "firmware setup.")
        if resizable:
            return row("rebar", item, ATTENTION, found + " The kernel can resize BAR 0 on this card.",
                       "Turn on Resizable BAR in the firmware setup (or boot with pci=realloc).")
        return row("rebar", item, ATTENTION, found + " The card does not offer BAR resizing to the kernel.",
                   "Firmware is the likely blocker: check the firmware setup for Resizable BAR / Above 4G Decoding.")

    def vrr(self):
        item = "Variable refresh rate"
        if not self.which("kscreen-doctor"):
            return row("vrr", item, NA, "kscreen-doctor (KDE) was not found.", "Check your display settings by hand.")
        # without a desktop session kscreen-doctor aborts and dumps core: it is not started
        if self.gaming_mode():
            return row("vrr", item, NA, "Not checked in Gaming Mode.", "Check your display settings by hand.")
        if not self.display():
            return row("vrr", item, NA, "Not checked: no Wayland or X display from here.",
                       "Run this in the desktop session, or check your display settings by hand.")
        out = self.run(["kscreen-doctor", "-o"])
        if out is None:
            return row("vrr", item, NA, "kscreen-doctor did not answer.", "Check your display settings by hand.")
        vals = [v.lower() for v in re.findall(r"vrr:\s*(\w+)", re.sub(r"\x1b\[[0-9;]*m", "", out), re.I)]
        if not vals:
            return row("vrr", item, NA, "kscreen-doctor shows no VRR line.", "Check your display settings by hand.")
        if any(v in ("automatic", "always") for v in vals):
            return row("vrr", item, OK, "VRR is on (%s)." % ", ".join(sorted(set(vals))))
        if all(v == "incapable" for v in vals):
            return row("vrr", item, INFO, "The connected displays report no VRR support.")
        return row("vrr", item, ATTENTION, "VRR is off (%s)." % ", ".join(sorted(set(vals))),
                   "Set Adaptive Sync to Automatic in the display settings.")

    def services(self):
        item = "Norn services and memory protection"
        root, usr = self.service_active(False, gp.ROOT_UNIT), self.service_active(True, gp.WATCH_UNIT)
        if gp.conf_layout(self.conf_file, self.conf_owner) == "scopes":      # nothing is protected between games
            words = {True: "running", False: "not running", None: "unknown"}
            found = "%s: %s; %s: %s; memory protection applies while a game runs." % (
                gp.ROOT_UNIT, words[root], gp.WATCH_UNIT, words[usr])
            if root and usr:
                return row("services", item, OK, found)
            return row("services", item, ATTENTION if (root is False or usr is False) else NA, found,
                       "Run: norn update")
        low = gp.num(self.usercg + "/memory.low")
        prot = "unknown" if low is None else ("in force" if low > 0 else "not in force")
        found = "%s: %s; %s: %s; memory protection %s." % (
            gp.ROOT_UNIT, {True: "running", False: "not running", None: "unknown"}[root],
            gp.WATCH_UNIT, {True: "running", False: "not running", None: "unknown"}[usr], prot)
        if root and usr:
            if not os.path.isdir(self.usercg + "/gaming.slice"):
                return row("services", item, INFO, found + " Steam is not running.",
                           "Memory protection is applied while Steam runs.")
            if low is not None and low > 0:
                return row("services", item, OK, found)
            return row("services", item, ATTENTION, found, "Memory protection is not in force although Steam is "
                       "running: check the log of %s." % gp.ROOT_UNIT)
        todo = []
        if root is not True:
            todo.append("Run sudo norn-setup %s." % user_name() if packaged() else "Run sudo ./install.sh.")
        if usr is not True:
            todo.append("Run norn-setup --user." if packaged() else "Run ./install.sh --user.")
        return row("services", item, ATTENTION if (root is False or usr is False) else NA, found, " ".join(todo))

    def gamemode(self):
        item = "GameMode"
        if not self.which("gamemoded"):
            return row("gamemode", item, ATTENTION, "gamemoded is not installed.", "Install the gamemode package.")
        if not self.group_exists("gamemode"):
            return row("gamemode", item, OK, "gamemoded is installed; this system has no gamemode group.")
        if "gamemode" in self.groups():
            return row("gamemode", item, OK, "gamemoded is installed and you are in the gamemode group.")
        return row("gamemode", item, ATTENTION, "gamemoded is installed but you are not in the gamemode group.",
                   "Add yourself to the gamemode group and log in again (some games then get no CPU boost).")

    def ntsync_module(self):
        """"builtin", "module" (the running kernel ships it) or None."""
        release = self.rd("/proc/sys/kernel/osrelease")
        if not release:
            return None
        for name, kind in (("modules.builtin", "builtin"), ("modules.dep", "module")):
            if re.search(r"(^|/)ntsync\.ko", self.rd("/lib/modules/%s/%s" % (release, name)) or "", re.M):
                return kind
        return None

    def ntsync(self):
        item = "NT synchronisation (/dev/ntsync)"
        dev = self.p("/dev/ntsync")
        if not os.path.exists(dev):
            if self.ntsync_module() == "module":
                return row("ntsync", item, ATTENTION, "/dev/ntsync does not exist. Your kernel has the ntsync module, "
                           "but it is not loaded.", "Run: sudo modprobe ntsync   and to load it at every boot: "
                           "echo ntsync | sudo tee /etc/modules-load.d/ntsync.conf")
            return row("ntsync", item, ATTENTION, "/dev/ntsync does not exist.",
                       "Needs kernel 6.14 or newer with the ntsync module loaded; recent Proton uses it.")
        if not os.access(dev, os.R_OK | os.W_OK):
            return row("ntsync", item, ATTENTION, "/dev/ntsync exists but your user cannot open it.",
                       "Check the device permissions (udev rule).")
        return row("ntsync", item, OK, "/dev/ntsync is present.")

    def ntsync_boot(self):
        item = "NTsync loaded at boot"
        kind = self.ntsync_module()
        if kind == "builtin":
            return row("ntsync_boot", item, OK, "NTsync is built into the kernel.")
        for d in ("/etc/modules-load.d", "/run/modules-load.d", "/usr/local/lib/modules-load.d",
                  "/usr/lib/modules-load.d"):
            for f in sorted(glob.glob(self.p(d) + "/*.conf")):
                if "ntsync" in [l.strip() for l in (gp.text(f) or "").splitlines()]:
                    return row("ntsync_boot", item, OK, "Listed in %s/%s." % (d, os.path.basename(f)))
        if kind is None:
            return row("ntsync_boot", item, NA, "This kernel ships no ntsync module that could be found.")
        return row("ntsync_boot", item, ATTENTION, "No modules-load.d file names ntsync; something else may load it, "
                   "or it may be missing after a restart.",
                   "Run: echo ntsync | sudo tee /etc/modules-load.d/ntsync.conf")

    def bore(self):
        item = "BORE scheduler"
        v = self.rd("/proc/sys/kernel/sched_bore")
        if v is None:
            return row("bore", item, INFO, "This kernel has no kernel.sched_bore setting (BORE is not built in).")
        if v == "0":
            return row("bore", item, ATTENTION, "BORE is built into the kernel but turned off (kernel.sched_bore=0).",
                       "Run: sudo sysctl kernel.sched_bore=1   and to keep it, put kernel.sched_bore=1 in a file under "
                       "/etc/sysctl.d.")
        return row("bore", item, OK, "BORE is on (kernel.sched_bore=%s)." % v)

    def running_games(self):
        """One row per running game: what is actually in effect for it."""
        proc = self.p("/proc")
        procs = gp.scan(proc=proc)
        reapers = [pid for pid, p in procs.items() if gp.is_reaper(p)]
        query = self.gm_query() if reapers else None
        out = []
        for pid in sorted(reapers):
            r = norn_verify.game_report(procs, pid, query, proc, self.root)
            sync, gm = r["sync"], r["gamemode"]
            found = "GameMode: %s (%s). Proton: %s. CPUs: %s." % (gm + (r["proton"], r["cpus"]))
            states, unsupported = [gm[0]], False
            if sync:
                found = "NTsync: %s (%s). " % sync + found
                unsupported = sync[0] == norn_verify.OFF and sync[1].startswith(norn_verify.NO_SUPPORT)
                if not unsupported:
                    states.append(sync[0])
            status = (ATTENTION if norn_verify.OFF in states else NA if norn_verify.UNKNOWN in states
                      else INFO if unsupported else OK)
            out.append(row("game-%s" % r["appid"], "Running: %s" % self.names.name(r["appid"]), status, found))
        getattr(query, "close", lambda: None)()
        return out

    def map_count(self):
        item = "vm.max_map_count"
        v = gp.num(self.p("/proc/sys/vm/max_map_count"))
        if v is None:
            return row("map_count", item, NA, "Could not read it.")
        if v < MAP_COUNT_MIN:
            return row("map_count", item, ATTENTION, "It is %d; some games and mod lists crash below %d." % (v, MAP_COUNT_MIN),
                       "Set vm.max_map_count=%d in a file under /etc/sysctl.d." % MAP_COUNT_MIN)
        return row("map_count", item, OK, "It is %d." % v)

    def swap(self):
        item = "zram or swap"
        txt = self.rd("/proc/swaps")
        if txt is None:
            return row("swap", item, NA, "Could not read /proc/swaps.")
        devs = [l.split()[0] for l in txt.splitlines()[1:] if l.split()]
        if devs:
            return row("swap", item, OK, "Swap in use: %s." % ", ".join(devs[:3]))
        return row("swap", item, ATTENTION, "No swap or zram is active.",
                   "Enable zram (for example zram-generator) so idle memory can be swapped instead of dropping cache.")

    def l3(self):
        item = "L3 cache allocation support"
        txt = self.rd("/proc/cpuinfo")
        if txt is None:
            return row("l3", item, NA, "Could not read /proc/cpuinfo.")
        if re.search(r"^flags\s*:.*\bcat_l3\b", txt, re.M):
            return row("l3", item, OK, "The CPU supports L3 cache allocation.")
        return row("l3", item, NA, "The CPU does not report cat_l3.", "The cache split of game mode cannot be used.")

    def conf(self):
        item = "Game mode settings (%s)" % CONF_PATH
        path = self.conf_file
        try:
            st = os.lstat(path)
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            return row("conf", item, INFO, "No %s: every game mode feature is off." % CONF_PATH,
                       ("Run sudo norn-setup %s --game-mode to create one." % user_name()) if packaged()
                       else "Run sudo ./install.sh --game-mode to create one.")
        vals = {}
        for l in lines:
            k, sep, v = l.strip().partition("=")
            if sep and not k.startswith("#"):
                vals[k.strip()] = v.strip().strip("\"'")
        unsafe = not stat.S_ISREG(st.st_mode) or st.st_mode & 0o022 or st.st_uid != self.conf_owner
        pause = vals.get("PAUSE", "").split()
        found = "Core split %s, cache split %s, %d paused unit(s)." % (
            vals.get("CORE_SPLIT", "off"), vals.get("CACHE_SPLIT", "off"), len(pause))
        if unsafe:
            return row("conf", item, ATTENTION, found + " The helper would refuse this file (not a regular file owned by root, or writable by others), "
                       "so every game mode feature is off.", "Fix the file's owner and permissions (root, 0644).")
        return row("conf", item, INFO, found)

    def game_now(self):
        """In the scopes layout: whether protection is in force for each running game, not what the watcher signalled."""
        item = "Game mode active now"
        if "scopes" not in (gp.conf_layout(self.conf_file, self.conf_owner), gp.forced_layout()):
            on = gp.signal_fresh(self.signal)
            return row("game", item, INFO, "A game is active." if on else "No game is active.")
        procs, launchers = gp.scan(proc=self.p("/proc")), gp.load_launchers()
        games = {self.names.name(gp.appid(p)): pid for pid, p in procs.items()
                 if gp.is_reaper(p) and gp.tree_active(procs, pid, *launchers)}
        if not games:
            return row("game", item, INFO, "No game is active.")
        st = self.helper()
        if st and (st.get("protect") or {}).get("on") is False:
            return row("game", item, INFO, "Running: %s. Protection is off, so nothing is protected."
                       % ", ".join(sorted(games)), "Run: norn on")
        by_helper = bool(st and st.get("game_active") and (st.get("scopes") or {}).get("games", 0) >= len(games))
        uptime, hz = time.clock_gettime(time.CLOCK_BOOTTIME), os.sysconf("SC_CLK_TCK")
        state = {}
        for name, pid in sorted(games.items()):
            scope = next(filter(None, (self.scope_of(x) for x in gp.descendants(procs, pid))), None)
            low = self.rd(gp.CG + scope + "/memory.low") if scope else None
            if low == "max" or (low or "").isdigit() and int(low) > 0 or low is None and by_helper:
                kind = "on"
            elif uptime - procs[pid].start / hz < PROTECT_AFTER:
                kind = "new"
            elif low is None and scope and st is None:
                kind = "unknown"
            else:
                kind = "off"
            state.setdefault(kind, []).append(name)
        words = (("off", "Not protected: %s."), ("unknown", "Protection could not be read: %s."),
                 ("new", "Just started, not protected yet: %s."), ("on", "Protected: %s."))
        found = " ".join(text % ", ".join(state[k]) for k, text in words if k in state)
        if list(state) == ["on"]:
            found = "A game is active. " + found
        status = ATTENTION if "off" in state else NA if "unknown" in state else INFO
        return row("game", item, status, found, "Run: norn logs" if "off" in state else "")

    def cpu_info(self):
        out = []
        boost = self.rd("/sys/devices/system/cpu/cpufreq/boost")
        nt = self.rd("/sys/devices/system/cpu/intel_pstate/no_turbo")
        b = "on" if boost == "1" else "off" if boost == "0" else "on" if nt == "0" else "off" if nt == "1" else None
        out.append(row("boost", "CPU boost", INFO if b else NA, "Boost is %s." % b if b else "Not reported."))
        states = sorted(glob.glob(self.p("/sys/devices/system/cpu/cpu0/cpuidle/state*")))
        if states:
            off = [gp.text(s + "/name") for s in states if gp.text(s + "/disable") == "1"]
            out.append(row("idle", "CPU idle states", INFO, "%d of %d enabled%s." % (
                len(states) - len(off), len(states), " (off: %s)" % ", ".join(n or "?" for n in off) if off else "")))
        else:
            out.append(row("idle", "CPU idle states", NA, "Not reported."))
        gov = self.rd("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")
        out.append(row("governor", "CPU governor", INFO if gov else NA, gov or "Not reported."))
        scheds = []
        for q in sorted(glob.glob(self.p("/sys/block/*/queue/scheduler"))):
            dev = q.split("/")[-3]
            if re.match(r"(loop|ram|zram|dm-|sr|nbd)", dev):
                continue
            m = re.search(r"\[([^\]]+)\]", gp.text(q) or "")
            scheds.append("%s: %s" % (dev, m.group(1) if m else "?"))
        out.append(row("sched", "Disk schedulers", INFO if scheds else NA, ", ".join(scheds) or "Not reported."))
        return out

    def collect(self):
        rows = []
        for fn in (self.rebar, self.vrr, self.services, self.gamemode, self.ntsync, self.ntsync_boot,
                   self.bore, self.map_count, self.swap, self.l3, self.conf, self.game_now):
            try:
                rows.append(fn())
            except Exception as e:      # one failing check must not hide the others
                rows.append(row(fn.__name__, fn.__name__, NA, "Check failed: %r" % (e,)))
        try:
            rows += self.running_games()
        except Exception as e:
            rows.append(row("running", "Running games", NA, "Check failed: %r" % (e,)))
        try:
            rows += self.cpu_info()
        except Exception as e:
            rows.append(row("cpu", "CPU settings", NA, "Check failed: %r" % (e,)))
        return apply_intentional(rows, load_intentional())
