"""The "norn" command: status and settings from a terminal, without a window (the Steam Deck version has none). Standard
library and dbus only; nothing here imports Qt. Exit codes: 0 ok, 1 failed, 2 usage, 3 not set up or service
unavailable. Commands and the JSON keys are documented in docs/CLI.md.

Test hooks: NORN_APP_DIR (where deck-install.sh is, default /var/lib/norn-app), NORN_CONF, NORN_CONF_OWNER and
NORN_PROC (where running Steam is looked for)."""
# norn-managed-file
import argparse
import contextlib
import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import norn_cache  # noqa: E402
import norn_common as gp  # noqa: E402
import norn_data  # noqa: E402
import norn_framelog  # noqa: E402
import norn_health  # noqa: E402
import norn_launch  # noqa: E402
import norn_layout  # noqa: E402
import norn_sd  # noqa: E402
import norn_steamopts  # noqa: E402
import norn_storage  # noqa: E402
import norn_switches  # noqa: E402
import norn_tune  # noqa: E402
from norn_version import VERSION  # noqa: E402

OK, FAILED, USAGE, UNAVAILABLE = 0, 1, 2, 3
APP_DIR = "/var/lib/norn-app"
INSTALLER = "deck-install.sh"
NOT_DECK_YET = ("core_split", "cache_split", "pause")
ROOT_SWITCHES = NOT_DECK_YET + ("sd_readahead", "sd_write_limit", "sd_preload")
USER_SWITCHES = ("ram_cache", "frame_times")
WATCH_SECONDS = 2


class Failure(Exception):
    def __init__(self, text, code=FAILED):
        super().__init__(text)
        self.code = code


def err(text):
    print("norn: %s" % text, file=sys.stderr)


def dump(data):
    print(json.dumps(data, indent=2, sort_keys=True))


def tilde(text):
    home = os.path.expanduser("~")
    return text.replace(home, "~") if len(home) > 1 else text


# ---- status --------------------------------------------------------------------------------------

def launch_config():
    try:
        return norn_launch.load_config()
    except (OSError, ValueError) as e:
        raise Failure("%s is unreadable; fix or remove it (%s)" % (tilde(norn_launch.config_path()), e))


def running_games():
    """{appid: name} of the games that really run now (a launcher alone is not one)."""
    procs, names = gp.scan(), gp.GameNames()
    launchers = gp.load_launchers()
    return {gp.appid(p): names.name(gp.appid(p)) for pid, p in procs.items()
            if gp.is_reaper(p) and gp.tree_active(procs, pid, *launchers)}


def game_frames(appids):
    """{appid: {"state", and when "measured" the numbers}} for running games, from what the watcher last wrote."""
    try:
        on = norn_launch.load_config()["measure_frames"]
    except (OSError, ValueError):
        on = False
    live = norn_framelog.read_live() if on else None
    missing = {"state": "no_data" if on else "off"}
    return {a: (live or {}).get(a, missing) for a in appids}


def frames_text(f):
    if f.get("state") == "measured":
        out = "%.1f fps average" % f["avg_fps"]
        for key, word in (("low1_fps", "1% low"), ("low01_fps", "0.1% low")):
            if f.get(key) is not None:
                out += ", %s %.1f" % (word, f[key])
        if f.get("stutters") is not None:
            out += ", %d stutter(s)" % f["stutters"]
        return out + (", %d record(s) lost" % f["lost"] if f.get("lost") else "")
    return {"off": "frame times: off (norn set frame_times on)",
            "waiting": "frame times: not enough frames yet",
            "unavailable": "no frame times: this Proton does not provide them",
            "not_proton": "no frame times: not a Proton game"}.get(f.get("state"),
                                                                  "no frame times: the watcher has not reported any")


def feature(on, supported, applied, reason):
    return {"on": bool(on), "supported": bool(supported), "applied": bool(applied), "reason": reason}


