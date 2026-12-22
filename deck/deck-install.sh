#!/bin/bash
# norn-managed-file
# Installs Norn on a Steam Deck (SteamOS 3.9 or later), without a window. Run it as your normal user, never with sudo:
#   curl -fsSL RELEASE-URL/deck-install.sh | bash              (options after "bash -s --")
#   deck-install.sh [options]                 install or update to this script's version
#   deck-install.sh --uninstall               undo what was installed
#   deck-install.sh update                    install the newest release
#   deck-install.sh proton status [--json]    the Proton build and Steam's default
#   deck-install.sh proton install|default|undo
# Options: --yes (take the default answers), --dry-run (say what would be done, change nothing), --no-proton, --no-sd
# (all SD card options off), --version X.Y.Z. An installed copy is /var/lib/norn-app/deck-install.sh.
# Test hooks, all ignored for root: ROOT_PREFIX (prepended to /etc, /var and /usr), NORN_TTY, NORN_PROC, NORN_STOP_AT.
#
# Everything is in functions and the last line starts it, so a half downloaded script does nothing.
set -uo pipefail
PROTON_NAME="GE-Proton11-19-merismus"
NORN_VERSION="0.3.0"
MARK=norn-managed-file
REPO=marthofdoom/norn
PROTON_REPO=marthofdoom/proton-ge-custom
VAR_NEED_MB=30
HOME_NEED_MB=100
PROTON_NEED_MB=3500          # the download (about 500 MB), unpacked (about 2000 MB) and a margin
SD_KEYS="SD_READAHEAD SD_WRITE_LIMIT SD_PRELOAD"
CURL_OPTS=(--proto '=https' --retry 2 --connect-timeout 20 --speed-limit 1000 --speed-time 60)

# The part that reads the release file and writes, records and removes files. It runs as root for system files and as the
# user for the files in the home folder. The release file is only ever read from memory, after its checksum matched.
read -r -d '' ENGINE <<'PY' || true
import glob, grp, hashlib, io, os, re, subprocess, sys, tarfile

MARK = b"norn-managed-file"
APP = "/var/lib/norn-app"
CONF = "/etc/norn.conf"
ID = "io.github.marthofdoom.norn"
NAMED = ("/etc/dbus-1/system.d/", "/etc/dbus-1/system-services/", "/etc/polkit-1/actions/", "/etc/polkit-1/rules.d/")
# what is looked for when the list of installed files is gone
KNOWN = ["/etc/systemd/system/norn@.service", "/etc/systemd/system/norn-control.service",
         "/etc/dbus-1/system.d/" + ID + ".Control.conf", "/etc/dbus-1/system-services/" + ID + ".Control.service",
         "/etc/polkit-1/actions/" + ID + ".policy", "/etc/atomic-update.conf.d/norn.conf", CONF]
EXTRA = [("deck/deck-install.sh", APP + "/deck-install.sh", "755", "root")] + [
    ("src/" + m, APP + "/installer/" + m, "644", "root") for m in ("norn_proton.py", "norn_steamopts.py", "norn_common.py")]
ROOT_MODE = os.geteuid() == 0
PREFIX = "" if ROOT_MODE else os.environ.get("ROOT_PREFIX", "")
HOME = os.environ.get("HOME", "")
skipped = []


def die(text):
    print("error: " + text, file=sys.stderr)
    sys.exit(2)


def stop(point):
    if not ROOT_MODE and os.environ.get("NORN_STOP_AT") == point:
        sys.exit(99)


def allowed(dest, owner):
    if os.path.normpath(dest) != dest or "\t" in dest or "\n" in dest:
        return False
    if owner == "user":
        return dest.startswith(("~/.local/bin/norn", "~/.config/systemd/user/"))
    if dest in (CONF, "/etc/atomic-update.conf.d/norn.conf"):
        return True
    if dest in (APP + "/installed", APP + "/made-dirs") or dest.startswith(APP + "/.stage"):
        return False
    for top in NAMED:
        if dest.startswith(top):
            return "/" not in dest[len(top):] and dest[len(top):].startswith(ID)
    return dest.startswith((APP + "/", "/etc/systemd/system/norn"))


def real(dest):
    return HOME + dest[1:] if dest.startswith("~/") else PREFIX + dest


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read(path):
    if os.path.islink(path) or not os.path.isfile(path):
        return None
    with open(path, "rb") as f:
        return f.read()


def ours(path):
    data = read(path)
    return data is not None and MARK in data


def record_path(owner):
    return PREFIX + APP + "/installed" if owner == "root" else HOME + "/.local/share/norn/deck-installed"


def load_record(owner):
    """{destination: checksums, comma separated}"""
    out = {}
    try:
        with open(record_path(owner), encoding="utf-8") as f:
            for line in f:
                dest, sep, sums = line.rstrip("\n").partition("\t")
                if sep and allowed(dest, owner):
                    out[dest] = sums
    except FileNotFoundError:
        pass
    return out


def write(path, data, mode, keep=None):
    """Replace path in one step. keep: a stat result whose owner and mode the new file gets."""
    os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
    tmp = path + ".norn-new"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        if keep:
            os.fchown(f.fileno(), keep.st_uid, keep.st_gid)
            mode = keep.st_mode & 0o7777
        os.fchmod(f.fileno(), mode)
        os.fsync(f.fileno())
    os.replace(tmp, path)


def save_record(owner, rec):
    text = "".join("%s\t%s\n" % (d, rec[d]) for d in sorted(rec))
    write(record_path(owner), text.encode(), 0o644)


def made_dirs():
    try:
        with open(PREFIX + APP + "/made-dirs", encoding="utf-8") as f:
            return [d for d in f.read().splitlines() if d.startswith("/etc") and os.path.normpath(d) == d]
    except FileNotFoundError:
        return []


def make_dirs(dests):
    """Create the missing folders of system files, and record them so that uninstall removes only those."""
    missing = set()
    for dest in dests:
        d = os.path.dirname(dest)
        while not dest.startswith(APP + "/") and d != "/" and not os.path.lexists(real(d)):
            missing.add(d)
            d = os.path.dirname(d)
    if not missing:
        return
    write(PREFIX + APP + "/made-dirs", "".join(d + "\n" for d in sorted(set(made_dirs()) | missing)).encode(), 0o644)
    for d in sorted(missing, key=len):
        rules = d == "/etc/polkit-1/rules.d"          # polkit's own owner and mode for this one
        os.mkdir(real(d), 0o755)
        if rules and ROOT_MODE:
            os.chown(real(d), 0, grp.getgrnam("polkitd").gr_gid)
        os.chmod(real(d), 0o750 if rules else 0o755)


