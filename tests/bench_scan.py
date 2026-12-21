#!/usr/bin/python3
"""Cost of the cache scan over many small files (generated files in a fresh temp directory, real cachestat). Run by hand, not
part of run_all.sh:
  python3 tests/bench_scan.py [files] [directory for the temp dir]        one scan, in this process
  python3 tests/bench_scan.py --session [files] [directory for the temp dir] [percent of the files cached at the start, default 100]
      a whole session through a real child process (about 3.5 minutes: first scan, then exit): peak memory and CPU time"""
import json
import os
import resource
import subprocess
import sys
import tempfile
import time

import _path
import norn_cache as nc


def make_files(d, n):
    t = time.monotonic()
    for i in range(n):
        sub = "%s/d%03d" % (d, i % 400)
        if i < 400:
            os.mkdir(sub)
        with open("%s/f%06d.dat" % (sub, i), "wb") as f:
            f.write(b"x" * 1500)
    print("created %d files in %.1f s" % (n, time.monotonic() - t))


def one_scan(n, base):
    with tempfile.TemporaryDirectory(prefix="norn-bench-", dir=base) as d:
        make_files(d, n)
        s = nc.Sys()
        t = time.monotonic()
        files, capped = nc.list_files([d], cap=10 ** 9)
        t_list = time.monotonic() - t
        t = time.monotonic()
        nc.snapshot(s, [d], cap=10 ** 9)
        t_all = time.monotonic() - t
        c0 = time.process_time()
        info, cached, _c, _n = nc.snapshot(s, [d], cap=10 ** 9)
        cpu = time.process_time() - c0
        print("listing only: %.2f s for %d files; full scan (list + open + cachestat + close): %.2f s wall, %.2f s cpu "
              "(%.1f us per file); %d files cached, capped=%s" % (t_list, len(files), t_all, cpu, t_all / max(len(files), 1) * 1e6,
                                                                  len(cached), capped))


def warm_only(d, percent):
    """Drop every file from the page cache, then read a percent of them again (the rest is cold)."""
    step = max(100 // percent, 1) if percent else 0
    os.sync()                                           # dirty pages are not dropped
    for root, _dirs, files in os.walk(d):
        for k, name in enumerate(sorted(files)):
            fd = os.open(root + "/" + name, os.O_RDONLY)
            try:
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                if step and k % step == 0:
                    os.read(fd, 4096)
            finally:
                os.close(fd)


def whole_session(n, base, percent=100):
    """The files are generated as a Steam game folder under a temporary HOME; the child is started as the watcher does it."""
    with tempfile.TemporaryDirectory(prefix="norn-bench-", dir=base) as t:
        lib = t + "/home/.local/share/Steam"
        os.makedirs(lib + "/steamapps/common/Bench")
        with open(lib + "/steamapps/appmanifest_9.acf", "w") as f:
            f.write('"AppState"\n{\n"appid" "9"\n"name" "Bench"\n"installdir" "Bench"\n}\n')
        make_files(lib + "/steamapps/common/Bench", n)
        if percent < 100:
            warm_only(lib + "/steamapps/common/Bench", percent)
        env = dict(os.environ, HOME=t + "/home", NORN_CACHE_DIR=t + "/cache", NORN_CACHE_ASSUME_SLICE="1")
        time.sleep(2)                                   # the files must be older than the session
        c = nc.spawn_child({"appid": "9", "limit_gib": 1.0}, env)
        c.send("play")
        t0 = time.monotonic()
        time.sleep(nc.PLAY_SCAN_S + 20)                 # past the first scan
        c.send("exit")
        c.close()
        c.proc.wait(600)
        ru = resource.getrusage(resource.RUSAGE_CHILDREN)
        prof = nc.load_profile("steam-9", t + "/cache")
        print("whole session of %.0f s over %d files (%d%% cached at the start): peak RSS %.0f MiB, CPU %.1f s user + %.1f s system; "
              "%d files and %d chunks in the profile" % (time.monotonic() - t0, n, percent, ru.ru_maxrss / 1024, ru.ru_utime, ru.ru_stime,
                                                         len(prof["files"]), nc.chunk_total(prof)))


def main():
    args = [a for a in sys.argv[1:] if a != "--session"]
    n = int(args[0]) if args else 200000
    base = args[1] if len(args) > 1 else None
    reason = nc.cachestat_probe()
    if reason:
        print("cachestat unavailable:", reason)
        return 1
    if "--session" in sys.argv:
        whole_session(n, base, int(args[2]) if len(args) > 2 else 100)
    else:
        one_scan(n, base)
    return 0


if __name__ == "__main__":
    sys.exit(main())