def collect_status():
    """(data, exit code). Every key is always there."""
    st = error = None
    try:
        st = norn_switches.Client().status()
    except norn_switches.ControlError as e:
        error = e
    helper = st["helper"] if st else {"missing": "not installed", "refused": "not set up"}.get(error.kind, "unavailable")
    watcher = gp.systemctl_active(True, gp.WATCH_UNIT)
    layout = (st.get("layout") if helper == "ok" else "") or gp.conf_layout() or "unknown"
    feats = {}
    for name in ROOT_SWITCHES:
        v = norn_switches.view(name, st, error)
        f = st["features"][name] if st else {}
        stored = f.get("stored")
        on = stored == "on" if stored else f.get("configured", False)
        reason = "" if f.get("applied") else f.get("reason", "") if st else v["text"]
        feats[name] = feature(on, f.get("supported"), f.get("applied"), reason)
    if layout == "scopes":
        feats["ram_cache"] = feature(False, False, False, gp.NOT_ON_DECK)
    else:
        why = norn_cache.cachestat_probe()
        on = norn_cache.load_settings()["enabled"]
        feats["ram_cache"] = feature(on, not why, False, why or "")
    try:
        measure = norn_launch.load_config()["measure_frames"]
        feats["frame_times"] = feature(measure, True, False, "")
    except (OSError, ValueError):
        feats["frame_times"] = feature(False, True, False, "the launch settings file is unreadable")
    scopes = st.get("scopes", {}) if st else {}
    protect = st.get("protect") if st else None
    games = running_games()
    frames = game_frames(games)
    data = {"version": VERSION, "layout": layout, "helper": helper,
            "error": error.text if error else (st["features"]["pause"]["reason"] if helper != "ok" else ""),
            "watcher": {True: "running", False: "not running", None: "unknown"}[watcher],
            "protection": "unknown" if protect is None else "on" if protect["on"] else "off",
            "game_active": bool(st and st["game_active"]),
            "games": [{"appid": a, "name": n, "frames": frames[a]} for a, n in sorted(games.items())],
            "features": feats,
            "protected_mib": scopes.get("protected_mib"),
            "game_scopes": scopes.get("games", 0), "companion_scopes": scopes.get("companions", 0)}
    return data, OK if helper == "ok" else UNAVAILABLE


def status_text(d):
    out = ["Norn %s (%s layout)" % (d["version"], d["layout"]),
           "Protection:    %s" % d["protection"],
           "Root helper:   %s%s" % (d["helper"], " (%s)" % d["error"] if d["error"] else ""),
           "Watcher:       %s" % d["watcher"],
           "Games running: %s" % (", ".join(g["name"] for g in d["games"]) or "none")]
    out += ["  %s: %s" % (g["name"], frames_text(g["frames"])) for g in d["games"]]
    if d["protected_mib"] is not None:
        out.append("Protected now: %d MiB (%d game scope(s), %d companion scope(s))"
                   % (d["protected_mib"], d["game_scopes"], d["companion_scopes"]))
    out.append("Features:")
    for name, f in d["features"].items():
        note = "active now" if f["applied"] else f["reason"]
        out.append("  %-15s %-4s %s" % (name, "on" if f["on"] else "off", note))
    return "\n".join(out)


def cmd_status(a):
    if not a.watch:
        data, code = collect_status()
        dump(data) if a.json else print(status_text(data))
        return code
    try:
        while True:
            data, _code = collect_status()
            if a.json:
                print(json.dumps(data, sort_keys=True), flush=True)
            else:
                if sys.stdout.isatty():
                    sys.stdout.write("\033[H\033[2J")
                print(status_text(data) + "\n", flush=True)
            time.sleep(WATCH_SECONDS)
    except KeyboardInterrupt:
        return OK


# ---- switches ------------------------------------------------------------------------------------

@contextlib.contextmanager
def polkit_agent():
    """Over SSH nothing can ask for a password; with a terminal, pkttyagent does it for this process while the call
    runs. It never replaces an agent the session already has."""
    proc = None
    if os.isatty(0) and shutil.which("pkttyagent"):
        r, w = os.pipe()
        try:
            proc = subprocess.Popen(["pkttyagent", "--process", str(os.getpid()), "--fallback", "--notify-fd", str(w)],
                                    pass_fds=(w,))
            os.close(w)
            w = None
            select.select([r], [], [], 5)          # closed once the agent is registered
        except OSError:
            pass
        finally:
            os.close(r)
            if w is not None:
                os.close(w)
    try:
        yield
    finally:
        if proc is not None:
            proc.terminate()
            proc.wait()


