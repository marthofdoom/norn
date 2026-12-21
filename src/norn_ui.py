"""Window settings that need no Qt: the remembered "first close" hint, the autostart entry, icon file lookup, the
single-instance socket path. Never touches a file it did not write (the marker decides)."""
# norn-managed-file
import json
import os

import norn_common as gp

DESKTOP_ID = "io.github.marthofdoom.norn"
MARK = "norn-managed-file"
FLATPAK_COMMAND = "norn"        # what the Flatpak runs (its manifest "command")


def in_flatpak():
    """True inside a Flatpak sandbox. NORN_FLATPAK_INFO replaces /.flatpak-info (tests)."""
    return os.path.exists(os.environ.get("NORN_FLATPAK_INFO") or "/.flatpak-info")


def ui_path():
    cfg = os.environ.get("XDG_CONFIG_HOME") if in_flatpak() else None        # the sandbox's own config directory
    return os.environ.get("NORN_UI") or os.path.join(cfg or os.path.expanduser("~/.config"), gp.APP_ID, "ui.json")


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
    if in_flatpak():
        run = os.path.join(run, "app", DESKTOP_ID)          # the one runtime directory every run of this Flatpak shares
    d = os.path.join(run, gp.APP_ID)
    if create:
        os.makedirs(d, mode=0o700, exist_ok=True)
    return os.path.join(d, "gui.sock")


def icon_files(name, program):
    """Where to look for an icon file when the theme has none: next to the program, in assets/ of a checkout, or in the data
    directories (the .deb and the Flatpak keep the icons there)."""
    here = os.path.dirname(os.path.realpath(program))
    data = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    dirs = [data] + [d for d in (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":") if d]
    return [os.path.join(here, "..", "assets", name + ".svg"), os.path.join(here, name + ".svg")] + \
        [os.path.join(d, "icons", "hicolor", "scalable", "apps", name + ".svg") for d in dirs]


TRAY_SIZES = (16, 22, 24, 32, 48, 64)


def tray_icon_files(name, program):
    """The tray mark's own file, found without the icon theme."""
    return [p for p in icon_files(name, program) if os.path.isfile(p)]


def tray_icon_name(text_lightness):
    """The mark is chosen by the panel's brightness; the window text colour is the hint: light text means a dark
    panel, which needs the light mark."""
    return DESKTOP_ID + ("-tray-light" if text_lightness >= 128 else "-tray-dark")


# ---- "Start in the tray at login" -------------------------------------------------------------------

def autostart_path():
    cfg = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(cfg, "autostart", DESKTOP_ID + ".desktop")


def disabled_entry(lines):
    return any(l.strip().lower() in ("x-gnome-autostart-enabled=false", "hidden=true") for l in lines)


def autostart_state(ui=None):
    """"on" (our file), "off" (none) or "foreign" (a file that is not ours: never touched). In a Flatpak the Background
    portal owns the file, which the sandbox cannot see: ui is the window's remembered setting."""
    if ui is not None:
        return "on" if ui.get("autostart") else "off"
    p = autostart_path()
    if not os.path.lexists(p):
        return "off"
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            text = f.read()
        if MARK not in text or os.path.islink(p):
            return "foreign"
        # the user (or the desktop's own settings) turned our entry off by editing it: that is "off", and it stays so
        return "off" if disabled_entry(text.splitlines()) else "on"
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
    if os.path.realpath(script).startswith("/usr/libexec/norn/") and os.path.isfile("/usr/bin/norn"):
        return ["/usr/bin/norn"]                                # the .deb
    return ["/usr/bin/python3", os.path.realpath(script)]


AUTOSTART_LINES = ("StartupNotify=false", "X-GNOME-Autostart-enabled=true", "X-KDE-autostart-after=panel")


def autostart_text(script):
    """KDE starts the entry after its panel exists (X-KDE-autostart-after=panel); other desktops rely on the wait for a tray
    in the window itself."""
    return ("[Desktop Entry]\nType=Application\nName=Norn\nComment=Norn in the tray\nExec=%s --tray\n"
            "Icon=%s\nTerminal=false\nStartupNotify=false\nX-GNOME-Autostart-enabled=true\nX-KDE-autostart-after=panel\n# %s\n"
            % (" ".join(quote_arg(a) for a in launcher_command(script)), DESKTOP_ID, MARK))


def refresh_autostart(script):
    """An entry of ours written by an older version (without the AUTOSTART_LINES) is rewritten; anything else, a foreign
    file included, is left alone. Returns True when it rewrote the file."""
    p = autostart_path()
    if autostart_state() != "on":
        return False
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            have = f.read().splitlines()
    except OSError:
        return False
    if disabled_entry(have) or all(l in have for l in AUTOSTART_LINES):
        return False
    return set_autostart(True, script) == ""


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
        text = autostart_text(script)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        f, tmp = gp.temp_writer(p)
        try:
            with f:
                f.write(text)
            os.replace(tmp, p)
        except BaseException:
            gp.drop(tmp)
            raise
        return ""
    except OSError as e:
        return "Could not change the autostart entry: %s" % e
