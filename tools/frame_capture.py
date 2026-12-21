# norn-managed-file
"""EXPERIMENTAL, development only. Records, for frame-analyze.py, what the kernel reports about a running Steam game (see frame-capture.sh).

It makes one tracefs instance of its own (instances/norn-capture), filtered to the game's threads, with the GPU job
events and a few graphics ioctls, copies its pipe to a file for the given time and removes the instance again, also
on Ctrl+C. Thread names are not written. From a Wine log only the frame counter lines are copied, with the time they
appeared. Nothing is loaded into or attached to the game."""
import argparse
import os
import re
import signal
import stat
import sys
import time

sys.path.append(os.path.dirname(os.path.realpath(__file__)))
from _load import load

nf = load("frame_kernel", "tools")

# dma-buf sync file export / import; syncobj fd<->handle, wait, reset, signal, timeline wait, query, transfer,
# timeline signal, eventfd
IOCTLS = (nf.IMPORT_SYNC_FILE, 0xc0086202, 0xc01064c1, 0xc01064c2, 0xc02864c3, 0xc01064c4, 0xc01064c5, 0xc03064ca,
          0xc01864cb, 0xc02064cc, 0xc01864cd, 0xc01864cf)
EXTRA = ("amdgpu/amdgpu_cs_ioctl",)
NAME_RE = re.compile(r"^.*?-(\d+)(\s+(?:\(|\[))")
MAX_BYTES = 1 << 30


def anonymous(line):
    """The line without the thread's name."""
    return NAME_RE.sub(r"t-\1\2", line, count=1)


def open_wine_log(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("not a regular file")
    os.lseek(fd, 0, os.SEEK_END)            # only lines written during the capture have a known time
    return fd


def main(argv=None):
    ap = argparse.ArgumentParser(description="Record a running game's kernel events (run with sudo).")
    ap.add_argument("--seconds", type=float, default=60)
    ap.add_argument("--wine-log", help="file receiving the game's stderr with WINEDEBUG=+timestamp,+pid,+fps")
    ap.add_argument("--out", help="default: ./norn-frame-capture-<time>.txt")
    ap.add_argument("--tracefs", default="/sys/kernel/tracing", help=argparse.SUPPRESS)
    ap.add_argument("--proc", default="/proc", help=argparse.SUPPRESS)
    ap.add_argument("--fake", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    if not a.fake and os.geteuid() != 0:
        sys.exit("run it with sudo")
    uid = int(os.environ.get("SUDO_UID") or os.getuid())
    gid = int(os.environ.get("SUDO_GID") or os.getgid())
    games = nf.find_games(a.proc, uid)
    if not games:
        sys.exit("no Steam game of yours is running")
    appid = max(games, key=lambda g: games[g][0])
    out = a.out or "norn-frame-capture-%s.txt" % time.strftime("%Y%m%d-%H%M%S")
    tracer = nf.Tracer(a.tracefs, "norn-capture", a.fake)
    wine = None
    if a.wine_log:
        try:
            wine = open_wine_log(a.wine_log)
        except OSError as e:
            sys.exit("cannot read the Wine log: %s" % e)
    stop = []
    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, lambda *_: stop.append(1))
    print("Recording AppId=%d for %g s (Ctrl+C ends early)." % (appid, a.seconds))
    print("- creating %s, filtered to %d threads of the game" % (tracer.path, len(games[appid][1])))
    print("- events: GPU job queue, amdgpu submissions, graphics sync ioctls%s" % (", Wine frame counter lines" if wine is not None else ""))
    print("- writing %s; the instance is removed afterwards. Nothing else is changed." % out)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    size = lines = 0
    try:
        try:
            os.fchown(fd, uid, gid)
        except PermissionError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("# norn-frame-capture 1\n# appid %d\n" % appid)
            if not tracer.create(games[appid][1], IOCTLS, EXTRA):
                sys.exit("could not set up the trace instance (is tracefs mounted at %s?)" % a.tracefs)
            end, rescan, rest = time.monotonic() + a.seconds, 0.0, b""
            while True:
                now = time.monotonic()
                for line in tracer.read():
                    text = anonymous(line) + "\n"
                    size += len(text)
                    lines += 1
                    f.write(text)
                if wine is not None:
                    data = rest
                    while True:
                        b = os.read(wine, 65536)
                        if not b:
                            break
                        data += b
                    cut = data.rfind(b"\n") + 1
                    rest = data[cut:][-65536:]
                    for line in data[:cut].decode("utf-8", "replace").splitlines():
                        if ":fps:" in line:
                            f.write("# W %.6f %s\n" % (now, line[:300]))
                if now >= end or stop or size > MAX_BYTES:
                    break
                if now >= rescan:
                    rescan = now + 2
                    found = nf.find_games(a.proc, uid)
                    if appid not in found:
                        print("The game ended.")
                        break
                    tracer.add_pids(found[appid][1])
                time.sleep(0.1)
    finally:
        gone = tracer.remove()
        if wine is not None:
            os.close(wine)
        if not gone:
            print("WARNING: could not remove %s; remove it with: sudo rmdir %s" % (tracer.path, tracer.path))
    print("Done: %d events in %s. Analyze with: python3 tools/frame-analyze.py %s" % (lines, out, out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