def root_switch(name, on):
    client = norn_switches.Client()
    try:
        with polkit_agent():
            try:
                client.set(name, on)
            except norn_switches.ControlError as e:
                if e.kind != "tryagain":
                    raise
                time.sleep(1.1)
                client.set(name, on)
    except norn_switches.ControlError as e:
        if e.kind == "denied":
            raise Failure("not authorised. This change needs an administrator password: run the command in a terminal "
                          "that can ask for it (ssh -t, with pkttyagent installed) or on the machine itself. An account "
                          "without a password needs one first (passwd).")
        raise Failure(e.text, UNAVAILABLE if e.kind in ("missing", "refused") else FAILED)


def in_force(name, on):
    """One line saying what the root helper really does about a switch that was just stored, or why it does not."""
    client = norn_switches.Client()
    end = time.monotonic() + settle_seconds()
    try:
        while True:
            st = client.status()
            f = st["protect"] if name == "protect" else st["features"][name]
            if st["helper"] != "ok" or not f["pending"] or time.monotonic() >= end:
                break
            time.sleep(0.5)
    except (norn_switches.ControlError, KeyError) as e:
        return "Not confirmed: %s" % (getattr(e, "text", "") or "unreadable status")
    if st["helper"] != "ok":
        return "Not in force: the root helper is %s." % st["helper"]
    if f["pending"]:
        return "The root helper has not picked it up yet; check with: norn status"
    if on and (st["conf"] not in ("", "ok") or not st["layout"]):
        return "Not in force: %s" % (st["conf"] if st["conf"] not in ("", "ok") else st["features"]["pause"]["reason"])
    if name == "protect":
        return "In force: protection is %s." % ("on" if f["on"] else "off")
    if not on:
        return "Not in force yet: still being undone." if f["applied"] else "In force: %s is off." % name
    return "In force: active now." if f["applied"] else "Not in force now: %s." % f["reason"]


def settle_seconds():
    """How long to wait for the root helper to act on a stored switch (it looks every 5 seconds)."""
    try:
        return float(os.environ.get("NORN_SETTLE", "7"))
    except ValueError:
        return 7.0


def cmd_on_off(a):
    on = a.command == "on"
    root_switch("protect", on)
    print("Stored: protection is %s." % a.command)
    print(in_force("protect", on))
    return OK


def cmd_set(a):
    name, on = a.feature.replace("-", "_"), a.value == "on"
    if name not in ROOT_SWITCHES + USER_SWITCHES:
        raise Failure("unknown feature %s (one of: %s)" % (a.feature, ", ".join(ROOT_SWITCHES + USER_SWITCHES)), USAGE)
    if on and name in NOT_DECK_YET + ("ram_cache",) and gp.conf_layout() == "scopes":
        raise Failure("%s is %s" % (name, gp.NOT_ON_DECK))
    if name in ROOT_SWITCHES:
        root_switch(name, on)
        print("Stored: %s is %s." % (name, a.value))
        print(in_force(name, on))
        return OK
    if name == "ram_cache":
        st = norn_cache.load_settings()
        norn_cache.save_settings(dict(st, enabled=on))
    else:
        cfg = launch_config()
        cfg["measure_frames"] = on
        norn_launch.save_config(cfg)
    print("%s is %s." % (name, a.value))
    if name == "frame_times" and on:
        print("Games on a Proton with the frame-time interface are measured as they are. Others need norn-run in their "
              "launch options (norn options <id>).")
    return OK


# ---- live tuning ---------------------------------------------------------------------------------

def cmd_tune(a):
    if (a.appid is None) == (a.action in ("show", "reset")):
        raise Failure("an AppId goes with tune show and tune reset only", USAGE)
    if a.json and a.action not in ("status", "show"):
        raise Failure("--json goes with tune status and tune show only", USAGE)
    if a.action in norn_tune.MODES:
        root_switch("tune_" + a.action, True)
        print("Live tuning is %s." % a.action)
        return OK
    if a.action == "reset":
        if not norn_tune.reset(a.appid):
            raise Failure("nothing has been learned about AppId %s" % a.appid)
        print("Forgotten. The game is watched again from its next run.")
        return OK
    cores = norn_layout.topology()[1]
    if a.action == "show":
        r = norn_tune.load_record(norn_framelog.game_key(int(a.appid)))
        if not r:
            raise Failure("nothing has been learned about AppId %s" % a.appid)
        d = norn_tune.details(r, cores)
        dump(d) if a.json else print(norn_tune.report(d))
        return OK
    games = [{"appid": d["appid"], "name": d["name"], "verdict": d["verdict"], "layout": d["layout"]}
             for d in (norn_tune.details(r) for r in norn_tune.records())]
    try:
        helper = norn_switches.Client().status().get("tune", {}).get("mode") or None
    except norn_switches.ControlError:
        helper = None
    if a.json:
        dump({"mode": norn_tune.mode(), "helper_mode": helper, "games": games})
        return OK
    print("Live tuning: %s (the root helper uses: %s)" % (norn_tune.mode(), helper or "not known"))
    for g in games:
        print("%-12s %s: %s" % (g["appid"], g["name"], g["verdict"]))
    if not games:
        print("No game has been watched yet.")
    return OK


