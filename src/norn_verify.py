"""What is in effect for each running game, seen from outside: NTsync (else fsync or esync), the Proton build,
GameMode and the CPUs it may use. Read only. Anything that cannot be seen is "unknown"."""
# norn-managed-file
import mmap
import os
import re

import norn_common as gp
import norn_launch

ON, OFF, UNKNOWN = "in effect", "not in effect", "unknown"
NO_SUPPORT = "this Proton build has no NTsync support"
NTSYNC_FDS = ("/dev/ntsync", "anon_inode:ntsync")      # the device, and the objects made from it


def sync_seen(pids, proc="/proc"):
    """({"ntsync","fsync","esync"} found among the processes, whether any of them could be looked at)."""
    found, readable = set(), False
    for pid in pids:
        d = "%s/%d" % (proc, pid)
        try:
            for fd in os.listdir(d + "/fd"):
                try:
                    if os.readlink("%s/fd/%s" % (d, fd)) in NTSYNC_FDS:
                        found.add("ntsync")
                        break
                except OSError:
                    continue
            with open(d + "/maps", "rb") as f:
                found.update(k.decode() for k in re.findall(rb"/dev/shm/wine-[0-9a-f]+-(fsync|esync)", f.read()))
            readable = True
        except OSError:
            continue
    return found, readable


def environ_of(pid, proc="/proc"):
    """Only for Proton's start script: /proc/PID/environ is read from the process's memory, and nothing is ever read from a
    game's."""
    try:
        with open("%s/%d/environ" % (proc, pid), "rb") as f:
            return dict(e.split(b"=", 1) for e in f.read().split(b"\0") if b"=" in e)
    except OSError:
        return {}


def has_ntsync_code(proton_dir):
    """Whether the build's wineserver knows /dev/ntsync; None when it cannot be read."""
    for rel in ("files/bin/wineserver", "files/bin/wineserver64"):
        try:
            with open(os.path.join(proton_dir, rel), "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
                return m.find(b"/dev/ntsync") >= 0
        except (OSError, ValueError):
            continue
    return None


def why_no_ntsync(found, env, proton, root=""):
    dev = root + "/dev/ntsync"
    using = " (using %s)" % " and ".join(sorted(found)) if found else ""
    if proton and has_ntsync_code(proton["dir"]) is False:
        return NO_SUPPORT + using
    if not os.path.exists(dev):
        return "there is no /dev/ntsync device" + using
    if not os.access(dev, os.R_OK | os.W_OK):
        return "your user cannot open /dev/ntsync" + using
    if norn_launch.nonzero(env.get(b"PROTON_NO_NTSYNC", b"")):
        return "PROTON_NO_NTSYNC is set for this game" + using
    return "this game is not using it%s; restart the game if the device appeared after it started" % using


def game_report(procs, reaper, query=None, proc="/proc", root=""):
    """{"appid", "sync": (state, detail) or None for a native game, "proton", "gamemode": (state, detail), "cpus"}.
    query(pid) is GameMode's QueryStatusByPID."""
    tree = [p for p in gp.descendants(procs, reaper) if p in procs]
    argvs = [procs[p].argv for p in tree]
    directory = next((d for d in map(norn_launch.find_proton, argvs) if d), None)
    proton = norn_launch.proton_info(directory) if directory else None
    wine = [p for p in tree if procs[p].comm.startswith("wineserver") or
            any(a.lower().endswith(".exe") for a in procs[p].argv[:1])]
    out = {"appid": gp.appid(procs[reaper])}
    if proton:
        out["proton"] = "%s%s" % (proton["version"] or "unknown version",
                                  "" if proton["family"] != "unknown" else " (not a build Norn knows)")
    else:
        out["proton"] = "unknown" if wine else "no Proton (native game)"

    found, readable = sync_seen(tree, proc)
    if not (wine or proton) and readable:
        out["sync"] = None                          # a native game: Windows synchronisation does not apply
    elif "ntsync" in found:
        out["sync"] = (ON, "NTsync")
    elif not readable:
        out["sync"] = (UNKNOWN, "the processes cannot be read")
    elif not any(procs[p].comm.startswith("wineserver") for p in tree):
        out["sync"] = (UNKNOWN, "the game is still starting, or its wineserver is not visible")
    else:
        # the start script has the variables its game got; the Windows processes and wineserver are not looked into
        scripts = [p for p in tree if p not in wine and os.path.basename((procs[p].argv or [""])[0]).startswith("python") and
                   norn_launch.find_proton(procs[p].argv)]
        env = next((e for e in (environ_of(p, proc) for p in scripts)
                    if norn_launch.nonzero(e.get(b"PROTON_NO_NTSYNC", b""))), {})
        out["sync"] = (OFF, why_no_ntsync(found, env, proton, root))

    out["gamemode"] = (UNKNOWN, "GameMode did not answer")
    if query:
        try:
            states = [query(reaper)]
            if states[0] != 2:                          # gamemoderun registers the game's own processes
                states += [query(p) for p in tree if p != reaper][:40]
            if 2 in states:
                out["gamemode"] = (ON, "registered")
            elif states[0] in (0, 1):
                out["gamemode"] = (OFF, "this game is not registered%s" % (
                    "" if states[0] else " and GameMode is idle") + "; is norn-watch running?")
        except Exception:
            pass

    try:
        out["cpus"] = "%d of %d" % (len(os.sched_getaffinity(tree[-1])), os.cpu_count())
    except (OSError, IndexError):
        out["cpus"] = UNKNOWN
    return out


def gamemode_query():
    """A query(pid) over its own D-Bus connection, or None. query.close(), when present, ends the connection."""
    try:
        import dbus
        bus = dbus.SessionBus(private=True)         # called from a worker thread: never the shared connection
        if not gp.gm_has_owner(bus):
            bus.close()
            return lambda pid: 0

        def query(pid):
            return int(gp.gm_call(bus, "QueryStatusByPID", "ii", (pid, pid), timeout=2))
        query.close = bus.close
        return query
    except Exception:
        return None