def disable_unit(dest, owner):
    """A unit that is about to be removed is disabled and stopped first."""
    top = "/etc/systemd/system/" if owner == "root" else "~/.config/systemd/user/"
    name = os.path.basename(dest)
    if os.path.dirname(dest) + "/" != top or not name.endswith((".service", ".socket", ".timer", ".path")) \
            or not ours(real(dest)):
        return
    names = [name]
    if "@." in name:                                   # a template: its enabled instances
        stem, ext = name.split("@.", 1)
        names = sorted({os.path.basename(f) for f in glob.glob(glob.escape(real(top)) + "*.wants/" + stem + "@*." + ext)})
    for n in names:
        subprocess.run(["systemctl"] + (["--user"] if owner == "user" else []) + ["disable", "--now", n], check=False)


def release(path, want):
    """{name: bytes} of the release file whose checksum is want."""
    with open(path, "rb") as f:
        data = f.read(64 << 20)
    if sha(data) != want:
        die("the checksum of the release file does not match")
    files, total = {}, 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for m in tar:
            if m.name.startswith("/") or ".." in m.name.split("/") or not (m.isfile() or m.isdir()):
                die("the release file holds an unsafe entry: %r" % m.name)
            if m.isfile():
                total += m.size
                name = os.path.normpath(m.name)
                if name in files or total > (64 << 20):
                    die("the release file holds %r twice, or is too large" % name)
                files[name] = tar.extractfile(m).read()
    return files


