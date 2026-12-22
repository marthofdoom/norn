"""Steam's default Proton: the "0" entry of CompatToolMapping in config.vdf. set, undo and status, only while Steam
is not running; every other byte of config.vdf is kept, and the file is backed up first.

The entry is written the way Steam writes it: name, an empty config, priority 75 (the per-game choices have 250).
Valve does not document this; it is what Steam's own files hold, for example
  https://github.com/PierreBeucher/cloudypad/blob/b5925952/containers/sunshine/overlay/cloudy/conf/steam/config.vdf
  https://github.com/Compile-Time/GE-Man/blob/232c38a5/test_resources/assets/config.vdf"""
# norn-managed-file
import argparse
import json
import os
import subprocess
import sys
import unicodedata

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import norn_common as gp  # noqa: E402
import norn_steamopts as so  # noqa: E402

STEAM_PATH = (b"installconfigstore", b"software", b"valve", b"steam")
MAPPING = b"CompatToolMapping"
PRIORITY = "75"
LISTED = 15             # games named in the text list of own Proton settings


def config_file(home):
    return os.path.join(home, ".local/share/Steam/config/config.vdf")


def tool_dir(home, name):
    return os.path.join(home, ".local/share/Steam/compatibilitytools.d", name)


def tool_name(home, name):
    """The name Steam knows the tool in folder name by: the one its compatibilitytool.vdf declares."""
    try:
        with open(os.path.join(tool_dir(home, name), "compatibilitytool.vdf"), encoding="utf-8", errors="replace") as f:
            tools = gp.parse_vdf(f.read())["compatibilitytools"]["compat_tools"]
        return next(iter(tools))
    except (OSError, KeyError, TypeError, StopIteration):
        return name


def game_running(proc="/proc", uid=gp.UID):
    """True when a game started by Steam runs (they all run under its reaper), or when that cannot be told."""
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
                if f.read().strip() == b"reaper":
                    return True
            with open("%s/%s/cmdline" % (proc, e.name), "rb") as f:
                if b"SteamLaunch\0AppId=" in f.read():
                    return True
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


