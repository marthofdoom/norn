"""Reader of Proton's frame-time interface (version 1, described in Proton's docs/FRAMETIME.md): each Wine process that presents frames
publishes a ring of records in a file named after its PID, in a directory that a reader creates. Making the directory
switches publishing on, removing it switches it off. Files are only ever opened for reading (a reader that truncated
one would crash the game) and are read with pread, never mapped, so a short file cannot raise SIGBUS. Nothing is read
from a game's memory or environment; the only thing looked at in /proc is a writer's stat line."""
# norn-managed-file
import os
import re
import stat
import struct
import time

MAGIC = b"PROTONFT"
VERSION = 1
CLOCK_ID = 1                            # CLOCK_MONOTONIC
# magic, version, header_size, record_size, capacity, clock_id, pid, start_time_ns, game_id, head
HEADER = struct.Struct("<8s6IQQI")
HEAD_AT = 48
RECORD = struct.Struct("<QIII")         # time_ns, duration_ns, surface, flags; the rest of a record is reserved
MIN_RECORD = 32
MAX_FILE = 16 << 20                     # a ring larger than this is refused
MAX_NAMES = 512
NAME_RE = re.compile(r"([0-9]{1,10})|\.([0-9]{1,10})\.tmp")
SLACK_NS = 100 * 10 ** 6                # a process start is only known to the clock tick
WRAP = 0xFFFFFFFF


def default_dir():
    """Where the writers look, or None when PROTON_FRAMETIME_DIR switches the interface off."""
    d = os.environ.get("PROTON_FRAMETIME_DIR")
    if d is None:
        return "/dev/shm/proton-frametime-%d" % os.getuid()
    return d if os.path.isabs(d) else None


def process_start(pid, proc="/proc"):
    """The start time of a living process in nanoseconds since boot (sleep included), 0 when it cannot be told and None
    when there is no such process."""
    try:
        with open("%s/%d/stat" % (proc, pid), "rb") as f:
            raw = f.read()
        rest = raw[raw.rindex(b")") + 2:].split()
        if rest[0] in (b"Z", b"X"):
            return None
        return int(rest[19]) * 10 ** 9 // os.sysconf("SC_CLK_TCK")
    except (FileNotFoundError, ProcessLookupError):
        return None
    except (OSError, ValueError, IndexError):
        return 0


def reused(started, created_ns):
    """Whether the process with this PID started after the file was made (the file's clock stops in sleep, the
    process's does not). Time asleep before the process started is not known, so all of it is allowed for."""
    asleep = max(0, time.clock_gettime_ns(time.CLOCK_BOOTTIME) - time.monotonic_ns())
    return started - asleep > created_ns + SLACK_NS


def header(fd, size, pid):
    """The header of a ring file as a dict, or None for anything this reader does not accept."""
    raw = os.pread(fd, HEADER.size, 0)
    if len(raw) != HEADER.size:
        return None
    magic, version, hsize, rsize, capacity, clock, wpid, created, _game, head = HEADER.unpack(raw)
    if magic != MAGIC or version != VERSION or clock != CLOCK_ID or wpid != pid:
        return None
    if not (HEADER.size <= hsize <= 65536 and MIN_RECORD <= rsize <= 4096 and 2 <= capacity <= 1 << 20
            and not capacity & (capacity - 1)):
        return None
    if hsize + capacity * rsize > min(size, MAX_FILE):
        return None
    return {"header_size": hsize, "record_size": rsize, "capacity": capacity, "created": created, "head": head}


class Ring:
    """How far one file has been read."""

    def __init__(self, ident, head, capacity):
        self.ident = ident
        # what is already there when the file is first seen, without the slot that may be being written
        self.next = head - capacity + 1 if head >= capacity else 0


