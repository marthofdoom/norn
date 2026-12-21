#!/usr/bin/python3
# norn-managed-file
"""Development tool: what Norn would make of a game's Wine log, optionally against a MangoHud CSV log.

Usage: python3 tools/frame-times.py LOG [--mangohud LOG.csv]
The MangoHud log (comparison only, log_interval=0) should cover the same stretch of play."""
import argparse
import csv
import math
import os
import sys

sys.path.append(os.path.dirname(os.path.realpath(__file__)))
from _load import load

fl = load("norn_framelog", "src")


def mangohud(path):
    """(average fps, 1% low, frames) of a MangoHud log, with the same definitions as ours."""
    with open(path, encoding="utf-8", errors="replace", newline="") as f:
        col, times = None, []
        for row in csv.reader(f):
            if col is None:
                if "frametime" in row:
                    col = row.index("frametime")
                continue
            try:
                v = float(row[col])
            except (ValueError, IndexError):
                continue
            if 0 < v <= 1000:
                times.append(v / 1000)
    if not times:
        return None
    worst = sorted(times, reverse=True)[:max(1, math.ceil(len(times) * 0.01))]
    return len(times) / sum(times), len(worst) / sum(worst), len(times)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Frame times from a game's Wine log.")
    ap.add_argument("log")
    ap.add_argument("--mangohud")
    a = ap.parse_args(argv)
    frames = fl.Frames(now=lambda: None)        # the log may be from before a reboot
    with open(a.log, encoding="utf-8", errors="replace") as f:
        for line in f:
            frames.feed(line.rstrip("\n"))
    r = frames.result()
    print("%d frametime lines (%d damaged), %d windows seen, %d fps counters" % (
        frames.lines, frames.bad, len(frames.streams), len(frames.fps)))
    for (pid, window), s in sorted(frames.streams.items(), key=lambda x: -x[1].stats.frames):
        s = s.stats
        if s.frames:
            print("  process %s window %s: %d frames, %.1f s, %.2f fps" % (pid or "?", window, s.frames, s.total,
                                                                           s.frames / s.total))
    print("Result: %s (%s)" % ("measured" if r["measured"] else "not measured", r["reason"]))
    fmt = lambda k: "-" if r.get(k) is None else str(r[k])
    print("  average %s fps, 1%% low %s, 0.1%% low %s, %s stutters" % tuple(
        fmt(k) for k in ("avg_fps", "low1_fps", "low01_fps", "stutters")))
    if a.mangohud:
        m = mangohud(a.mangohud)
        if m is None:
            print("MangoHud log: no frame times found")
        else:
            print("MangoHud: %d frames, average %.2f fps, 1%% low %.2f" % (m[2], m[0], m[1]))
            for name, ours, theirs in (("average", r.get("avg_fps"), m[0]), ("1% low", r.get("low1_fps"), m[1])):
                if ours:
                    print("  %s: ours %+.1f%% from MangoHud's" % (name, 100 * (ours / theirs - 1)))
    return 0 if r["measured"] else 1


if __name__ == "__main__":
    sys.exit(main())