# ---- games ---------------------------------------------------------------------------------------

def cores_of(cfg, appid):
    g = cfg["games"].get(appid)
    return (g.get("layout") if isinstance(g, dict) else None) or "default"


def steam_options():
    return norn_steamopts.Options(proc=os.environ.get("NORN_PROC") or "/proc")


def known_games():
    """{appid: {"name", "shortcut"}}: installed Steam games and non-Steam shortcuts."""
    o = steam_options()
    out = {a: {"name": n, "shortcut": False} for a, n in o.installed().items()
           if not norn_steamopts.TOOL_NAME_RE.match(n)}
    for s in o.shortcuts():
        out.setdefault(s["appid"], {"name": s["name"], "shortcut": True})
    return out


def need_steam():
    if not gp.steam_roots():
        raise Failure("no Steam installation was found", UNAVAILABLE)


def cmd_games(a):
    need_steam()
    cfg, running = launch_config(), running_games()
    games = [{"appid": k, "name": v["name"], "shortcut": v["shortcut"], "cores": cores_of(cfg, k),
              "running": k in running} for k, v in known_games().items()]
    games.sort(key=lambda g: (g["name"].lower(), g["appid"]))
    frames = game_frames([g["appid"] for g in games if g["running"]])
    for g in games:
        if g["running"]:
            g["frames"] = frames[g["appid"]]
    default = cfg["layout"] or norn_layout.ALL
    if a.json:
        dump({"games": games, "default_cores": default})
        return OK
    for g in games:
        print("%-12s %-8s %s%s" % (g["appid"], g["cores"], g["name"], "  (running)" if g["running"] else ""))
        if g["running"]:
            print("%22s%s" % ("", frames_text(g["frames"])))
    print("Cores for games set to \"default\": %s" % default)
    return OK


def cores_value(text):
    if text in (norn_layout.ALL, norn_layout.PHYSICAL):
        return text
    if re.fullmatch(r"[1-9][0-9]{0,3}", text):
        return int(text)
    raise argparse.ArgumentTypeError("all, physical or a number of physical cores")


def appid_value(text):
    if not re.fullmatch(r"[0-9]{1,20}", text):
        raise argparse.ArgumentTypeError("an AppId is a number (see: norn games)")
    return text


def cmd_game(a):
    cfg = launch_config()
    if a.cores is not None:
        game = cfg["games"].get(a.appid)
        game = dict(game) if isinstance(game, dict) else {}
        game["layout"] = a.cores
        cfg["games"][a.appid] = game
        norn_launch.save_config(cfg)
    o = steam_options()
    info = known_games().get(a.appid)
    if info is None and a.cores is None:
        raise Failure("no installed game or shortcut has AppId %s" % a.appid)
    lines = [g["current"] for g in o.listing() if g["appid"] == a.appid]
    lines += [s["current"] for s in o.shortcuts() if s["appid"] == a.appid]
    data = {"appid": a.appid, "name": info["name"] if info else gp.fallback_name(a.appid),
            "cores": cores_of(cfg, a.appid), "default_cores": cfg["layout"] or norn_layout.ALL,
            "norn_run": any(norn_steamopts.uses_norn(x) for x in lines)}
    if a.json:
        dump(data)
    else:
        print("%s (AppId %s)\nCores: %s (default: %s)\nnorn-run in launch options: %s"
              % (data["name"], a.appid, data["cores"], data["default_cores"], "yes" if data["norn_run"] else "no"))
        if a.cores is not None and not data["norn_run"]:
            print("The setting has no effect until norn-run is in the launch options: norn options %s --apply" % a.appid)
    return OK


