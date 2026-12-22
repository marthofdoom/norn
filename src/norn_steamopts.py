"""Steam launch options: list them, propose a line with norn-run, apply it and undo it. Only while Steam is not
running; only the one value is changed and every other byte of localconfig.vdf is kept; anything not understood
is refused. Non-Steam shortcuts are only read."""
# norn-managed-file
import argparse
import glob
import json
import os
import re
import shlex
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import norn_common as gp  # noqa: E402

KEY = b"LaunchOptions"
APPS_PATH = (b"userlocalconfigstore", b"software", b"valve", b"steam", b"apps")
STEAM_COMMS = ("steam", "steam.sh", "steamwebhelper")
TOOL_NAME_RE = re.compile(r"^(Proton[ -]|Steam Linux Runtime|Steamworks Common)")


class Refused(Exception):
    """Nothing was changed; the text says why."""


# ---- VDF text: parsed into byte positions, edited in place ----------------------------------

class ReadBack(Refused):
    """The file WAS replaced but does not hold what was written; the text says where the previous one is."""


class Node:
    """One "key" value or "key" { ... } pair. key is the raw text between the quotes; for a value, vstart/vend
    are the positions of its raw text; for a block, children is a list and close the position of its "}"."""
    __slots__ = ("key", "kstart", "vstart", "vend", "children", "close")

    def __init__(self, key, kstart):
        self.key, self.kstart, self.children = key, kstart, None
        self.vstart = self.vend = self.close = None


TOKEN_RE = re.compile(rb'(?P<space>[ \t\r\n]+)|(?P<comment>//[^\n]*)|(?P<string>"(?:[^"\\\x00]|\\[^\x00])*")|'
                      rb'(?P<brace>[{}])', re.S)


def parse(data):
    """The top level nodes of a text VDF file. Raises Refused on anything that is not plain quoted KeyValues."""
    pos = 3 if data.startswith(b"\xef\xbb\xbf") else 0
    top = []
    stack, key = [top], None
    opened = []
    while pos < len(data):
        m = TOKEN_RE.match(data, pos)
        if not m:
            raise Refused("the file has something this tool does not understand at byte %d" % pos)
        kind, start, pos = m.lastgroup, pos, m.end()
        if kind == "string":
            if key is None:
                key = Node(data[start + 1:pos - 1], start)
            else:
                key.vstart, key.vend = start + 1, pos - 1
                stack[-1].append(key)
                key = None
        elif kind == "brace":
            if data[start:pos] == b"{":
                if key is None or len(stack) > 64:
                    raise Refused("a { without a name at byte %d" % start)
                key.children = []
                stack[-1].append(key)
                stack.append(key.children)
                opened.append(key)
                key = None
            else:
                if key is not None or not opened:
                    raise Refused("a } that does not fit at byte %d" % start)
                opened.pop().close = start
                stack.pop()
    if key is not None or opened:
        raise Refused("the file ends in the middle of something")
    return top


def child(nodes, name):
    """The one node called name (bytes, any case), None if absent; Refused when there is more than one."""
    got = [n for n in nodes if n.key.lower() == name.lower()]
    if len(got) > 1:
        raise Refused("%r appears more than once" % name.decode("utf-8", "replace"))
    return got[0] if got else None


def walk(nodes, path):
    node = None
    for name in path:
        node = child(nodes, name)
        if node is None or node.children is None:
            return None
        nodes = node.children
    return node


ESCAPES = {"\\": "\\", '"': '"', "n": "\n", "t": "\t"}


def unescape(raw):
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("the current options are not valid UTF-8")

    def one(m):
        if m.group(1) not in ESCAPES:
            raise Refused("the current options hold an escape this tool does not know")
        return ESCAPES[m.group(1)]
    return re.sub(r"\\(.)", one, text, flags=re.S)


def escape(value):
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise Refused("options with line breaks or control characters are not written")
    return value.replace("\\", "\\\\").replace('"', '\\"').encode("utf-8")


def app_nodes(data):
    """{appid: its block} of a localconfig.vdf."""
    apps = walk(parse(data), APPS_PATH)
    if apps is None:
        raise Refused("this is not a localconfig.vdf with an apps section")
    out = {}
    for n in apps.children:
        key = n.key.decode("utf-8", "replace")
        if n.children is not None:
            if key in out:
                raise Refused("AppId %s appears more than once" % key)
            out[key] = n
    return out


