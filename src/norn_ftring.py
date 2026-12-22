"""Reader of Proton's frame-time interface (version 1, described in Proton's docs/FRAMETIME.md): each Wine process that presents frames
publishes a ring of records in a file named after its PID, in a directory that a reader creates. Making the directory
switches publishing on, removing it switches it off. Files are only ever opened for reading (a reader that truncated
one would crash the game) and are read with pread, never mapped, so a short file cannot raise SIGBUS. Nothing is read
from a game's memory or environment; the only thing looked at in /proc is a writer's stat line. There can be several
readers: a file is removed only when its process is gone and it has had no new record for a while, and the folder only
by the reader that made it."""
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
MAX_FILE = 1 << 20                      # a ring larger than this is refused
MAX_NAMES = 512
NAME_RE = re.compile(r"([0-9]{1,10})|\.([0-9]{1,10})\.tmp")
SLACK_NS = 100 * 10 ** 6                # a process start is only known to the clock tick
WRAP = 0xFFFFFFFF
FAILED = 0x100                          # flags: the present call failed, so it is no frame
QUIET_S = 10                            # a file of a process that is gone stays until it has had no record this long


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
        # "Z" with more than one thread: only the first thread has ended, the others still present
        if rest[0] == b"X" or rest[0] == b"Z" and int(rest[17]) <= 1:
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


def has_magic(fd):
    return os.pread(fd, len(MAGIC), 0) == MAGIC


def newest_ns(fd, h):
    """The time of the newest record, or of the file's creation when it has none."""
    at = h["header_size"] + ((h["head"] - 1) & (h["capacity"] - 1)) * h["record_size"]
    return int.from_bytes(os.pread(fd, 8, at), "little") or h["created"]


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
        if 0 < t <= latest and not flags & FAILED:
            out.append((t, surface, flags))
    return out, lost


class Reader:
    """The directory and the files in it. Nothing here blocks, and no error of a file or of the directory is raised."""

    def __init__(self, directory=None, proc="/proc", marker=None):
        self.dir = directory or default_dir()
        self.proc = proc
        self.marker = marker            # a file that notes which folder we made; without one none is ever removed
        self.rings = {}                 # pid -> Ring
        self.renewed = set()            # PIDs whose file the last poll began to read: new, or another than before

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
        made = False
        try:
            os.mkdir(self.dir, 0o700)
            made = True
        except FileExistsError:
            pass                        # ours from before, or another reader's: used either way
        except OSError:
            return False
        fd = self.open_dir()
        if fd is None:
            return False
        try:
            if made and self.marker:
                os.makedirs(os.path.dirname(self.marker), mode=0o700, exist_ok=True)
                with open(self.marker, "w") as f:
                    f.write(self.folder_id(fd))
        except OSError:
            pass                        # not noted: the folder will be left when switching off
        finally:
            os.close(fd)
        return True

    @staticmethod
    def folder_id(fd):
        """What tells one folder from another of the same name, also after a restart of the machine."""
        with open("/proc/sys/kernel/random/boot_id") as f:
            boot = f.read().strip()
        st = os.fstat(fd)
        return "%s %d %d" % (boot, st.st_dev, st.st_ino)

    def made_by_us(self, fd):
        try:
            with open(self.marker) as f:
                return f.read() == self.folder_id(fd)
        except (OSError, TypeError):
            return False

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

    @staticmethod
    def published(fd, name):
        """Whether the file of this published name is a ring: anything else of that name is not ours to remove."""
        try:
            f = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except OSError:
            return False
        try:
            return stat.S_ISREG(os.fstat(f).st_mode) and has_magic(f)
        except OSError:
            return False
        finally:
            os.close(f)

    def remove(self):
        """Switch publishing off, if the folder is one we made: the writers' files and the directory. False when a
        directory we made is still there. Another reader's is left with all it holds."""
        self.rings.clear()
        fd = self.open_dir()
        if fd is None:
            return True
        try:
            if not self.made_by_us(fd):
                return True
            for name in self.names(fd):
                if name.startswith(".") or self.published(fd, name):
                    self.unlink(fd, name)
        finally:
            os.close(fd)
        try:
            os.rmdir(self.dir)
        except FileNotFoundError:
            pass
        except OSError:
            return False                # holds something that is not ours, or a file made just now
        try:
            os.unlink(self.marker)
        except OSError:
            pass
        return True

    def poll(self, wanted):
        """{pid: (new records, lost records)} of the wanted PIDs. Files of processes that are gone, or whose PID now
        belongs to another process, are removed once they have been quiet for QUIET_S."""
        out, seen = {}, set()
        self.renewed.clear()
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
                    if started is None and self.quiet_since(fd, name) > QUIET_S:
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

    @staticmethod
    def quiet_since(dirfd, name):
        """Seconds since the file was last written through the file system, 0 when that cannot be told."""
        try:
            return time.time() - os.stat(name, dir_fd=dirfd, follow_symlinks=False).st_mtime
        except OSError:
            return 0

    def read(self, dirfd, name, pid, started, wanted):
        """((records, lost) or None, whether the file stays)."""
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or not has_magic(fd):
                return None, True
            h = header(fd, st.st_size, pid)
            if h is None:               # another version, say: nothing to read its records' times from
                return None, started is not None or time.time() - st.st_mtime <= QUIET_S
            gone = started is None
            other = bool(started) and reused(started, h["created"])      # the writer is gone, its PID taken again
            got = None
            if wanted and not other:
                ident = (st.st_dev, st.st_ino, h["created"])
                ring = self.rings.get(pid)
                if ring is None or ring.ident != ident:
                    ring = self.rings[pid] = Ring(ident, h["head"], h["capacity"])
                    self.renewed.add(pid)
                new, lost = records(fd, h, ring)
                got = (new, lost) if new or lost else None
            stays = not (gone or other) or time.monotonic_ns() - newest_ns(fd, h) <= QUIET_S * 10 ** 9
            return got, stays
        finally:
            os.close(fd)