def entries(files, owner):
    """{destination: (bytes, mode)} for one owner; the whole list is checked first."""
    if "deck/MANIFEST" not in files:
        die("the release file has no deck/MANIFEST")
    listed = {}
    for line in files["deck/MANIFEST"].decode("utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        part = line.split("\t")
        if len(part) != 4:
            die("bad MANIFEST line: %r" % line)
        src, dest, mode, who = part
        if who not in ("root", "user") or not allowed(dest, who):
            die("MANIFEST destination not allowed: %r for %r" % (dest, who))
        if not re.fullmatch("0?[0-7]{3}", mode) or int(mode, 8) & ~0o755:
            die("MANIFEST mode not allowed: %r" % mode)
        if dest in listed:
            die("MANIFEST lists %s twice" % dest)
        listed[dest] = (src, mode, who)
    for src, dest, mode, who in EXTRA:
        listed.setdefault(dest, (src, mode, who))
    out = {}
    for dest, (src, mode, who) in listed.items():
        if src not in files or MARK not in files[src]:
            die("%s is missing from the release file or has no %s line" % (src, MARK.decode()))
        if who == owner:
            out[dest] = (files[src], int(mode, 8))
    return out


def sd_values(data):
    return dict(re.findall(r"(?m)^[ \t]*(SD_[A-Z_]+)[ \t]*=[ \t]*(on|off)[ \t\r]*$", data.decode("utf-8", "replace")))


def set_keys(data, values):
    """data with KEY=value for each of values; every other line stays."""
    text = data.decode("utf-8", "surrogateescape")
    for key, value in values.items():
        text, n = re.subn(r"(?m)^[ \t]*%s[ \t]*=[^\r\n]*" % key, "%s=%s" % (key, value), text)
        if not n:
            text += ("" if not text or text.endswith("\n") else "\n") + "%s=%s\n" % (key, value)
    return text.encode("utf-8", "surrogateescape")


def install(owner, path, want, dry):
    new = entries(release(path, want), owner)
    old = load_record(owner)
    plan, kept = {}, {}
    for dest, (data, mode) in new.items():
        p = real(dest)
        if dest == CONF and os.path.lexists(p):
            cur = read(p)
            if not (ours(p) and (cur == data or sha(cur) in old.get(dest, "").split(","))):
                print("kept your %s" % p)
                if dest in old:
                    kept[dest] = old[dest]
                continue
            data = set_keys(data, sd_values(cur))
        elif os.path.lexists(p) and not ours(p):
            print("warning: %s was not written by Norn; left alone" % p, file=sys.stderr)
            skipped.append(dest)
            continue
        plan[dest] = (data, mode)
    stale = [d for d in old if d not in new]
    if dry:
        for dest in plan:
            print("would install %s" % real(dest))
        for dest in stale:
            print("would remove %s (no longer part of Norn)" % real(dest))
        return
    both = dict(old)
    for dest, (data, _mode) in plan.items():
        s = sha(data)
        if s not in both.get(dest, "").split(","):
            both[dest] = ",".join(x for x in (both.get(dest), s) if x)
    save_record(owner, both)                  # before the files: an interrupted run can still be undone
    stop(owner + "-record")
    if owner == "root":
        make_dirs(plan)
    for dest, (data, mode) in plan.items():
        write(real(dest), data, mode)
        print("installed %s" % real(dest))
        stop(owner + "-file")
    for dest in stale:
        disable_unit(dest, owner)
        drop(dest, owner, old[dest])
    final = {d: sha(data) for d, (data, _m) in plan.items()}
    final.update(kept)
    save_record(owner, final)
    stop(owner + "-files")


def launch_options_name_norn():
    data = os.environ.get("XDG_DATA_HOME") or HOME + "/.local/share"
    flat = HOME + "/.var/app/com.valvesoftware.Steam"
    look = [data + "/norn/launch-originals.json", HOME + "/.local/share/norn/launch-originals.json"]
    for root in (HOME + "/.local/share/Steam", data + "/Steam", HOME + "/.steam/steam", flat + "/.local/share/Steam",
                 flat + "/.steam/steam"):
        for name in ("localconfig.vdf", "shortcuts.vdf"):
            look += glob.glob(glob.escape(root) + "/userdata/*/config/" + name)
    return any(b"norn-run" in (read(os.path.realpath(f)) or b"") for f in look)


def drop(dest, owner, sums):
    """Remove one file we installed."""
    p = real(dest)
    if os.path.lexists(p + ".norn-new"):
        os.unlink(p + ".norn-new")
    if not os.path.lexists(p):
        return
    if not ours(p):
        print("warning: %s was not written by Norn; left alone" % p, file=sys.stderr)
    elif dest == CONF and sha(read(p)) not in sums.split(","):
        print("kept your edited %s" % p)
    elif dest == "~/.local/bin/norn-run" and launch_options_name_norn():
        write(p, b'#!/bin/sh\n# norn-managed-file\nexec "$@"\n', 0o755)
        print("kept %s as a pass-through: some Steam launch options still name it" % p)
    else:
        os.unlink(p)
        print("removed %s" % p)
    parent = os.path.dirname(p)
    if p.endswith(".py"):
        stem = os.path.basename(p)[:-3]
        for f in glob.glob(glob.escape(parent) + "/__pycache__/" + glob.escape(stem) + ".*.pyc"):
            os.unlink(f)
    for d in (parent + "/__pycache__", parent):
        if d.startswith(PREFIX + APP + "/") or d.endswith(".d") and "/.config/systemd/user/" in d:
            try:
                os.rmdir(d)
            except OSError:
                pass


def remove(owner, dry):
    rec = load_record(owner)
    listed = bool(rec)
    if owner == "root" and not listed:
        rec = {d: "" for d in KNOWN if ours(real(d))}
    for dest, sums in rec.items():
        if dry:
            print("would remove %s" % real(dest))
        else:
            drop(dest, owner, sums)
            stop(owner + "-removed")
    if dry:
        return
    if listed:
        os.unlink(record_path(owner))
    if owner == "root":
        for d in sorted(made_dirs(), key=len, reverse=True):
            try:
                os.rmdir(real(d))                       # only if nothing is in it
            except OSError:
                pass
        if os.path.lexists(PREFIX + APP + "/made-dirs"):
            os.unlink(PREFIX + APP + "/made-dirs")


def conf(pairs):
    p = PREFIX + CONF
    values = dict(x.split("=", 1) for x in pairs)
    for k, v in values.items():
        if not re.fullmatch("SD_[A-Z_]+", k) or v not in ("on", "off"):
            die("bad setting %s=%s" % (k, v))
    if not ours(p):
        print("warning: %s is missing or was not written by Norn; SD card settings not written" % p, file=sys.stderr)
        skipped.append(CONF)
        return
    cur = read(p)
    new = set_keys(cur, values)
    if new == cur:
        return
    rec = load_record("root")
    unedited = sha(cur) in rec.get(CONF, "").split(",")
    if unedited:                              # still only our changes: uninstall may remove it
        rec[CONF] = sha(cur) + "," + sha(new)
        save_record("root", rec)
    write(p, new, 0o644, keep=os.stat(p))
    if unedited:
        rec[CONF] = sha(new)
        save_record("root", rec)
    print("set %s in %s" % (" ".join(pairs), p))


os.umask(0o022)
cmd, args = sys.argv[1], sys.argv[2:]
dry = "--dry" in args
args = [a for a in args if a != "--dry"]
if cmd == "install":
    install(args[0], args[1], args[2], dry)
elif cmd == "remove":
    remove(args[0], dry)
elif cmd == "conf":
    conf(args)
sys.exit(3 if skipped else 0)
PY

warn() { echo "warning: $*" >&2; }
note() { echo "$*"; }
die() { echo "error: $*" >&2; exit 1; }
stop_at() { [ "$EUID" != 0 ] && [ "${NORN_STOP_AT:-}" = "$1" ] && exit 99; return 0; }
engine() { python3 -I -B -c "$ENGINE" "$@"; }
usage() {
    cat <<EOF
usage: deck-install.sh [--yes] [--dry-run] [--no-proton] [--no-sd] [--version X.Y.Z] [command]
  (no command)              install Norn, or update it to version $NORN_VERSION
  --uninstall               undo what was installed
  update                    install the newest release
  proton status [--json]    the Proton build and Steam's default
  proton install|default|undo
EOF
}

# ---- the root part: these run under sudo, from the text of the running script, never from a file the user can change ----

# Reloads are enough, nothing is restarted: dbus-broker reads new files on a reload, and polkitd's SIGHUP handler reads
# every actions folder again, also one that did not exist when it started (polkit 127: on_sighup in polkitd.c calls
# polkit_backend_action_pool_reload, https://github.com/polkit-org/polkit/tree/127/src/polkitbackend).
reload_services() {
    systemctl daemon-reload || { warn "daemon-reload failed"; return 1; }
    systemctl reload dbus-broker.service 2>/dev/null || systemctl reload dbus.service || warn "could not reload dbus"
    ! systemctl is-active --quiet polkit.service || systemctl reload polkit.service || warn "could not reload polkit"
}

# root_install PACKAGE SHA256 UID [SD_KEY=on|off ...]: 0 done, 4 done with problems, anything else failed
root_install() {
    local pkg=$1 sum=$2 uid=$3 app=$RP/var/lib/norn-app stage rc=0 unit
    shift 3
    [[ $uid =~ ^[0-9]+$ ]] && [ "$uid" != 0 ] || die "bad user id"
    umask 022
    mkdir -p "$app" || die "cannot create $app"
    rm -rf "${app:?}"/.stage.??????
    stage=$(mktemp -d "$app/.stage.XXXXXX") || die "mktemp failed"
    [ -f "$pkg" ] && [ ! -L "$pkg" ] || die "the release file is not a regular file"
    head -c 67108864 <"$pkg" >"$stage/pkg.tar.gz" || die "cannot copy the release file"
    engine install root "$stage/pkg.tar.gz" "$sum" || rc=$?
    rm -rf "${stage:?}"
    [ "$rc" != 99 ] || return 99
    [ "$rc" = 0 ] || [ "$rc" = 3 ] || return 2
    if [ $# -gt 0 ]; then engine conf "$@" || rc=$?; fi
    stop_at root-conf
    reload_services || rc=1
    if grep -qs "$MARK" "$RP/etc/systemd/system/norn@.service"; then
        systemctl enable "norn@$uid.service" && systemctl restart "norn@$uid.service" || { warn "could not start norn@$uid"; rc=1; }
    else
        warn "norn@.service is not installed; not started"; rc=1
    fi
    unit=$RP/etc/systemd/system/norn-control.service
    if grep -qs "$MARK" "$unit"; then
        if grep -q '^\[Install\]' "$unit"; then
            systemctl enable norn-control.service && systemctl restart norn-control.service || { warn "could not start norn-control"; rc=1; }
        else
            systemctl stop norn-control.service                  # D-Bus starts the new one on the next call
        fi
    fi
    [ "$rc" = 0 ] || return 4
}

# Norn's files in /etc, for when the list of installed files is gone. Not /etc/norn.conf: without the list it is kept as
# yours, so it is nothing left to remove.
leftovers() {
    local f
    for f in "$RP"/etc/systemd/system/norn@.service "$RP"/etc/systemd/system/norn-control.service \
             "$RP"/etc/dbus-1/system.d/io.github.marthofdoom.norn.* "$RP"/etc/dbus-1/system-services/io.github.marthofdoom.norn.* \
             "$RP"/etc/polkit-1/actions/io.github.marthofdoom.norn.* "$RP"/etc/atomic-update.conf.d/norn.conf; do
        grep -qs "$MARK" "$f" && echo "$f"
    done
}

# root_uninstall UID
root_uninstall() {
    local uid=$1 app=$RP/var/lib/norn-app u rc=0
    [[ $uid =~ ^[0-9]+$ ]] && [ "$uid" != 0 ] || die "bad user id"
    if [ ! -f "$app/installed" ]; then
        [ -n "$(leftovers)" ] || { note "no system files of Norn are recorded"; return 0; }
        warn "the list of installed files ($app/installed) is gone; removing Norn's known files in /etc"
    fi
    for u in $( { systemctl list-units --all --plain --no-legend "norn@*.service" | grep -oE 'norn@[0-9]+\.service'
                  echo "norn@$uid.service"; } 2>/dev/null | sort -u); do
        systemctl disable --now "$u" 2>/dev/null
    done
    systemctl disable --now norn-control.service 2>/dev/null
    engine remove root || rc=$?
    reload_services || rc=1
    rm -rf "${app:?}"/.stage.??????
    rmdir "$app/installer/__pycache__" "$app/installer" "$app" 2>/dev/null
    [ ! -d "$app" ] || note "kept $app: it holds files the installer did not put there"
    return "$rc"
}

as_root() {      # as_root FUNCTION ARGS...
    local head='set -uo pipefail; RP=${ROOT_PREFIX:-}; if [ "$EUID" = 0 ]; then RP=; PATH=/usr/bin:/bin; fi; cd /'
    sudo /bin/bash -p -c "$head
$(declare -p ENGINE MARK)
$(declare -f warn note die stop_at engine reload_services root_install leftovers root_uninstall)
\"\$@\"" norn-root "$@"
}

# ---- checks ------------------------------------------------------------------------------------

free_mb() { df -Pk "$1" 2>/dev/null | awk 'NR==2 {print int($4/1024)}'; }

check_system() {
    local t id ver
    [ -r "$RP/etc/os-release" ] || die "this is not SteamOS (no /etc/os-release)"
    id=$(sed -n 's/^ID=//p' "$RP/etc/os-release" | tr -d "\"'")
    ver=$(sed -n 's/^VERSION_ID=//p' "$RP/etc/os-release" | tr -d "\"'")
    [ "$id" = steamos ] || die "this installer is for SteamOS only (this system is \"$id\")"
    [ "$(printf '%s\n' 3.9 "$ver" | sort -V | head -n1)" = 3.9 ] || die "SteamOS 3.9 or later is needed (this is $ver)"
    [ "$(uname -m)" = x86_64 ] || die "only x86_64 is supported"
    for t in python3 curl tar sha256sum sha512sum sudo systemctl mktemp df awk flock pgrep; do
        command -v "$t" >/dev/null 2>&1 || die "the program $t is missing"
    done
}

# Another Norn installation: its files at places this installer never uses.
other_installation() {
    local f
    for f in "$RP/usr/local/sbin/norn" "$RP/usr/local/libexec/norn-control" "$RP/usr/lib/systemd/system/norn@.service" \
             "$HOME/.local/lib/norn/norn-watch.py"; do
        { [ -e "$f" ] || [ -L "$f" ]; } && echo "$f"
    done
}

check_others() {
    local found
    found=$(other_installation)
    [ -n "$found" ] || return 0
    echo "error: another Norn installation is in the way:" >&2
    echo "$found" | sed 's/^/  /' >&2
    die "remove it first (install.sh uninstall, or the package). Nothing was changed."
}

check_space() {   # check_space WANT-PROTON
    local need=$HOME_NEED_MB var home
    if [ -n "$1" ] && [ ! -e "$HOME/.local/share/Steam/compatibilitytools.d/$PROTON_NAME" ]; then
        need=$((need + PROTON_NEED_MB))
    fi
    var=$(free_mb "$RP/var"); home=$(free_mb "$HOME")
    [ "${var:-0}" -ge "$VAR_NEED_MB" ] || die "not enough space in /var: $((VAR_NEED_MB - ${var:-0})) MB missing"
    [ "${home:-0}" -ge "$need" ] || die "not enough space in /home: about $need MB needed, ${home:-0} MB free, $((need - ${home:-0})) MB missing"
}

check_tty() {
    [ -z "$DRY" ] || return 0
    local tty=/dev/tty
    [ -z "${NORN_TTY:-}" ] || tty=$NORN_TTY
    if (exec 3<"$tty") 2>/dev/null; then exec 3<"$tty"; HAVE_TTY=1
    elif [ -z "$YES" ]; then die "there is no terminal to ask questions on; run this in a terminal, or add --yes. Nothing was changed."
    fi
}

check_sudo() {
    [ -z "$DRY" ] || return 0
    sudo -n true 2>/dev/null && return 0
    case $(passwd -S "$(id -un)" 2>/dev/null | awk '{print $2}') in
        NP|L) echo "Your user has no password yet, and sudo needs one. Set one with the command" >&2
              echo "    passwd" >&2
              die "then run this installer again. Nothing was changed." ;;
    esac
    [ -n "$HAVE_TTY" ] || die "sudo needs your password and there is no terminal to type it on. Nothing was changed."
}

# ---- questions and answers ----------------------------------------------------------------------

ask() {          # ask "QUESTION [Y/n]" y|n: true for yes; --yes and --dry-run take the default
    local a=
    if [ -n "$YES$DRY" ]; then
        printf '%s %s\n' "$1" "$([ "$2" = y ] && echo yes || echo no)"
    else
        printf '%s ' "$1" >&2
        read -r a <&3 || die "no answer"
    fi
    case $a in [Yy]*) return 0 ;; [Nn]*) return 1 ;; *) [ "$2" = y ] ;; esac
}