def option_of(data, apps, appid):
    """The game's launch options from already parsed app blocks, or None when it has none set."""
    node = apps.get(appid)
    if node is None:
        return None
    opt = child(node.children, KEY)
    if opt is None:
        return None
    if opt.children is not None:
        raise Refused("LaunchOptions is not a value")
    return unescape(data[opt.vstart:opt.vend])


def get_option(data, appid):
    return option_of(data, app_nodes(data), appid)


def _line_start(data, pos):
    start = data.rfind(b"\n", 0, pos) + 1
    if data[start:pos].strip(b" \t"):
        raise Refused("the file is not laid out one entry per line")
    return start


def _edit(data, apps, appid, value):
    """(start, end, replacement) that gives the game this value, or None when there is nothing to do."""
    node = apps.get(appid)
    if node is None:
        raise Refused("Steam has no entry for this game yet: open its properties in Steam once, then close Steam")
    opt = child(node.children, KEY)
    if opt is not None and opt.children is not None:
        raise Refused("LaunchOptions is not a value")
    if value is None:
        if opt is None:
            return None
        start = _line_start(data, opt.kstart)
        end = data.find(b"\n", opt.vend + 1)
        if end < 0 or data[opt.vend + 1:end].strip():
            raise Refused("the file is not laid out one entry per line")
        return start, end + 1, b""
    if opt is not None:
        return opt.vstart, opt.vend, escape(value)
    start = _line_start(data, node.close)
    newline = b"\r\n" if data[max(0, start - 2):start] == b"\r\n" else b"\n"
    line = data[start:node.close] + b'\t"' + KEY + b'"\t\t"' + escape(value) + b'"' + newline
    return start, start, line


def apply_edits(data, edits):
    out, pos = [], 0
    for start, end, new in sorted(e for e in edits if e):
        out += [data[pos:start], new]
        pos = end
    return b"".join(out) + data[pos:]


def set_option(data, appid, value):
    """data with the game's LaunchOptions set to value; None removes the line."""
    return apply_edits(data, [_edit(data, app_nodes(data), appid, value)])


# ---- the proposed line ----------------------------------------------------------------------

def command_positions(line):
    """Positions of %command% that stand alone outside quotes, and whether there are others (inside quotes, a
    substitution or glued to a word). Raises Refused on unbalanced quoting."""
    free, other, quote, depth, i = [], 0, None, 0, 0
    while i < len(line):
        c = line[i]
        if line.startswith("%command%", i):
            alone = (i == 0 or line[i - 1] in " \t;") and (i + 9 == len(line) or line[i + 9] in " \t;&|<>")
            if quote or depth or not alone:
                other += 1
            else:
                free.append(i)
            i += 9
            continue
        if c == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            if c == quote:
                quote = None
        elif c in "\"'`":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif c == "#" and (i == 0 or line[i - 1] in " \t"):
            raise Refused("the options contain a # comment")
        i += 1
    if quote or depth:
        raise Refused("the quotes or brackets in the options do not match")
    return free, other


def uses_norn(line):
    return bool(re.search(r"(^|[\s'\"/])norn-run($|[\s'\"])", line or ""))


def propose(original, runner):
    """The line to use: the user's options unchanged, with norn-run put immediately before %command%, so their
    variables, wrappers and arguments keep working and norn-run sees what they set. Raises Refused."""
    original = original or ""
    if uses_norn(original):
        raise Refused("these options already use norn-run")
    run = shlex.quote(runner)
    if not original.strip():
        return "%s %%command%%" % run
    escape(original)
    free, other = command_positions(original)
    if other or len(free) > 1:
        raise Refused("%command% is quoted, repeated or part of a word; add norn-run by hand")
    if free:
        return "%s%s %s" % (original[:free[0]], run, original[free[0]:])
    if original.lstrip()[0] not in "-+":
        raise Refused("there is no %command% and the options do not start with a game argument (- or +)")
    return "%s %%command%% %s" % (run, original.lstrip())        # Steam appends such arguments to the command