def unit_state():
    """ActiveState of Gaming Mode's Steam service; "unknown" when it cannot be told."""
    try:
        r = subprocess.run(["systemctl", "--user", "show", "-p", "ActiveState", "--value", "steam-launcher.service"],
                           capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        return "inactive"                      # no systemd: there is no such service
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return r.stdout.strip() if r.returncode == 0 else "unknown"


# ---- the entry ------------------------------------------------------------------------------

def _block(nodes, name):
    node = so.child(nodes, name)
    if node is not None and node.children is None:
        raise so.Refused("%s is not a section" % name.decode())
    return node


def _find(data):
    """(the Steam section, CompatToolMapping or None, its "0" entry or None)."""
    nodes, steam = so.parse(data), None
    for name in STEAM_PATH:
        steam = _block(nodes, name)
        if steam is None:
            raise so.Refused("this is not a config.vdf with a Steam section")
        nodes = steam.children
    mapping = _block(steam.children, MAPPING)
    entry = _block(mapping.children, b"0") if mapping else None
    return steam, mapping, entry


def values(data, entry):
    """{"name", "config", "priority"} of an entry."""
    out = {"name": "", "config": "", "priority": ""}
    for n in entry.children:
        key = n.key.decode("utf-8", "replace").lower()
        if key in out and n.children is None:
            out[key] = so.unescape(data[n.vstart:n.vend])
    return out


def _span(data, node):
    """The whole lines of a section."""
    start = so._line_start(data, node.kstart)
    end = data.find(b"\n", node.close)
    if end < 0 or data[node.close + 1:end].strip():
        raise so.Refused("the file is not laid out one entry per line")
    return start, end + 1


def _newline(data):
    return b"\r\n" if b"\r\n" in data[:4096] else b"\n"


def _entry_text(indent, nl, want):
    lines = [b'"0"', b"{"] + [b'\t"%s"\t\t"%s"' % (k.encode(), so.escape(want[k]))
                              for k in ("name", "config", "priority")] + [b"}"]
    return b"".join(indent + line + nl for line in lines)


def with_entry(data, want):
    """(new data, the replaced lines or None, whether CompatToolMapping had to be made)."""
    steam, mapping, entry = _find(data)
    nl = _newline(data)
    if entry is not None:
        start, end = _span(data, entry)
        indent = data[start:entry.kstart]
        return data[:start] + _entry_text(indent, nl, want) + data[end:], data[start:end], False
    parent = mapping or steam
    at = so._line_start(data, parent.close)
    indent = data[at:parent.close] + b"\t"
    if mapping is not None:
        return data[:at] + _entry_text(indent, nl, want) + data[at:], None, False
    block = (indent + b'"' + MAPPING + b'"' + nl + indent + b"{" + nl + _entry_text(indent + b"\t", nl, want)
             + indent + b"}" + nl)
    return data[:at] + block + data[at:], None, True


def without_entry(data, previous, created):
    """data with the "0" entry put back to the previous lines (None: removed)."""
    _steam, mapping, entry = _find(data)
    if previous is None and created and len(mapping.children) == 1:
        start, end = _span(data, mapping)
    else:
        start, end = _span(data, entry)
    return data[:start] + (previous or b"") + data[end:]


class Proton:
    def __init__(self, home=None, proc="/proc"):
        self.home = home or os.path.expanduser("~")
        self.proc = proc
        self.files = so.Options(self.home, proc=proc)
        self.record = os.path.join(self.files.state, "proton-default.json")
        self.config = config_file(self.home)

    def require_closed(self):
        """No Steam process, and the service that would start one is not running."""
        self.files.require_closed()
        if unit_state() not in ("inactive", "failed"):
            raise so.Refused("Steam's service (steam-launcher) is not stopped")

    def saved(self):
        """{"applied": [values we wrote], "previous": text or None, "created": bool}, or None."""
        try:
            with open(self.record, encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d["applied"], list) or not (d["previous"] is None or isinstance(d["previous"], str)):
                raise ValueError
            d["created"] = bool(d["created"])
            return d
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            raise so.Refused("the record of the previous default (%s) is unreadable" % self.record)

    def current(self):
        """(data, the values of the "0" entry or None)."""
        try:
            data = self.files.read(self.config)
        except FileNotFoundError:
            raise so.Refused("%s does not exist: start Steam once" % self.config)
        entry = _find(data)[2]
        return data, values(data, entry) if entry else None

    def _write(self, old, new):
        backup = self.files.backup(self.config, old)

        def check():
            self.require_closed()
            if self.files.read(self.config) != old:
                raise so.Refused("the file changed while it was being edited")
        self.files.write_atomic(self.config, new, os.stat(self.config).st_mode & 0o7777, check)
        if self.files.read(self.config) != new:
            raise so.ReadBack("The file WAS replaced but does not read back as written. The previous file is at " + backup)
        return backup

    def set_default(self, name):
        """Make the tool in folder name the default. Returns False when it already is."""
        if not os.path.isfile(os.path.join(tool_dir(self.home, name), "compatibilitytool.vdf")):
            raise so.Refused("%s is not installed in Steam's compatibilitytools.d" % name)
        self.require_closed()
        want = {"name": tool_name(self.home, name), "config": "", "priority": PRIORITY}
        data, cur = self.current()
        if cur and cur["name"] == want["name"]:
            return False
        rec = self.saved()
        new, previous, created = with_entry(data, want)
        if rec and cur in rec["applied"]:                 # still ours: the value from before us stays the one to restore
            rec["applied"] = [v for v in rec["applied"] if v != want] + [want]
        else:
            rec = {"applied": [want], "created": created,
                   "previous": None if previous is None else previous.decode("latin-1")}
        os.makedirs(self.files.state, mode=0o700, exist_ok=True)
        self.files.write_atomic(self.record, (json.dumps(rec) + "\n").encode(), 0o600)     # first: undo stays possible
        self._write(data, new)
        return True

    def undo(self):
        """Put the previous default back if the entry is still ours. Returns what happened."""
        rec = self.saved()
        if rec is None:
            return "Norn did not change Steam's default Proton"
        self.require_closed()
        data, cur = self.current()
        if cur not in rec["applied"]:
            os.unlink(self.record)
            return "Steam's default Proton was changed since; left as it is"
        previous = None if rec["previous"] is None else rec["previous"].encode("latin-1")
        self._write(data, without_entry(data, previous, rec["created"]))
        os.unlink(self.record)
        return "Steam's default Proton is back to what it was"

    def own_choices(self):
        """(installed games with a Proton setting of their own, the number of non-Steam entries with one). Reads only."""
        data = self.files.read(self.config)
        mapping = _find(data)[1]
        installed, games, other = self.files.installed(), [], 0
        for n in mapping.children if mapping else []:
            app = n.key.decode("utf-8", "replace")
            tool = values(data, n)["name"] if app != "0" and n.children is not None else ""
            if not tool:
                continue
            if gp.is_non_steam(app):
                other += 1
            elif app in installed and not so.TOOL_NAME_RE.match(installed[app]):
                games.append({"appid": app, "name": printable(installed[app]), "proton": printable(tool)})
        return sorted(games, key=lambda g: (g["name"].lower(), g["appid"])), other

    def status(self, name):
        out = {"name": name, "installed": os.path.isfile(os.path.join(tool_dir(self.home, name), "compatibilitytool.vdf")),
               "default": None, "is_default": False, "set_by_norn": False, "error": None,
               "steam_running": so.steam_running(self.proc), "own_games": [], "own_non_steam": 0}
        try:
            cur = self.current()[1]
            rec = self.saved()
            if cur:
                out["default"] = cur["name"]
                out["is_default"] = cur["name"] == tool_name(self.home, name)
                out["set_by_norn"] = bool(rec and cur in rec["applied"])
            out["own_games"], out["own_non_steam"] = self.own_choices()
        except (so.Refused, OSError) as e:
            out["error"] = str(e)
        return out

    def used(self, name):
        """True when config.vdf names the tool in folder name for any game, or when that cannot be told."""
        try:
            data = self.files.read(self.config)
            mapping = _find(data)[1]
            want = tool_name(self.home, name)
            return any(values(data, n)["name"] == want for n in (mapping.children if mapping else []) if n.children is not None)
        except FileNotFoundError:
            return False
        except (so.Refused, OSError):
            return True


def printable(text):
    """Without control characters: names come from files and go to a terminal."""
    return "".join(c for c in text if not unicodedata.category(c).startswith("C"))


def own_lines(games, other):
    out = []
    if games:
        out.append("Games with their own Proton setting, which do not follow the default (not changed):")
        out += ["  %s: %s" % (g["name"], g["proton"]) for g in games[:LISTED]]
        if len(games) > LISTED:
            out.append("  and %d more (norn proton status --json lists them all)" % (len(games) - LISTED))
    if other:
        out.append("Non-Steam entries with their own Proton setting: %d" % other)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("action", choices=["status", "set", "undo", "busy", "used", "own"])
    ap.add_argument("--name", default="")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--proc", default="/proc")
    a = ap.parse_args(argv)
    p = Proton(proc=a.proc)
    try:
        if a.action == "busy":
            print("game" if game_running(a.proc) else "steam" if so.steam_running(a.proc) else "none")
        elif a.action == "used":
            return 0 if p.used(a.name) else 1
        elif a.action == "own":
            for line in own_lines(*p.own_choices()):
                print(line)
        elif a.action == "set":
            changed = p.set_default(a.name)
            print("%s is %s Steam's default Proton" % (a.name, "now" if changed else "already"))
        elif a.action == "undo":
            print(p.undo())
        else:
            s = p.status(a.name)
            if a.json:
                print(json.dumps(s))
            else:
                print("%s: %s" % (s["name"], "installed" if s["installed"] else "not installed"))
                print("Steam's default Proton: %s" % (s["error"] or s["default"] or "Steam's own choice"))
                for line in own_lines(s["own_games"], s["own_non_steam"]):
                    print(line)
    except (so.Refused, OSError) as e:
        print("refused: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