answer() { sed -n "s/^$1=//p" "$ANSWERS" 2>/dev/null | tail -n1; }      # answer KEY
save_answer() {  # save_answer KEY VALUE
    [ -z "$DRY" ] || return 0
    mkdir -p "$(dirname "$ANSWERS")" || return 1
    { grep -v "^$1=" "$ANSWERS" 2>/dev/null; echo "$1=$2"; } > "$ANSWERS.new" && mv -f "$ANSWERS.new" "$ANSWERS"
}

# ---- Steam -------------------------------------------------------------------------------------

proton_py() { python3 -I -B "$LIB/norn_proton.py" "$@" --proc "${NORN_PROC:-/proc}"; }

# Steam's state, before the module may be installed: game, steam or none.
busy() {
    local p c s=none
    for p in "${NORN_PROC:-/proc}"/[0-9]*; do
        [ -O "$p" ] || continue
        c=$(cat "$p/comm" 2>/dev/null)
        case $c in reaper) echo game; return ;; steam|steam.sh|steamwebhelper) s=steam ;; esac
    done
    echo "$s"
}

# Gaming Mode runs Steam as this user service; gamescope-session.target "upholds" it, so systemd starts it again right
# after a plain stop. It is masked until the change is made. SteamOS "repairs" Steam after three sessions in a row shorter
# than a minute, so it is stopped at most once per run and never within a minute of its start.
unit_state() { systemctl --user show -p ActiveState --value steam-launcher.service 2>/dev/null; }
gaming_mode() { case $(unit_state) in active|activating|reloading|deactivating) return 0 ;; *) return 1 ;; esac; }

