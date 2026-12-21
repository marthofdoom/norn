#!/usr/bin/python3
# norn-managed-file
"""Runs Norn's frame detection on a file from frame-capture.sh and prints a verdict.

Usage: python3 tools/frame-analyze.py CAPTURE [--mangohud LOG.csv]
The MangoHud log (development comparison only, log_interval=0) should cover the same stretch of play."""
import argparse
import collections
import csv
import math
import os
import sys

sys.path.append(os.path.dirname(os.path.realpath(__file__)))
from _load import load

nf = load("norn_frames", "root")
fl = load("norn_framelog", "src")

IOCTL_NAMES = {0x40086203: "dma-buf import sync file", 0xc0086202: "dma-buf export sync file",
               0xc01064c1: "syncobj handle to fd", 0xc01064c2: "syncobj fd to handle", 0xc02864c3: "syncobj wait",
               0xc01064c4: "syncobj reset", 0xc01064c5: "syncobj signal", 0xc03064ca: "syncobj timeline wait",
               0xc01864cb: "syncobj query", 0xc02064cc: "syncobj transfer", 0xc01864cd: "syncobj timeline signal",
               0xc01864cf: "syncobj eventfd"}


def read_capture(path):
    """(detector, Wine windows, counts of (thread, what) events, first and last event time)."""
    det, wine = nf.Detector(), fl.WineWindows()
    seen = collections.Counter()
    first = last = None
    with open(path, encoding="utf-8", errors="replace") as f:
        for n, line in enumerate(f):
            if line.startswith("# W "):
                try:
                    _, _, at, text = line.rstrip("\n").split(" ", 3)
                    wine.add(text, float(at))
                except ValueError:
                    pass
                continue
            ev = nf.parse_line(line)
            if ev is None:
                continue
            if ev[0] != "L":
                first = ev[1] if first is None else min(first, ev[1])
                last = ev[1] if last is None else max(last, ev[1])
                if ev[0] == "J":
                    seen[(ev[2], "jobs on %s, client %d" % (ev[4].split("_")[0], ev[3]))] += 1
                else:
                    seen[(ev[2], IOCTL_NAMES.get(ev[3], "ioctl 0x%x" % ev[3]))] += 1
            det.feed(ev)
            if n % 20000 == 0:
                det.advance()
    det.advance(final=True)
    return det, wine.windows(), seen, first, last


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
    ap = argparse.ArgumentParser(description="Judge a frame capture.")
    ap.add_argument("capture")
    ap.add_argument("--mangohud")
    a = ap.parse_args(argv)
    det, windows, seen, first, last = read_capture(a.capture)
    if first is None:
        print("VERDICT: not measured. The capture holds no events.")
        return 1
    span = max(last - first, 1e-9)
    r = det.result()
    print("Capture: %.1f s, %d events lost" % (span, r["lost"]))
    if not det.saw_jobs:
        print("No GPU job events of the game: it may submit through user queues or another driver.")
    print("Detected: method %s, confidence %.2f, %d frames" % (r["method"], r["confidence"], r["frames"]))
    fmt = lambda v: "-" if v is None else "%.1f" % v
    print("  average %s fps, 1%% low %s, 0.1%% low %s, %d stutters" % (
        fmt(r["avg_fps"]), fmt(r["low1_fps"]), fmt(r["low01_fps"]), r["stutters"]))
    comparison = fl.compare(det.stats.counts, windows)
    reference = None
    if comparison[0]:
        reference = comparison[2]
        print("Wine frame counter: %d windows, Wine %.2f fps, ours %.2f fps (%+.1f%%)" % (
            comparison[0], comparison[2], comparison[1], 100 * (comparison[1] / comparison[2] - 1)))
    else:
        print("Wine frame counter: no usable lines")
    if a.mangohud:
        m = mangohud(a.mangohud)
        if m is None:
            print("MangoHud log: no frame times found")
        else:
            reference = m[0]
            print("MangoHud: %d frames, average %.2f fps, 1%% low %.1f" % (m[2], m[0], m[1]))
            if r["avg_fps"]:
                print("  ours against MangoHud: average %+.1f%%, 1%% low %s" % (
                    100 * (r["avg_fps"] / m[0] - 1),
                    "%+.1f%%" % (100 * (r["low1_fps"] / m[1] - 1)) if r["low1_fps"] else "-"))
    print("Busiest (thread, event) streams, per second" + (" and per frame:" if reference else ":"))
    for (tid, what), n in seen.most_common(16):
        rate = n / span
        extra = ""
        if reference:
            per = rate / reference
            extra = "  %6.2f per frame" % per
            if round(per) >= 1 and abs(per - round(per)) <= 0.03 * round(per):
                extra += "  <- possible present marker"
        print("  thread %-7d %-34s %9.1f/s%s" % (tid, what, rate, extra))
    ok, why = fl.judge(r, comparison)
    print("VERDICT: %s: %s." % ("measured" if ok else "not measured", why))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