HINTS = (
    (r"\bgamemoderun\b", "gamemoderun is not needed for Norn's own GameMode registration and does not conflict with "
     "it; you may remove it. Keep it if your gamemode.ini sets renice or ioprio, which act on the registered process."),
    (r"\bPROTON_NO_ESYNC=", "PROTON_NO_ESYNC does nothing from Proton 11 on."),
    (r"\bPROTON_NO_NTSYNC=(?!0)", "PROTON_NO_NTSYNC turns NTsync off for this game. Remove it unless the game needs that."),
    (r"\bPROTON_NO_FSYNC=(?!0)", "PROTON_NO_FSYNC turns fsync off. Remove it unless the game needs that."),
    (r"\bPROTON_USE_NTSYNC=1\b", "PROTON_USE_NTSYNC=1 is only read by CachyOS Proton 10, where NTsync is already on "
     "for Steam games by default."),
    (r"\bPROTON_LOG=(?!0)", "PROTON_LOG writes a debug log on every start, which costs speed. Norn does not add frame "
     "measuring while it is set."),
)


def hints(line):
    return [text for pat, text in HINTS if re.search(pat, line or "")]


def explain(original, proposed):
    out = ["norn-run starts the game. It changes nothing unless you set a core layout or frame measuring, and it "
           "starts the game unchanged if anything goes wrong. NTsync and fsync need no options: Proton turns them on."]
    if original:
        out.append("Your own options stay in the line and take precedence.")
    return out + hints(original)


# ---- Steam ----------------------------------------------------------------------------------

def steam_running(proc="/proc", uid=gp.UID):
    """True when a Steam client of this user runs, or when that cannot be told."""
    try:
        entries = list(os.scandir(proc))
    except OSError:
        return True
    for e in entries:
        if not e.name.isdigit():
            continue
        try:
            if e.stat().st_uid != uid:
                continue
            with open("%s/%s/comm" % (proc, e.name), "rb") as f:
                if f.read().strip().decode("utf-8", "replace") in STEAM_COMMS:
                    return True
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


def is_flatpak(path):
    return "/.var/app/" in os.path.realpath(path)