unmask_steam() {
    if systemctl --user unmask --runtime steam-launcher.service; then rm -f "$MASKED"
    else warn "could not unmask Steam: run  systemctl --user unmask --runtime steam-launcher.service"; fi
}

# A run that was killed may have left Steam masked. A run at work holds a lock on the marker (process numbers get reused).
clear_leftover_mask() {
    [ -f "$MASKED" ] || return 0
    flock -n "$MASKED" true 2>/dev/null || return 0
    unmask_steam
    ! systemctl --user is-active --quiet gamescope-session.target || systemctl --user start steam-launcher.service \
        || warn "could not start Steam"
}

restart_steam() {
    local rc=0
    [ -n "$STEAM_STOPPED" ] || return 0
    trap '' INT TERM HUP PIPE                         # nothing may come between the unmask and the start
    unmask_steam
    if systemctl --user start steam-launcher.service; then note "Steam was started again"
    else
        STEAM_FAILED=1 rc=1
        warn "Steam could NOT be started again: run  systemctl --user start steam-launcher.service"
    fi
    STEAM_STOPPED=
    exec 9>&-                                         # the marker's lock
    [ -n "$CLEANING" ] || { trap 'exit 130' INT TERM HUP; trap - PIPE; }
    return "$rc"
}

wait_session_age() {
    local since age
    since=$(systemctl --user show -p ActiveEnterTimestampMonotonic --value steam-launcher.service)
    # the same clock as systemd's: /proc/uptime also counts the time the Deck slept
    age=$(python3 -I -c 'import sys, time
print(int(time.monotonic() - int(sys.argv[1]) / 1e6))' "$since" 2>/dev/null) || age=0
    [ "$age" -ge 65 ] && return 0
    note "Steam started less than a minute ago; waiting before it is stopped"
    sleep $((65 - age))
}

# Masking reloads the unit, which loses Valve's KillMode, KillSignal, ExecStop and ExecStopPost: a plain stop would send
# TERM to every Steam process. So this does what Valve's ExecStop does, TERM to the child of the service's main process,
# and stops the unit only if that was not enough. Valve's ExecStopPost (steam-short-session-tracker --track-stopped) does
# not run then. The session is over 60 s old by now, so its only lost effect is deleting the counter file: that is left.
stop_steam() {
    local main child i
    STEAM_USED=1
    mkdir -p "$(dirname "$MASKED")" && exec 9>>"$MASKED" && flock -n 9 || return 1
    main=$(systemctl --user show -p MainPID --value steam-launcher.service)      # before the mask
    STEAM_STOPPED=1                                   # before the mask: every way out undoes it
    systemctl --user mask --runtime steam-launcher.service || return 1
    stop_at steam-masked
    if [[ $main =~ ^[1-9][0-9]*$ ]] && grep -qs '/steam-launcher\.service$' "${NORN_PROC:-/proc}/$main/cgroup"; then
        child=$(pgrep -P "$main")
        env kill -TERM ${child:-$main} 2>/dev/null
        for ((i = 0; i < 60; i++)); do
            gaming_mode || return 0
            sleep 1
        done
    fi
    ! gaming_mode || systemctl --user stop steam-launcher.service
}

# with_steam_closed COMMAND...: run it while Steam is closed, stopping Steam in Gaming Mode. A running game is never stopped.
with_steam_closed() {
    local state rc=0 i a
    state=$(proton_py busy) || return 1
    if [ "$state" != game ] && gaming_mode; then
        [ -z "$STEAM_USED" ] || { warn "Steam was already stopped once; run this again in a few minutes"; return 1; }
        if [ -z "$STEAM_OK" ]; then
            ask "Steam is running in Gaming Mode. Stop it, make the change and start it again? [Y/n]" y || return 1
        fi
        wait_session_age
        [ "$(proton_py busy)" != game ] || { warn "a game is running; quit it first. It was not touched."; return 1; }
        stop_steam || { warn "could not stop Steam"; restart_steam; return 1; }
        stop_at steam-stopped
        for ((i = 0; i < 90; i++)); do                # the service may take 60 s to stop
            [ "$(proton_py busy)" = steam ] || gaming_mode || break
            sleep 1
        done
        state=$(proton_py busy)
        ! gaming_mode || state=steam
    else
        while [ "$state" = steam ]; do
            [ -n "$HAVE_TTY" ] && [ -z "$YES" ] || break
            printf 'Quit Steam completely (Steam menu, Exit), then press Enter (s skips this step): ' >&2
            read -r a <&3 || break
            [ "$a" != s ] || break
            state=$(proton_py busy)
        done
    fi
    case $state in
        none) "$@" || rc=$? ;;
        game) warn "a game is running; quit it first. It was not touched."; rc=1 ;;
        *) warn "Steam is still running; nothing was changed in its settings"; rc=1 ;;
    esac
    restart_steam
    return "$rc"
}

# ---- downloads ----------------------------------------------------------------------------------

work_dir() {
    [ -n "$WORK" ] && return 0
    local cache=${XDG_CACHE_HOME:-$HOME/.cache}
    mkdir -p "$cache" && WORK=$(mktemp -d "$cache/norn-deck.XXXXXX") || die "cannot make a temporary directory in $cache"
}

fetch() {        # fetch URL FILE [progress]
    local show=-sS
    [ -z "${3:-}" ] || show=--progress-bar
    curl -fL "$show" "${CURL_OPTS[@]}" -o "$2" "$1" || { warn "download failed: $1"; return 1; }
}

fetch_text() {   # fetch_text URL: print it
    curl -fsSL "${CURL_OPTS[@]}" "$1" || { warn "download failed: $1"; return 1; }
}

