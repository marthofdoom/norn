"""The watcher's Watch service on the private bus given by DBUS_SESSION_BUS_ADDRESS, with a made-up host: three running
programs and a collector that returns a fixed answer (a set and tuples among it, as the real one does). Companions, cache
settings and the health marks go to the files named by NORN_CONFIG, NORN_CACHE_CONFIG, NORN_CACHE_DIR. Prints "ready"."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")) # not _path: it would replace the cache paths given in the environment
import norn_common as gp  # noqa: E402
import norn_data  # noqa: E402
import norn_service  # noqa: E402


def proc(pid, comm, exe):
    p = gp.Proc()
    p.pid, p.ppid, p.start, p.comm, p.argv, p.exe, p.nice, p.rss = pid, 1, 1, comm, [exe], exe, 0, 1
    return p


class Collector:
    calls = 0                                   # FAKE_GAMES_DELAY seconds of delay and FAKE_GAMES_FAIL_FIRST failures at the start

    def active_games(self):
        return ["Example Game"]

    def collect(self):
        Collector.calls += 1
        if Collector.calls <= int(os.environ.get("FAKE_GAMES_FAIL_FIRST", "0")):
            raise RuntimeError("the first answers fail")
        time.sleep(float(os.environ.get("FAKE_GAMES_DELAY", "0")))
        comps, st = gp.load()
        return {"comps": comps, "cstat": st, "gm": True, "gm_clients": 1, "governor": "performance", "svc_root": True,
                "svc_user": True, "slice_ram": 3 << 30, "slice_vram": None, "protect": True, "running": {"simhub"},
                "similar": {}, "rows": [("Example Game", 100, "Game", "yes", 0, "1000", "100", 1 << 30)]}


class Health:
    def collect(self):
        return [{"id": "ntsync", "item": "NT synchronisation", "status": "Attention", "found": "missing",
                 "todo": "load it", "marked": False}]


def factory():
    scan = lambda: {1: proc(1, "init", "/sbin/init"), 100: proc(100, "simhub", "/opt/simhub/SimHub"),
                    101: proc(101, "python3", "/usr/bin/python3")}
    return norn_data.DirectData(Collector(), Health(), scan)


svc = norn_service.Service(factory, uid=int(os.environ.get("NORN_TEST_UID", os.getuid())))
problem = svc.start()
if problem:
    print(problem, flush=True)
    sys.exit(1)
print("ready", flush=True)
while True:
    time.sleep(1)
