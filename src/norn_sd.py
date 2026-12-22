"""SD cards as a user sees them: which card is there, which paths are on it, its free space and error signs. Read
only, no root, no serial number or card identity is read. No Qt.

Test hooks: NORN_SYS (default /sys), NORN_MOUNTS (default /proc/self/mounts)."""
# norn-managed-file
import os
import re
import shutil

DISK_RE = re.compile(r"(mmcblk[0-9]+)(p[0-9]+)?")


def _sys():
    return os.environ.get("NORN_SYS") or "/sys"


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except (OSError, ValueError):
        return None


def mounts():
    """[(source, mount point, options)] of /proc/self/mounts."""
    def unescape(s):
        return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)
    out = []
    try:
        with open(os.environ.get("NORN_MOUNTS") or "/proc/self/mounts", encoding="utf-8", errors="replace") as f:
            for line in f:
                t = line.split()
                if len(t) >= 4:
                    out.append((unescape(t[0]), unescape(t[1]), t[3].split(",")))
    except OSError:
        pass
    return out


def cards():
    """Names (mmcblkN) of the SD cards present: device/type exactly "SD", so never eMMC or NVMe."""
    try:
        names = sorted(os.listdir(_sys() + "/block"))
    except OSError:
        return []
    return [n for n in names if re.fullmatch(r"mmcblk[0-9]+", n) and _read("%s/block/%s/device/type" % (_sys(), n)) == "SD"]


def mount_of(path, table=None):
    """The (source, mount point, options) that holds path, or None."""
    real = os.path.realpath(path)
    best = None
    for m in mounts() if table is None else table:
        if (real == m[1] or real.startswith(m[1].rstrip("/") + "/")) and (best is None or len(m[1]) >= len(best[1])):
            best = m
    return best


def card_of_source(source, present):
    m = DISK_RE.fullmatch(os.path.basename(source)) if source.startswith("/dev/") else None
    return m.group(1) if m and m.group(1) in present else None


def location(path, present=None, table=None):
    """"card", "internal" or "unknown"."""
    m = mount_of(path, table)
    if m is None or not m[0].startswith("/dev/"):
        return "unknown"
    return "card" if card_of_source(m[0], cards() if present is None else present) else "internal"


def space(path):
    """(free, total) bytes of the file system holding path, or None."""
    try:
        u = shutil.disk_usage(path)
    except OSError:
        return None
    return u.free, u.total


def card_mounts():
    """[(card name, source, mount point, options)] of the mounted SD card file systems."""
    present = cards()
    out = []
    for source, point, options in mounts():
        card = card_of_source(source, present)
        if card:
            out.append((card, source, point, options))
    return out


def ext4_errors(source):
    """The error count the file system keeps (/sys/fs/ext4/<device>/errors_count), or None."""
    v = _read("%s/fs/ext4/%s/errors_count" % (_sys(), os.path.basename(source)))
    return int(v) if v and v.isdigit() else None


def bus_mode(card):
    """What the kernel's debugfs says about the card's bus, or None: it is readable by root only on most systems."""
    host = re.search(r"/(mmc[0-9]+)/", os.path.realpath("%s/block/%s/device" % (_sys(), card)) + "/")
    text = _read("%s/kernel/debug/%s/ios" % (_sys(), host.group(1))) if host else None
    if not text:
        return None
    got = dict(line.split(":", 1) for line in text.splitlines() if ":" in line)
    parts = [got[k].strip() for k in ("timing spec", "actual clock", "clock") if k in got]
    return ", ".join(parts[:2]) or None
