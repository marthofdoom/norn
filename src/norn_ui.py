"""Window settings that need no Qt: the remembered "first close" hint, the autostart entry, icon file lookup, the
single-instance socket path. Never touches a file it did not write (the marker decides)."""
# norn-managed-file
import json
import os

import norn_common as gp

DESKTOP_ID = "io.github.marthofdoom.norn"
MARK = "norn-managed-file"


def ui_path():
    return os.environ.get("NORN_UI") or os.path.expanduser("~/.config/%s/ui.json" % gp.APP_ID)


def load_ui(path=None):
    try:
        with open(path or ui_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_ui(d, path=None):
    path = path or ui_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def socket_path(create=True):
    """The single-instance socket: in the user's runtime directory, in a directory only the user can enter."""
    run = os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid()
    d = os.path.join(run, gp.APP_ID)
    if create:
        os.makedirs(d, mode=0o700, exist_ok=True)
    return os.path.join(d, "gui.sock")


def icon_files(name, program):
    """Where to look for an icon file when the theme has none: next to the program, or in assets/ of a checkout."""
    here = os.path.dirname(os.path.realpath(program))
    data = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return [os.path.join(here, "..", "assets", name + ".svg"), os.path.join(here, name + ".svg"),
            os.path.join(data, "icons", "hicolor", "scalable", "apps", name + ".svg")]


def tray_icon_name(text_lightness):
    """The mark is chosen by the panel's brightness; the window text colour is the hint: light text means a dark
    panel, which needs the light mark."""
    return DESKTOP_ID + ("-tray-light" if text_lightness >= 128 else "-tray-dark")


# ---- "Start in the tray at login" -------------------------------------------------------------------

def autostart_path():
    cfg = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(cfg, "autostart", DESKTOP_ID + ".desktop")


def autostart_state():
    """"on" (our file), "off" (none) or "foreign" (a file that is not ours: never touched)."""
    p = autostart_path()
    if not os.path.lexists(p):
        return "off"
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return "on" if MARK in f.read() and not os.path.islink(p) else "foreign"
    except OSError:
        return "foreign"


def quote_arg(a):
    return '"%s"' % a.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`") \
        if any(c in a for c in ' \t"\'\\$`<>~|&;*?#()') else a


def launcher_command(script):
    """The installed wrapper if there is one, else this program run by python3."""
    wrapper = os.path.expanduser("~/.local/bin/norn-gui")
    if os.path.isfile(wrapper):
        return [wrapper]
    return ["/usr/bin/python3", os.path.realpath(script)]


def set_autostart(on, script):
    """Write or remove our autostart entry. Returns "" when done, else one line of text. A file that is not ours
    is never changed or removed."""
    p, state = autostart_path(), autostart_state()
    if state == "foreign":
        return "%s exists and was not written by Norn; left alone" % p
    try:
        if not on:
            if state == "on":
                os.unlink(p)
            return ""
        text = ("[Desktop Entry]\nType=Application\nName=Norn\nComment=Norn in the tray\nExec=%s --tray\n"
                "Icon=%s\nTerminal=false\nX-GNOME-Autostart-enabled=true\n# %s\n"
                % (" ".join(quote_arg(a) for a in launcher_command(script)), DESKTOP_ID, MARK))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = "%s.tmp%d" % (p, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, p)
        return ""
    except OSError as e:
        return "Could not change the autostart entry: %s" % e