class Options:
    def __init__(self, home=None, state=None, runner=None, proc="/proc"):
        self.home = home or os.path.expanduser("~")
        self.state = state or os.path.join(self.home, ".local/share/norn")
        self.runner = runner or os.path.join(self.home, ".local/bin/norn-run")
        self.proc = proc

    def installed(self):
        """{appid: name} from the appmanifest files of every library, read once."""
        out = {}
        for lib in gp.steam_libraries(self.home):
            for f in glob.glob(os.path.join(glob.escape(lib), "steamapps", "appmanifest_*.acf")):
                try:
                    with open(f, encoding="utf-8", errors="replace") as fh:
                        state = gp.parse_vdf(fh.read()).get("AppState", {})
                    out[state["appid"]] = state["name"]
                except (OSError, KeyError, TypeError, AttributeError):
                    continue
        return out

    def configs(self, name="localconfig.vdf"):
        out, seen = [], set()
        for root in gp.steam_roots(self.home):
            for p in sorted(glob.glob(os.path.join(glob.escape(root), "userdata", "*", "config", name))):
                r = os.path.realpath(p)
                if r not in seen:
                    seen.add(r)
                    out.append(r)
        return out

    def tools(self):
        """{appid: compatibility tool name} chosen in Steam (for display only)."""
        out = {}
        for root in gp.steam_roots(self.home):
            try:
                with open(os.path.join(root, "config/config.vdf"), encoding="utf-8", errors="replace") as f:
                    d = gp.parse_vdf(f.read())
            except OSError:
                continue
            for k in ("InstallConfigStore", "Software", "Valve", "Steam", "CompatToolMapping"):
                d = next((v for n, v in d.items() if n.lower() == k.lower() and isinstance(v, dict)), {})
            for app, v in d.items():
                if isinstance(v, dict) and v.get("name"):
                    out.setdefault(app, v["name"])
        return out

    @staticmethod
    def read(path):
        with open(path, "rb") as f:
            return f.read()

    def saved(self):
        """{"file\\nappid": {"original": text or None, "applied": text}}. An unreadable record is an error, never
        silently replaced: it holds the originals."""
        try:
            with open(os.path.join(self.state, "launch-originals.json"), encoding="utf-8") as f:
                d = json.load(f)["entries"]
            if not all(isinstance(v, dict) and "original" in v and "applied" in v for v in d.values()):
                raise ValueError
            return d
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise Refused("the record of your original options (%s/launch-originals.json) is unreadable" % self.state)

    def save(self, entries):
        os.makedirs(self.state, mode=0o700, exist_ok=True)
        self.write_atomic(os.path.join(self.state, "launch-originals.json"),
                          (json.dumps({"entries": entries}, indent=2) + "\n").encode(), 0o600)

    @staticmethod
    def write_atomic(path, data, mode, check=None):
        tmp = "%s.norn-tmp%d" % (path, os.getpid())
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fchmod(f.fileno(), mode)
                os.fsync(f.fileno())
            if check:
                check()
            os.replace(tmp, path)
        finally:
            if os.path.lexists(tmp):
                os.unlink(tmp)

    def backup(self, path, data):
        d = os.path.join(self.state, "backups")
        os.makedirs(d, mode=0o700, exist_ok=True)
        user = os.path.basename(os.path.dirname(os.path.dirname(path)))
        for n in range(1000):
            p = os.path.join(d, "%s-%03d-%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), n, user, os.path.basename(path)))
            try:
                fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            return p
        raise Refused("could not make a backup")

    def require_closed(self):
        if steam_running(self.proc):
            raise Refused("Steam is running. Exit Steam completely (Steam menu, Exit), then try again: Steam would "
                          "overwrite the change.")

    def rewrite(self, path, old, new, wanted):
        """Back up, replace atomically and read back. wanted: {appid: value} the file must now hold."""
        backup = self.backup(path, old)

        def check():
            self.require_closed()
            if self.read(path) != old:
                raise Refused("the file changed while it was being edited")
        self.write_atomic(path, new, os.stat(path).st_mode & 0o7777, check)
        try:
            got = self.read(path)
            apps = app_nodes(got)
            good = got == new and all(option_of(got, apps, a) == v for a, v in wanted.items())
        except (OSError, Refused):
            good = False
        if not good:
            raise ReadBack("The file WAS replaced but does not read back as written. Check it before starting "
                           "Steam; the previous file is at %s" % backup)
        return backup

    def listing(self):
        """One dict per game of every Steam user: file, appid, name, current, proposed (or None), reason, saved
        (restorable now), tool, readonly."""
        entries, tools, names, out = self.saved(), self.tools(), self.installed(), []
        for path in self.configs():
            try:
                data = self.read(path)
                apps = app_nodes(data)
            except (OSError, Refused) as e:
                out.append({"file": path, "appid": None, "name": path, "current": None, "proposed": None,
                            "reason": str(e), "saved": False, "tool": "", "readonly": True})
                continue
            for app in apps:
                name = names.get(app) or gp.fallback_name(app)
                if TOOL_NAME_RE.match(name):
                    continue
                g = {"file": path, "appid": app, "name": name, "current": None, "proposed": None, "reason": "",
                     "saved": False, "tool": tools.get(app, ""), "readonly": False}
                try:
                    g["current"] = option_of(data, apps, app)
                    if name == gp.fallback_name(app) and not g["current"]:
                        continue                            # not installed and nothing set
                    e = entries.get(path + "\n" + app)
                    g["saved"] = bool(e and e["applied"] == g["current"])
                    g["proposed"] = propose(g["current"], self.runner)
                except Refused as e:
                    g["reason"] = str(e)
                if is_flatpak(path):
                    g["readonly"], g["reason"] = not g["saved"], ("Flatpak Steam cannot see norn-run on the host, "
                                                                  "so nothing is written here.")
                    g["proposed"] = None
                out.append(g)
        out.sort(key=lambda g: (g["name"].lower(), g["file"]))
        return out

    def apply(self, path, appid, expect=None):
        """Write the proposed line for one game. expect: the line the user was shown."""
        self.require_closed()
        if path not in self.configs():
            raise Refused("that file is not one of this user's Steam configs")
        if is_flatpak(path):
            raise Refused("Flatpak Steam cannot see norn-run on the host; a game would not start")
        if not (os.path.isfile(self.runner) and os.access(self.runner, os.X_OK)):
            raise Refused("%s is not installed: run \"norn-setup --user\" (package) or \"./install.sh --user\"" % self.runner)
        old = self.read(path)
        current = get_option(old, appid)
        line = propose(current, self.runner)
        if expect is not None and line != expect:
            raise Refused("the options changed since they were shown; look again")
        new = set_option(old, appid, line)
        if get_option(new, appid) != line:
            raise Refused("the edit does not read back")
        entries = self.saved()
        entries[path + "\n" + appid] = {"original": current, "applied": line}
        self.save(entries)                      # first: an interrupted write can still be undone
        return self.rewrite(path, old, new, {appid: line})

    def restore(self, path=None, appid=None):
        """Put the original options back for one game, or for all. Returns (restored, [(appid, reason)]). A game
        whose options changed since they were applied is left alone."""
        self.require_closed()
        entries = self.saved()
        by_file = {}
        for key in entries:
            p, a = key.split("\n", 1)
            if (path is None or p == path) and (appid is None or a == appid):
                by_file.setdefault(p, []).append(a)
        done, skipped = 0, []
        for p, apps in by_file.items():
            try:
                old = self.read(p)
                nodes = app_nodes(old)                  # parsed once, all edits made together
                wanted, finished, edits = {}, [], []
                for a in apps:
                    e = entries[p + "\n" + a]
                    try:
                        cur = option_of(old, nodes, a)
                        if cur == e["applied"]:
                            edits.append(_edit(old, nodes, a, e["original"]))
                            wanted[a] = e["original"]
                        elif cur != e["original"]:
                            skipped.append((a, "its options were changed since; left as they are"))
                            continue
                        finished.append(a)
                    except Refused as why:
                        skipped.append((a, str(why)))
                new = apply_edits(old, edits)
                if new != old:
                    self.rewrite(p, old, new, wanted)
                for a in finished:
                    del entries[p + "\n" + a]
                done += len(wanted)
                self.save(entries)
            except (OSError, Refused) as why:
                skipped += [(a, str(why)) for a in apps]
        return done, skipped

    def shortcuts(self):
        """Non-Steam games, read only: [{appid, name, current, paste (or None), reason}]."""
        out = []
        for path in self.configs("shortcuts.vdf"):
            try:
                data = gp.parse_binary_vdf(self.read(path))
            except OSError:
                continue
            for s in data.get("shortcuts", {}).values():
                if not isinstance(s, dict) or not s.get("appname"):
                    continue
                current = s.get("launchoptions") if isinstance(s.get("launchoptions"), str) else ""
                g = {"file": path, "appid": str(s.get("appid", 0) & 0xFFFFFFFF), "name": s["appname"],
                     "current": current, "paste": None, "reason": ""}
                try:
                    if is_flatpak(path):
                        raise Refused("Flatpak Steam cannot see norn-run on the host.")
                    g["paste"] = propose(current, self.runner)
                except Refused as e:
                    g["reason"] = str(e)
                out.append(g)
        return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("action", choices=["list", "apply", "restore"])
    ap.add_argument("appid", nargs="?")
    ap.add_argument("--all", action="store_true", help="restore every game")
    a = ap.parse_args(argv)
    o = Options()
    try:
        if a.action == "list":
            for g in o.listing():
                print("%s  %s\n  now:      %s\n  %s" % (g["appid"], g["name"], g["current"] or "(none)",
                      "proposed: " + g["proposed"] if g["proposed"] else g["reason"]))
            for g in o.shortcuts():
                print("non-Steam  %s\n  now:      %s\n  %s" % (g["name"], g["current"] or "(none)",
                      "paste by hand: " + g["paste"] if g["paste"] else g["reason"]))
        elif a.action == "apply":
            games = [g for g in o.listing() if g["appid"] == a.appid]
            if not games:
                raise Refused("give the AppId of a game from the list")
            for g in games:
                print("backup: " + o.apply(g["file"], g["appid"]))
        else:
            if not a.appid and not a.all:
                raise Refused("give an AppId or --all")
            done, skipped = o.restore(appid=a.appid)
            print("restored %d" % done)
            for app, why in skipped:
                print("not restored, %s: %s" % (app, why))
            return 1 if skipped else 0
    except (Refused, OSError) as e:
        print("%s: %s" % ("error" if isinstance(e, ReadBack) else "refused", e), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