def cmd_options(a):
    need_steam()
    o = steam_options()
    try:
        if a.undo:
            done, skipped = o.restore(appid=a.appid)
            for _app, why in skipped:
                err("not restored: %s" % tilde(why))
            if done:
                print("The previous launch options are back.")
            elif not skipped:
                err("Norn has not changed the launch options of this game")
            return OK if done and not skipped else FAILED
        entries = [g for g in o.listing() if g["appid"] == a.appid]
        shortcuts = [s for s in o.shortcuts() if s["appid"] == a.appid]
        if not entries and not shortcuts:
            raise Failure("no game with AppId %s has launch options Norn can read (see: norn games)" % a.appid)
        if a.apply:
            if not entries:
                raise Failure("launch options of non-Steam games are only read; paste this line in Steam by hand: %s"
                              % (shortcuts[0]["paste"] or shortcuts[0]["reason"]))
            for g in entries:
                if g["proposed"] is None:
                    raise Failure(tilde(g["reason"]) or "nothing to apply")
                backup = o.apply(g["file"], g["appid"], expect=g["proposed"])
                print("Applied: %s\nBackup: %s" % (g["proposed"], tilde(backup)))
            return OK
    except (norn_steamopts.Refused, OSError) as e:
        raise Failure(tilde(str(e)))
    rows = [{"name": g["name"], "shortcut": False, "current": g["current"], "proposed": g["proposed"],
             "reason": tilde(g["reason"]), "applied": g["saved"]} for g in entries]
    rows += [{"name": s["name"], "shortcut": True, "current": s["current"], "proposed": s["paste"],
              "reason": s["reason"], "applied": False} for s in shortcuts]
    if a.json:
        dump({"appid": a.appid, "entries": rows})
        return OK
    for g in rows:
        print("%s\n  now:      %s" % (g["name"], g["current"] or "(none)"))
        if g["proposed"]:
            print("  %s: %s" % ("paste by hand" if g["shortcut"] else "proposed", g["proposed"]))
        else:
            print("  %s" % g["reason"])
    return OK


# ---- companions ----------------------------------------------------------------------------------

def cmd_companion(a):
    comps, state = gp.load()
    if a.action == "list":
        if a.json:
            dump({"companions": comps, "file": state})
        elif state == "corrupt":
            print("The companion list file is unreadable; it is kept as .bad at the next change.")
        else:
            for c in comps:
                print("%-4s %s  (%s)" % ("on" if c["enabled"] else "off", c["name"], tilde(c["match"])))
            if not comps:
                print("No companion apps.")
        return OK
    if a.action == "add":
        new = comps + [{"name": a.name or gp.base(a.text), "match": a.text, "enabled": True}]
    else:
        new = [c for c in comps if a.text not in (c["match"], c["name"])]
        if len(new) == len(comps):
            raise Failure("no companion is called %s" % a.text)
    try:
        gp.save(norn_data.clean_companions(new))
    except ValueError as e:
        raise Failure(str(e))
    print("Saved. The watcher picks it up within a few seconds.")
    return OK


# ---- the installer -------------------------------------------------------------------------------

def installer(args):
    path = os.path.join(os.environ.get("NORN_APP_DIR") or APP_DIR, INSTALLER)
    if not os.path.isfile(path):
        raise Failure("%s is not there: this command needs a Deck installation" % path, UNAVAILABLE)
    sys.stdout.flush()
    os.execv("/bin/bash", ["/bin/bash", path] + args)


def yes(a):
    return ["--yes"] if a.yes else []


def cmd_proton(a):
    if a.json and a.action != "status":
        raise Failure("--json goes with proton status only", USAGE)
    installer(["proton", a.action] + (["--json"] if a.json else []) + yes(a))


def cmd_update(a):
    installer(["update"] + yes(a))


def cmd_uninstall(a):
    installer(["--uninstall"] + yes(a))


# ---- doctor and logs -----------------------------------------------------------------------------

def scrubber():
    """A function that takes user name, host name and home paths out of a text."""
    homes = sorted({h for h in (os.path.expanduser("~"), os.path.realpath(os.path.expanduser("~"))) if len(h) > 1},
                   key=len, reverse=True)
    words = []
    try:
        import pwd
        words.append((pwd.getpwuid(os.getuid()).pw_name, "<user>", 0))
    except (ImportError, KeyError):
        pass
    words.append((socket.gethostname(), "<host>", re.I))
    rules = [(re.compile(r"(?<![\w-])%s(?![\w-])" % re.escape(w), flags), new) for w, new, flags in words if len(w) > 1]

    def clean(text):
        for h in homes:
            text = text.replace(h, "~")
        text = re.sub(r"(/var)?/home/[^/\s:;,'\"]+", "~", text)
        for rx, new in rules:
            text = rx.sub(new, text)
        return text
    return clean