verify() {       # verify PROGRAM FILE SUMS-TEXT NAME: FILE has the checksum SUMS-TEXT lists for NAME. Prints it.
    local want got
    [ -f "$2" ] && [ ! -L "$2" ] || die "$4 is not a regular file"
    want=$(awk -v n="$4" '$2 == n || $2 == "*" n {print $1; exit}' <<<"$3")
    got=$("$1" "$2" | awk '{print $1}')
    [ -n "$want" ] && [ "$want" = "$got" ] || die "the checksum of $4 does not match; nothing was installed from it"
    echo "$got"
}

# get_release VERSION NAME: download NAME of that release and check it against the release's SHA256SUMS.
get_release() {
    local url=https://github.com/$REPO/releases/download/v$1 sums
    work_dir
    sums=$(fetch_text "$url/SHA256SUMS") || exit 1        # kept in the shell, not in a file that could be changed
    fetch "$url/$2" "$WORK/$2" || exit 1
    SUM=$(verify sha256sum "$WORK/$2" "$sums" "$2") || exit 1
}

newest_version() {
    work_dir
    fetch "https://api.github.com/repos/$REPO/releases?per_page=30" "$WORK/releases.json" || return 1
    python3 -I -c '
import json, re, sys
found = []
for r in json.load(open(sys.argv[1])):
    m = re.fullmatch(r"v(\d+\.\d+\.\d+)", r.get("tag_name", ""))
    if m and not r.get("draft") and any(a.get("name") == "norn-deck-%s.tar.gz" % m[1] for a in r.get("assets", [])):
        found.append(m[1])
if not found:
    sys.exit("no release has a Steam Deck build")
print(max(found, key=lambda v: [int(x) for x in v.split(".")]))' "$WORK/releases.json"
}

# ---- Proton -------------------------------------------------------------------------------------

proton_install() {
    local steam=$HOME/.local/share/Steam dest url pkg=$PROTON_NAME.tar.gz sums=$PROTON_NAME.sha512sum free list
    dest=$steam/compatibilitytools.d/$PROTON_NAME
    if [ -e "$dest" ] || [ -L "$dest" ]; then
        if [ -f "$dest/.$MARK" ]; then note "$PROTON_NAME is already installed"
        else note "$dest exists and was not installed by Norn; left as it is"; fi
        return 0
    fi
    url=https://github.com/$PROTON_REPO/releases/download/$PROTON_NAME
    if [ -n "$DRY" ]; then
        note "would download $url/$pkg, check it against $sums and unpack it to $dest"
        return 0
    fi
    [ -d "$steam" ] || { warn "$steam not found: start Steam once"; return 1; }
    free=$(free_mb "$HOME")
    [ "${free:-0}" -ge "$PROTON_NEED_MB" ] || { warn "not enough space for Proton: $((PROTON_NEED_MB - ${free:-0})) MB missing"; return 1; }
    work_dir
    note "downloading $PROTON_NAME"
    list=$(fetch_text "$url/$sums") && fetch "$url/$pkg" "$WORK/$pkg" progress || return 1
    (verify sha512sum "$WORK/$pkg" "$list" "$pkg") >/dev/null || return 1
    rm -rf "${steam:?}"/.norn-proton.??????                  # left by an interrupted run
    PROTON_TMP=$(mktemp -d "$steam/.norn-proton.XXXXXX") || { warn "mktemp failed"; return 1; }
    # Proton has links inside; none may be written through or point a hard link outside its folder
    python3 -I -c '
import sys, tarfile
top, links, members = sys.argv[2], set(), []
def bad(name):
    parts = [p for p in name.split("/") if p not in ("", ".")]
    return not parts or name.startswith("/") or ".." in parts or parts[0] != top, "/".join(parts)
with tarfile.open(sys.argv[1], "r:gz") as tar:
    for m in tar:
        wrong, name = bad(m.name)
        if wrong or not (m.isfile() or m.isdir() or m.issym() or m.islnk()):
            sys.exit("unsafe entry: %r" % m.name)
        if m.islnk():
            wrong, target = bad(m.linkname)
            if wrong:
                sys.exit("unsafe link: %r" % m.name)
            members.append(target)
        if m.issym():
            links.add(name)
        members.append(name)
for name in members:
    parts = name.split("/")
    if any("/".join(parts[:i]) in links for i in range(1, len(parts))):
        sys.exit("entry inside a link: %r" % name)' "$WORK/$pkg" "$PROTON_NAME" || { warn "$pkg was not unpacked"; return 1; }
    tar -xzf "$WORK/$pkg" -C "$PROTON_TMP" || { warn "could not unpack $pkg"; return 1; }
    [ -f "$PROTON_TMP/$PROTON_NAME/compatibilitytool.vdf" ] || { warn "$pkg is not a Proton build"; return 1; }
    echo "$MARK" > "$PROTON_TMP/$PROTON_NAME/.$MARK" || return 1
    stop_at proton-unpacked
    mkdir -p "$steam/compatibilitytools.d" && mv -T "$PROTON_TMP/$PROTON_NAME" "$dest" || { warn "could not move Proton into place"; return 1; }
    rm -rf "${PROTON_TMP:?}"; PROTON_TMP=
    note "installed $dest"
    note "Steam sees it after its next start."
}

set_default() {
    proton_py set --name "$PROTON_NAME" && save_answer proton "yes $PROTON_NAME"
}
undo_default() {
    proton_py undo && save_answer proton "no $PROTON_NAME"
}

# Remove the Proton builds we unpacked that no setting names any more, except the one called $1.
prune_builds() {
    local d name
    for d in "$HOME/.local/share/Steam/compatibilitytools.d"/*/; do
        d=${d%/}; name=${d##*/}
        [ "$name" != "${1:-}" ] && [ -f "$d/.$MARK" ] && [ ! -L "$d" ] || continue
        if proton_py used --name "$name"; then note "kept $d: a Steam setting still uses it"
        else rm -rf "${d:?}" && note "removed $d"; fi
    done
}
set_newer_default() { set_default && prune_builds "$PROTON_NAME"; }
remove_proton() { proton_py undo && prune_builds; }

# Is there anything of ours about Proton to undo?
have_our_proton() {
    [ -f "$HOME/.local/share/norn/proton-default.json" ] && return 0
    compgen -G "$HOME/.local/share/Steam/compatibilitytools.d/*/.$MARK" >/dev/null
}