def records(fd, h, ring):
    """([(time_ns, surface, flags)] new since the last call, the number of records overwritten before they were read)."""
    head, cap, size, lost = h["head"], h["capacity"], h["record_size"], 0
    count = (head - ring.next) & WRAP
    if count > cap:
        lost, count = count - cap, cap
    first = (head - count) & WRAP
    data, at = [], first & (cap - 1)
    for start, n in ((at, min(count, cap - at)), (0, count - min(count, cap - at))):
        if n:
            data.append(os.pread(fd, n * size, h["header_size"] + start * size))
    data = b"".join(data)
    again = os.pread(fd, 4, HEAD_AT)
    if len(data) != count * size or len(again) != 4:
        return [], 0                    # shortened under us: try again next time
    now_head = int.from_bytes(again, "little")
    ring.next = head
    latest, out = time.monotonic_ns() + 10 ** 9, []
    for k in range(count):
        if (now_head - first - k) & WRAP >= cap:        # overwritten while it was copied
            lost += 1
            continue
        t, _duration, surface, flags = RECORD.unpack_from(data, k * size)
        if 0 < t <= latest:
            out.append((t, surface, flags))
    return out, lost


class Reader:
    """The directory and the files in it. Nothing here blocks, and no error of a file or of the directory is raised."""

    def __init__(self, directory=None, proc="/proc"):
        self.dir = directory or default_dir()
        self.proc = proc
        self.rings = {}                 # pid -> Ring

    def open_dir(self):
        """A descriptor of the directory if it is ours (a real directory, owned by us, writable by nobody else)."""
        if not self.dir:
            return None
        try:
            fd = os.open(self.dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return None
        st = os.fstat(fd)
        if st.st_uid != os.getuid() or st.st_mode & 0o022:
            os.close(fd)
            return None
        return fd

    def create(self):
        """Switch publishing on. True when the directory is there and ours."""
        if not self.dir:
            return False
        try:
            os.mkdir(self.dir, 0o700)
        except FileExistsError:
            pass
        except OSError:
            return False
        fd = self.open_dir()
        if fd is None:
            return False
        os.close(fd)
        return True

    @staticmethod
    def names(fd):
        try:
            with os.scandir(fd) as it:
                return [e.name for _, e in zip(range(MAX_NAMES), it) if NAME_RE.fullmatch(e.name)]
        except OSError:
            return []

    @staticmethod
    def unlink(fd, name):
        """Remove a regular file of ours; anything else is left."""
        try:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid():
                os.unlink(name, dir_fd=fd)
        except OSError:
            pass

    def remove(self):
        """Switch publishing off: the writers' files and the directory. False when a directory of ours is still there."""
        self.rings.clear()
        fd = self.open_dir()
        if fd is None:
            return True
        try:
            for name in self.names(fd):
                self.unlink(fd, name)
        finally:
            os.close(fd)
        try:
            os.rmdir(self.dir)
        except FileNotFoundError:
            pass
        except OSError:
            return False                # holds something that is not ours, or a file made just now
        return True

    def poll(self, wanted):
        """{pid: (new records, lost records)} of the wanted PIDs. Files of dead processes, and of PIDs that now
        belong to another process, are removed."""
        out, seen = {}, set()
        fd = self.open_dir()
        if fd is None:
            self.rings.clear()
            return out
        try:
            for name in self.names(fd):
                m = NAME_RE.fullmatch(name)
                pid = int(m.group(1) or m.group(2))
                started = process_start(pid, self.proc)
                if m.group(2):          # a writer's file before it is published
                    if started is None:
                        self.unlink(fd, name)
                    continue
                try:
                    got, keep = self.read(fd, name, pid, started, pid in wanted)
                except OSError:
                    continue
                if got:
                    out[pid] = got
                if keep:
                    seen.add(pid)
                else:
                    self.unlink(fd, name)
        finally:
            os.close(fd)
        for pid in [p for p in self.rings if p not in seen]:
            del self.rings[pid]
        return out

    def read(self, dirfd, name, pid, started, wanted):
        """((records, lost) or None, whether the file stays)."""
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                return None, True
            h = header(fd, st.st_size, pid)
            if h is None:
                return None, started is not None
            if started and reused(started, h["created"]):
                return None, False
            got = None
            if wanted:
                ident = (st.st_dev, st.st_ino, h["created"])
                ring = self.rings.get(pid)
                if ring is None or ring.ident != ident:
                    ring = self.rings[pid] = Ring(ident, h["head"], h["capacity"])
                new, lost = records(fd, h, ring)
                got = (new, lost) if new or lost else None
            return got, started is not None         # a dead writer's last records were just read
        finally:
            os.close(fd)