def scrub(value, clean):
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, dict):
        return {k: scrub(v, clean) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v, clean) for v in value]
    return value


def doctor_rows():
    status, _code = collect_status()
    row = norn_health.row
    rows = [row("layout", "Layout", norn_health.INFO, status["layout"]),
            row("protection", "Protection", norn_health.ATTENTION if status["protection"] == "off" else norn_health.INFO,
                "Master switch: %s." % status["protection"], "Run: norn on" if status["protection"] == "off" else ""),
            row("helper", "Root helper", norn_health.OK if status["helper"] == "ok" else norn_health.ATTENTION,
                "%s. %s" % (status["helper"], status["error"]))]
    return rows + card_rows() + norn_health.Health().collect()


def cmd_doctor(a):
    rows = scrub(doctor_rows(), scrubber())
    if a.json:
        dump({"version": VERSION, "rows": rows})
        return OK
    print("Norn %s" % VERSION)
    for r in rows:
        print("[%s] %s: %s" % (r["status"], r["item"], r["found"]))
        if r["todo"] and r["status"] == norn_health.ATTENTION:
            print("    %s" % r["todo"])
    return OK


def cmd_logs(a):
    units = [("helper", [], [gp.ROOT_UNIT, "norn-control.service"]), ("watcher", ["--user"], [gp.WATCH_UNIT])]
    clean, out = scrubber(), {}
    for key, scope, names in units:
        cmd = ["journalctl"] + scope + ["--no-pager", "--no-hostname", "-o", "short-iso", "-n", str(a.lines)]
        for n in names:
            cmd += ["-u", n]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=30)
        except (OSError, subprocess.SubprocessError) as e:
            raise Failure("the journal cannot be read (%s)" % e, UNAVAILABLE)
        if r.returncode:
            raise Failure("the journal cannot be read: %s" % clean(r.stderr.strip()[:200]), UNAVAILABLE)
        out[key] = [clean(line) for line in r.stdout.splitlines()]
    if a.json:
        dump(out)
        return OK
    for key, lines in out.items():
        print("== %s" % key)
        print("\n".join(lines) or "(nothing)")
    return OK


# ---- storage -------------------------------------------------------------------------------------

def gib(n):
    return "?" if n is None else "%.1f GiB" % (n / 2**30)


def cmd_storage(a):
    need_steam()
    d = norn_storage.report()
    if a.json:
        dump(d)
        return OK
    for where, s in sorted(d["space"].items()):
        print("%-9s %s free of %s" % (where, gib(s["free_bytes"]), gib(s["total_bytes"])))
    print("Games (wait: share of a session in which the game waited for storage, last %d sessions):" % norn_storage.KEEP)
    for g in d["games"]:
        wait = "%.1f%%" % g["wait_percent"] if g["wait_percent"] is not None else "not measured: " + g["reason"]
        print("  %-9s %9s  %s: %s" % (g["location"], gib(g["size_bytes"]), g["name"], wait))
    if d["suggestions"]:
        print("Card games that waited longest; moving them to internal storage (Steam: Settings, Storage) may help:")
        for s in d["suggestions"]:
            print("  %s: %.1f%% waiting, %s%s" % (s["name"], s["wait_percent"], gib(s["size_bytes"]),
                                                  "" if s["fits"] else ", does not fit in the free internal space"))
    else:
        print("No measured card game waited enough to suggest moving it.")
    return OK