proton_command() {
    case $1 in
        status)
            [ -f "$LIB/norn_proton.py" ] || die "Norn is not installed"
            proton_py status --name "$PROTON_NAME" ${JSON:+--json} ;;
        install) check_system; proton_install ;;
        default|undo)
            check_system; check_tty
            [ -f "$LIB/norn_proton.py" ] || die "Norn is not installed"
            if [ -n "$DRY" ]; then note "would $1 Steam's default Proton, with Steam closed"; return 0; fi
            local rc=0
            if [ "$1" = default ]; then with_steam_closed set_default; else with_steam_closed undo_default; fi || rc=1
            [ -z "$STEAM_FAILED" ] || rc=1
            return "$rc" ;;
    esac
}

# ---- install and uninstall ----------------------------------------------------------------------

do_install() {
    local q a key prev new=() settings=() make_default= asked_default= want_proton= skipped_default= rc=0 state=
    check_system
    prev=$(answer proton)
    [ -z "$UPDATE" ] || [ "$prev" != skip ] || NO_PROTON=1
    check_others
    check_tty
    check_sudo

    # every question before the first change
    if [ -z "$NO_PROTON" ]; then
        case $prev in
            "yes "*)
                want_proton=1
                # a newer build: follow it only while the default is still the one Norn set
                if [ "$prev" != "yes $PROTON_NAME" ] && [ -f "$LIB/norn_proton.py" ]; then
                    case $(proton_py status --name "$PROTON_NAME" --json) in *'"set_by_norn": true'*) make_default=update ;; esac
                fi ;;
            "no "*) ;;
            *) asked_default=1
               if ask "Make $PROTON_NAME Steam's default Proton? Recommended for most games (about 500 MB download). [Y/n]" y
               then want_proton=1; make_default=ask; fi ;;
        esac
    fi
    for key in $SD_KEYS; do
        a=$(answer "$key")
        if [ -n "$NO_SD" ]; then a=off
        elif [ -n "$a" ]; then
            [ -e "$RP/etc/norn.conf" ] || settings+=("$key=$a")         # the file is gone: put the answer back
            continue
        else
            case $key in
                SD_READAHEAD) q="Read further ahead on the SD card, for faster loading? [Y/n]"; a=y ;;
                SD_WRITE_LIMIT) q="Limit unsaved data on the SD card, so downloads cause less stutter? [Y/n]"; a=y ;;
                SD_PRELOAD) q="Preload SD card games into spare memory? Experimental. [y/N]"; a=n ;;
            esac
            if ask "$q" "$a"; then a=on; else a=off; fi
        fi
        settings+=("$key=$a"); new+=("$key=$a")
    done
    check_space "$want_proton"
    # Desktop Mode: Steam has to be quit for the default. Ask now; the check before the change is only a fallback.
    if [ -n "$make_default" ] && [ -z "$YES$DRY" ] && ! gaming_mode; then
        while [ "$(busy)" = steam ]; do
            printf 'Quit Steam completely (Steam menu, Exit), then press Enter (s leaves the default Proton as it is): ' >&2
            read -r a <&3 || die "no answer; nothing was changed"
            [ "$a" != s ] || { make_default=; skipped_default=1; break; }
        done
    fi

    echo
    echo "This will:"
    echo "  - install Norn $VERSION (system files in /var/lib/norn-app and /etc, with sudo; your files in ~/.local and ~/.config)"
    if [ -n "$NO_PROTON" ]; then echo "  - leave Proton alone"
    elif [ -z "$want_proton" ]; then echo "  - not download Proton or change Steam's default (later: norn proton install)"
    else
        echo "  - download and install $PROTON_NAME, if it is not there yet"
        [ -z "$make_default" ] || echo "  - make it Steam's default Proton"
        if [ -n "$make_default" ] && gaming_mode; then
            echo "    (Steam is stopped and started again for this; the screen goes blank for a moment)"; STEAM_OK=1
        fi
    fi
    if [ ${#settings[@]} -gt 0 ]; then echo "  - SD card settings: ${settings[*]}"; else echo "  - keep your SD card settings"; fi
    ask "Install now? [Y/n]" y || die "nothing was changed"

    get_release "$VERSION" "norn-deck-$VERSION.tar.gz"
    stop_at downloaded
    local pkg=$WORK/norn-deck-$VERSION.tar.gz
    if [ -n "$DRY" ]; then
        note "would run with sudo:"
        engine install root "$pkg" "$SUM" --dry
        note "would set ${settings[*]:-no SD card settings} in /etc/norn.conf"
        note "would reload systemd and dbus, then enable and start norn@$(id -u) (and norn-control if it is an enabled unit)"
        note "would, as you:"
        engine install user "$pkg" "$SUM" --dry
        note "would enable and start your norn-watch.service"
        [ -z "$want_proton" ] || proton_install
        [ -z "$make_default" ] || note "would make $PROTON_NAME Steam's default Proton (Steam closed; config.vdf backed up)"
        note "Dry run: nothing was changed."
        return 0
    fi

    note "The next step uses sudo: it installs Norn's system files and starts its service."
    as_root root_install "$pkg" "$SUM" "$(id -u)" ${settings[@]+"${settings[@]}"}
    state=$?
    [ "$state" != 99 ] || exit 99
    [ "$state" = 0 ] || [ "$state" = 4 ] || die "the system part failed; running the installer again is safe"
    [ "$state" = 0 ] || rc=1
    if [ "$state" = 0 ]; then
        for a in ${new[@]+"${new[@]}"}; do save_answer "${a%%=*}" "${a#*=}"; done
    fi
    stop_at root-done

    engine install user "$pkg" "$SUM" || rc=1
    stop_at user-done
    systemctl --user daemon-reload || { warn "daemon-reload failed"; rc=1; }
    if grep -qs "$MARK" "$HOME/.config/systemd/user/norn-watch.service"; then
        systemctl --user enable norn-watch.service \
            && systemctl --user restart norn-watch.service || { warn "could not start norn-watch"; rc=1; }
    fi

    if [ -n "$NO_PROTON" ]; then
        save_answer proton skip
    elif [ -z "$want_proton" ]; then
        [ -z "$asked_default" ] || save_answer proton "no $PROTON_NAME"
    elif ! proton_install; then
        rc=1
    else
        if [ -n "$make_default" ]; then
            case $(proton_py status --name "$PROTON_NAME" --json) in
                *'"is_default": true'*) save_answer proton "yes $PROTON_NAME"; make_default= ;;
            esac
        fi
        a=set_default
        [ "$make_default" != update ] || a=set_newer_default
        if [ -n "$make_default" ] && ! with_steam_closed "$a"; then rc=1; skipped_default=1; fi
        [ -z "$skipped_default" ] || warn "the default Proton was not set; later: $RP/var/lib/norn-app/deck-install.sh proton default"
    fi
    [ -z "$STEAM_FAILED" ] || rc=1
    [ ! -f "$LIB/norn_proton.py" ] || proton_py own 2>/dev/null      # only lists; a game's setting is never changed
    if [ "$rc" = 0 ]; then note "Norn $VERSION is installed."
    else warn "finished with problems (see above); running the installer again is safe"; fi
    return "$rc"
}