def card_rows():
    """doctor's rows about the SD card. No serial number, card identity or mount point."""
    row = norn_health.row
    present = norn_sd.cards()
    if not present:
        return [row("sdcard", "SD card", norn_health.INFO, "No SD card is in.")]
    out = []
    for n, card in enumerate(present):
        suffix = "" if n == 0 else str(n + 1)
        mode = norn_sd.bus_mode(card)
        out.append(row("sdcard" + suffix, "SD card", norn_health.INFO, "Present. Bus mode: %s."
                       % (mode or "not readable without root")))
        for name, source, point, options in norn_sd.card_mounts():
            if name != card:
                continue
            space, errors = norn_sd.space(point), norn_sd.ext4_errors(source)
            found = "%s free of %s." % (gib(space[0]), gib(space[1])) if space else "Free space unknown."
            status, todo = norn_health.OK, ""
            if "ro" in options:
                status = norn_health.ATTENTION
                found += " Mounted read-only."
                todo = "A card is often remounted read-only after errors: back up what is on it and check it."
            if errors:
                status = norn_health.ATTENTION
                found += " The file system has recorded %d error(s)." % errors
                todo = "Back up what is on the card and check it (fsck, or format it in Steam)."
            elif errors == 0:
                found += " No file system errors recorded."
            out.append(row("sdfs%s-%s" % (suffix, os.path.basename(source)), "SD card file system", status, found, todo))
    return out


# ---- main ----------------------------------------------------------------------------------------

class Parser(argparse.ArgumentParser):
    """Never coloured (Python 3.14 colours help and usage by default); subparsers are of the same class."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.color = False


def parser():
    ap = Parser(prog="norn", description="Norn from a terminal.")
    ap.add_argument("--version", action="version", version="norn " + VERSION)
    sub = ap.add_subparsers(dest="command", metavar="COMMAND")

    def add(name, fn, text, js=False):
        p = sub.add_parser(name, help=text, description=text)
        p.set_defaults(fn=fn)
        if js:
            p.add_argument("--json", action="store_true", help="answer as JSON")
        return p

    add("status", cmd_status, "what runs and what is applied", True).add_argument(
        "--watch", action="store_true", help="repeat until interrupted")
    add("on", cmd_on_off, "turn all protection on")
    add("off", cmd_on_off, "turn all protection off and put everything back")
    p = add("set", cmd_set, "switch one feature")
    p.add_argument("feature", help=", ".join(ROOT_SWITCHES + USER_SWITCHES))
    p.add_argument("value", choices=["on", "off"])
    p = add("tune", cmd_tune, "live tuning of a game's CPU layout", True)
    p.add_argument("action", nargs="?", default="status", choices=["status", "watch", "auto", "off", "show", "reset"])
    p.add_argument("appid", nargs="?", type=appid_value)
    add("games", cmd_games, "installed games and their core settings", True)
    add("storage", cmd_storage, "where games are (SD card or internal) and how long they waited for storage", True)
    p = add("game", cmd_game, "one game's settings", True)
    p.add_argument("appid", type=appid_value)
    p.add_argument("--cores", type=cores_value, help="all, physical or a number of physical cores")
    p = add("options", cmd_options, "a game's Steam launch options with norn-run (changes need Steam closed)", True)
    p.add_argument("appid", type=appid_value)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true", help="add norn-run")
    g.add_argument("--undo", action="store_true", help="put the previous options back")
    p = add("companion", cmd_companion, "apps that get the same priority as games")
    csub = p.add_subparsers(dest="action", metavar="ACTION", required=True)
    c = csub.add_parser("add", help="add by program name or path")
    c.add_argument("text", metavar="match")
    c.add_argument("--name")
    csub.add_parser("remove", help="remove by name or match").add_argument("text", metavar="name")
    csub.add_parser("list", help="show the list").add_argument("--json", action="store_true")
    p = add("proton", cmd_proton, "the Proton build the installer manages", True)
    p.add_argument("action", choices=["status", "install", "default", "undo"])
    p.add_argument("--yes", action="store_true", help="ask nothing; take the installer's default answers")
    add("doctor", cmd_doctor, "read-only check of the settings that matter", True)
    add("logs", cmd_logs, "recent messages of Norn's services", True).add_argument(
        "-n", "--lines", type=int, default=50)
    for name, fn, text in (("update", cmd_update, "update this installation"), ("uninstall", cmd_uninstall, "remove Norn")):
        add(name, fn, text + " (sudo asks for your password: use a terminal)").add_argument(
            "--yes", action="store_true", help="ask nothing; take the installer's default answers")
    return ap


def main(argv=None):
    ap = parser()
    a = ap.parse_args(argv)
    if not a.command:
        ap.print_help(sys.stderr)
        return USAGE
    try:
        return a.fn(a)
    except Failure as e:
        err(str(e))
        return e.code
    except OSError as e:
        err(tilde(str(e)))
        return FAILED
    except KeyboardInterrupt:
        return FAILED


if __name__ == "__main__":
    sys.exit(main())