do_uninstall() {
    local rc=0 app=$RP/var/lib/norn-app builds
    check_system
    check_tty
    check_sudo
    builds=$(compgen -G "$HOME/.local/share/Steam/compatibilitytools.d/*/.$MARK" | sed 's|/[^/]*$||')
    if [ -n "$builds" ] && { [ -n "$NO_PROTON" ] || [ ! -f "$LIB/norn_proton.py" ]; }; then
        if [ -n "$NO_PROTON" ]; then note "Proton stays (--no-proton):"
        else warn "the part that undoes the Proton setup is gone, so Proton stays:"; fi
        echo "$builds" | sed 's/^/  /'
        note "To remove it: in Steam pick another default (Settings, Compatibility), then delete the folder."
    fi
    if [ -z "$NO_PROTON" ] && [ -f "$LIB/norn_proton.py" ] && have_our_proton; then
        if [ -n "$DRY" ]; then
            note "would put Steam's previous default Proton back (if the setting is still Norn's) and remove unused builds Norn installed"
        else
            with_steam_closed remove_proton || die "Proton could not be undone, so nothing was removed (--no-proton leaves it)"
        fi
    fi
    if [ -n "$DRY" ]; then
        note "would stop and disable Norn's services, then remove:"
        engine remove user --dry
        engine remove root --dry
        note "Dry run: nothing was changed."
        return 0
    fi
    if grep -qs "$MARK" "$HOME/.config/systemd/user/norn-watch.service"; then
        systemctl --user disable --now norn-watch.service 2>/dev/null
    fi
    engine remove user || rc=1
    systemctl --user daemon-reload || rc=1
    stop_at user-removed-all
    if [ -f "$app/installed" ] || { [ -z "$(other_installation)" ] && [ -n "$(leftovers)" ]; }; then
        note "The next step uses sudo: it stops Norn's service and removes its system files."
        as_root root_uninstall "$(id -u)" || rc=1
    fi
    [ -z "$STEAM_FAILED" ] || rc=1
    [ "$rc" != 0 ] || rm -f "$ANSWERS"
    note "Your own settings were kept: ~/.config/norn (companion list), ~/.local/share/norn (backups and records),"
    note "and /etc/norn.conf if you had edited it."
    return "$rc"
}

do_update() {
    local target=$VERSION flags=()
    check_system
    if [ -z "$target" ]; then work_dir; target=$(newest_version) || die "could not find the newest release"; fi
    if [ "$target" = "$NORN_VERSION" ] || [ -n "${NORN_UPDATE_CHILD:-}" ]; then
        VERSION=$target; UPDATE=1; do_install; return
    fi
    [ -z "$YES" ] || flags+=(--yes)
    [ -z "$DRY" ] || flags+=(--dry-run)
    [ -z "$NO_PROTON" ] || flags+=(--no-proton)
    [ -z "$NO_SD" ] || flags+=(--no-sd)
    # the script is run from the very text that was checked, never from a file
    local url=https://github.com/$REPO/releases/download/v$target sums text want got
    sums=$(fetch_text "$url/SHA256SUMS") || exit 1
    text=$(fetch_text "$url/deck-install.sh" && echo .) || exit 1       # the dot keeps the last newlines
    text=${text%.}
    want=$(awk '$2 == "deck-install.sh" || $2 == "*deck-install.sh" {print $1; exit}' <<<"$sums")
    got=$(printf '%s' "$text" | sha256sum | awk '{print $1}')
    [ -n "$want" ] && [ "$want" = "$got" ] || die "the checksum of deck-install.sh does not match; nothing was run"
    NORN_UPDATE_CHILD=1 bash -c "$text" deck-install.sh update --version "$target" ${flags[@]+"${flags[@]}"}
}

cleanup() {
    trap '' INT TERM HUP PIPE
    CLEANING=1
    restart_steam
    [ -z "$PROTON_TMP" ] || rm -rf "${PROTON_TMP:?}"
    [ -z "$WORK" ] || rm -rf "${WORK:?}"
}

main() {
    local cmd= sub= uninstall=
    YES= DRY= NO_PROTON= NO_SD= JSON= VERSION= UPDATE= WORK= PROTON_TMP= HAVE_TTY= SUM=
    STEAM_STOPPED= STEAM_USED= STEAM_FAILED= STEAM_OK= CLEANING=
    while [ $# -gt 0 ]; do
        case $1 in
            --yes) YES=1 ;;
            --dry-run) DRY=1 ;;
            --no-proton) NO_PROTON=1 ;;
            --no-sd) NO_SD=1 ;;
            --uninstall) uninstall=1 ;;
            --json) JSON=1 ;;
            --version) [ $# -gt 1 ] || die "--version needs a number"; VERSION=$2; shift ;;
            -h|--help) usage; return 0 ;;
            update) [ -z "$cmd" ] || die "one command at a time"; cmd=update ;;
            proton) [ -z "$cmd" ] && [ $# -gt 1 ] || die "use: proton status|install|default|undo"
                    cmd=proton; sub=$2; shift
                    case $sub in status|install|default|undo) ;; *) die "use: proton status|install|default|undo" ;; esac ;;
            *) usage >&2; die "unknown argument: $1" ;;
        esac
        shift
    done
    [ -z "$VERSION" ] || [[ $VERSION =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "not a version: $VERSION"
    [ -z "$uninstall" ] || [ -z "$cmd" ] || die "--uninstall takes no command"
    [ "$EUID" != 0 ] || die "run this as your normal user, without sudo; it asks for sudo itself when it needs it"
    : "${HOME:?}"
    RP=${ROOT_PREFIX:-}
    LIB=$RP/var/lib/norn-app/installer
    ANSWERS=$HOME/.local/share/norn/deck-answers
    trap cleanup EXIT
    trap 'exit 130' INT TERM HUP
    exec </dev/null                    # nothing may eat the script when it comes through a pipe
    MASKED=$HOME/.local/share/norn/deck-steam-masked
    [ -n "$DRY" ] || clear_leftover_mask
    if [ -n "$uninstall" ]; then do_uninstall
    elif [ "$cmd" = proton ]; then proton_command "$sub"
    elif [ "$cmd" = update ]; then do_update
    else VERSION=${VERSION:-$NORN_VERSION}; do_install
    fi
}

{ main "$@"; exit; }
