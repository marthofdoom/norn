"""The live tuner: does a game get steadier frames with another CPU layout? It learns that (per game build, Proton and CPU) from the time of
every frame (whatever feeds Tuner.frames) and from what the game's threads do, all read from outside (/proc, sysfs, cgroup files): nothing is
ever loaded into, attached to or read from the game's memory (one variable, WINE_CPU_TOPOLOGY, is looked for in the
environment of what launches the game, never of the game: see launch_processes). It runs inside norn-watch; only root/norn
applies a layout, on request, to the game's own cgroup. See docs/TUNING.md for the method and its maths."""
# norn-managed-file
import collections
import json
import math
import os
import random
import re
import time

import norn_cache
import norn_common as gp
import norn_framelog as fl
import norn_launch
import norn_layout as nl

MODES = ("off", "watch", "auto")
# layout names (root/norn knows the same list); "default" is all threads and needs no request
LAYOUTS = ("cores", "nobg", "l3")
WORDS = {"default": "all threads", "cores": "one thread per physical core",
         "nobg": "all threads except the cores kept for background work", "l3": "one L3 cache group"}
MIN_CPUS = 4                    # a layout never leaves a game fewer CPUs than this
REQUEST = "tune-request"

WARMUP = 180                    # seconds of a game before anything is tried
BLOCK = 30                      # one arm of a pair, seconds
DISCARD = 8                     # not measured after a switch: the root helper's tick (5 s) and the game settling
PAIR_EVERY = 180                # a pair starts at most this often, so the candidate runs for a sixth of the play time
PAIRS_SESSION = 6               # so a decision takes at least 3 sessions
ATTEMPTS_SESSION = 10           # pairs started in a session, the thrown away ones too
CAPPED_SESSION = 2              # pairs at a frame limit that end a session's trials
PAIRS, PAIRS_MAX = 18, 36       # the two looks at a candidate, fixed in advance: no other peeking
OBSERVE_WINDOWS = 3             # default windows before candidates are chosen
NO_FRAMES = 10                  # seconds without a frame: nothing is requested
MIN_FRAMES, MIN_COVERAGE = 300, 0.9     # a block: this many frames filling this part of its time (no loading or pause)
MAX_FPS_CHANGE, MAX_LOAD_CHANGE = 1.35, 1.6     # between the two blocks of a pair, either way: the scene changed
BAD_FPS, STRIKES = 0.75, 3      # candidate this much slower than its default block: a strike; this many end it
ABORT_FPS = 0.6                 # and this much slower ends the block at once
ALPHA = 0.02                    # over all: shared by the candidates chosen x 3 measures x 2 looks (Bonferroni)
MIN_GAIN = 1.02                 # at the first look, a median gain under this ends the candidate
WORST = -1e9                    # the difference of a trial cut short: below any measured one
MIN_LOW1, MIN_JITTER = 1.05, 1.10       # smallest median improvement that counts
MIN_STUTTER_DROP = 0.30
MAX_FPS_LOSS = 0.98
BUSY = 0.20                     # a thread using more than this part of a CPU is busy
MAX_THREADS = 1024
MAX_GAMES = 200                 # records kept
MAX_SCHEDULERS = 4              # per record, results held for schedulers other than the one in use
APPLY = 20                      # seconds a kept layout may take to be in force
NOTES = 20


def log(msg):
    print(time.strftime("%H:%M:%S ") + "tune: " + msg, flush=True)


_logged = set()


def log_once(msg):
    if msg not in _logged:
        _logged.add(msg)
        log(msg)


def read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except (OSError, ValueError):
        return None


# ---- settings and files --------------------------------------------------------------------------

def mode():
    """off, watch or auto: TUNE of the stored switches, else of norn.conf, else watch. Off with all protection off."""
    if os.environ.get("NORN_TUNE_MODE") in MODES:          # test hook; root/norn goes by its own settings
        return os.environ["NORN_TUNE_MODE"]
    conf = gp.root_settings(gp.conf_path())
    sw = gp.root_settings("%s/%d.switches" % (os.environ.get("NORN_SWITCH_DIR") or "/var/lib/norn", gp.UID))
    if sw.get("PROTECT") == "off":
        return "off"
    v = sw.get("TUNE", conf.get("TUNE", "watch"))
    return v if v in MODES else "off"


def state_dir():
    d = os.environ.get("NORN_TUNE_STATE")
    return d or os.path.join(os.path.dirname(norn_cache.cache_dir()), "tune")


def record_path(key, d=None):
    return os.path.join(d or state_dir(), key + ".json")


def _number(v, low=0.0):
    return type(v) in (int, float) and low <= v < 1e12


def _pair(p):
    if not isinstance(p, dict) or type(p.get("s")) not in (int, float):          # the session: nanoseconds
        return False
    if p.get("abort"):
        return True
    return all(isinstance(p.get(a), dict) and all(_number(p[a].get(k), 1e-9) for k in ("fps", "low1", "jitter"))
               and _number(p[a].get("stutters")) and _number(p[a].get("load")) for a in ("d", "c"))


def _candidate(c):
    return (isinstance(c, dict) and c.get("layout") in LAYOUTS and isinstance(c.get("reason"), str)
            and c.get("status") in ("pending", "dropped", "rejected", "kept") and _number(c.get("strikes"))
            and c.get("of") in (0, 1, 2, 3) and isinstance(c.get("cpus"), list) and all(_number(x) for x in c["cpus"])
            and isinstance(c.get("pairs"), list) and all(_pair(p) for p in c["pairs"]))


THREAD_KEYS = ("threads", "busy", "busy_p90", "used", "busiest_share", "main_share", "shared", "moved", "other", "mhz")
SCHED_KEYS = ("candidates", "threads", "capped")        # what of a record depends on the CPU scheduler


def _learned(r):
    """Whether what was learned under one scheduler (SCHED_KEYS) is as written."""
    t, c = r.get("threads"), r.get("candidates")
    return (_number(r.get("capped", 0))
            and (t is None or (isinstance(t.get("busiest"), str) and all(_number(t.get(k)) for k in THREAD_KEYS)))
            and (c is None or (isinstance(c, list) and len(c) <= len(LAYOUTS) and all(map(_candidate, c)))))


def switch_scheduler(r, sched):
    """Put the record's results aside under the scheduler they were measured with and take up those of sched."""
    held = r.setdefault("schedulers", {})
    old = {k: r.pop(k) for k in SCHED_KEYS if k in r}
    r.update(held.pop(sched, {}))
    held[r["context"]["sched"]] = old
    r["context"] = dict(r["context"], sched=sched)
    while len(held) > MAX_SCHEDULERS:
        del held[next(iter(held))]


def valid_record(r):
    """Whether this is a record as save_record writes it: a file that is damaged or edited is not used."""
    try:
        if r["v"] != 1 or not all(isinstance(r[k], str) for k in ("key", "appid", "name")):
            return False
        notes, held = r.get("notes", []), r.get("schedulers", {})
        return (isinstance(r["context"], dict) and _learned(r) and len(held) <= MAX_SCHEDULERS
                and all(map(_learned, held.values()))
                and isinstance(notes, list) and all(len(n) == 2 and isinstance(n[1], str) for n in notes))
    except (KeyError, TypeError, AttributeError):
        return False


def load_record(key, d=None):
    path = record_path(key, d)
    try:
        with open(path, encoding="utf-8") as f:
            r = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        r = None
    if valid_record(r):
        return r
    log_once("%s is unreadable or damaged; it is not used" % path)
    return None


def save_record(key, record, d=None):
    d = d or state_dir()
    norn_cache.write_private(record_path(key, d), json.dumps(record).encode())
    names = [os.path.join(d, n) for n in os.listdir(d) if n.endswith(".json")]
    if len(names) > MAX_GAMES:
        for p in sorted(names, key=os.path.getmtime)[:len(names) - MAX_GAMES]:
            os.unlink(p)


def records(d=None):
    d = d or state_dir()
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return []
    out = [load_record(n[:-5], d) for n in names if n.endswith(".json")]
    return [r for r in out if r]


def reset(appid, d=None):
    """Forget what was learned about a game. True if there was something."""
    try:
        os.unlink(record_path(fl.game_key(int(appid)), d))
        return True
    except FileNotFoundError:
        return False


def request_path():
    p = gp.signal_path()
    return os.path.join(os.path.dirname(p), REQUEST) if p else None


def user_choice(appid):
    """Why the user's own settings rule tuning out for this game, or ""."""
    try:
        cfg = norn_launch.load_config()
    except (OSError, ValueError):
        return "the launch settings file cannot be read"
    game = cfg["games"].get(str(appid))
    if (isinstance(game, dict) and game.get("layout") is not None) or cfg["layout"] is not None:
        return "you chose a core layout yourself"
    return ""


def scheduler(sys_root="/sys"):
    """The sched_ext scheduler in use, by name and version ("lavd_1.1.3"), or "none"."""
    base = sys_root + "/kernel/sched_ext/"
    ops = read(base + "root/ops") if read(base + "state") == "enabled" else None
    if not ops:
        return "none"
    m = re.match(r".+?_\d+(\.\d+)+(?=_|$)", ops)
    return (m.group(0) if m else ops)[:64]


def context(appid, argv, proc="/proc", sys_root="/sys"):
    """What a decision holds for: the game's build, the Proton, the CPU and the CPU scheduler."""
    build = ""
    for lib in gp.steam_libraries():
        try:
            with open("%s/steamapps/appmanifest_%s.acf" % (lib, appid), encoding="utf-8", errors="replace") as f:
                build = str(gp.parse_vdf(f.read()).get("AppState", {}).get("buildid", ""))
            break
        except (OSError, AttributeError):
            continue
    directory = norn_launch.find_proton(argv)
    proton = norn_launch.proton_info(directory)["version"] if directory else None
    cpu = next((l.partition(":")[2].strip() for l in (read(proc + "/cpuinfo") or "").splitlines()
                if l.startswith("model name")), "")
    return {"game": build, "proton": proton or "", "cpu": "%s x%d" % (cpu, os.cpu_count() or 0),
            "sched": scheduler(sys_root)}


def launch_processes(procs, reaper):
    """[(pid, start time, name, is the start script)] of the only processes of a Steam tree whose environment may be read:
    Proton's start script and, for a game without one, Steam's reaper. Never a Windows process or Wine's own: that would
    read the game's memory."""
    tree = [procs[p] for p in gp.descendants(procs, reaper) if p in procs]
    scripts = [p for p in tree if len(p.argv) > 2 and gp.base(p.argv[0]).startswith("python")
               and gp.base(p.argv[1]) == "proton" and p.argv[2] in norn_launch.VERBS]
    return [(p.pid, p.start, p.comm, bool(scripts))
            for p in scripts or [p for p in tree if p.pid == reaper and gp.is_reaper(p)]]


# ---- layouts ---------------------------------------------------------------------------------------

def layout_cpus(name, online, cores, background=None):
    """The CPUs of a layout, or None when it does not exist here. root/norn (tune_cpus) has the same rules."""
    out = None
    if name == "cores":
        out = {c.cpus[0] for c in cores}
    elif name == "nobg" and background:
        out = set(online) - set(background)
    elif name == "l3":
        groups = {}
        for c in cores:
            if c.l3:
                groups.setdefault(c.l3, c.l3_size)
        if len(groups) > 1:
            low = {c.cpus[0] for c in sorted(cores, key=lambda c: c.cpus[0])[:2]}
            out = set(min(groups, key=lambda g: (-groups[g], bool(g & low), min(g)))) & set(online)
    if not out or len(out) < MIN_CPUS or out >= set(online):
        return None
    return out


def next_launch(name, cpus, cores):
    """The norn-run setting closest to a layout, for the suggestion about the next start (thread pools are sized then)."""
    return "physical" if name == "cores" else str(sum(1 for c in cores if set(c.cpus) & set(cpus)))


def choose(threads, online, cores, background):
    """[{"layout", "cpus", "status": "pending" or "dropped", "reason"}]: what is worth trying, given the thread data."""
    out, seen = [], []
    for name in LAYOUTS:
        cpus = layout_cpus(name, online, cores, background)
        if not cpus or cpus in seen:
            continue
        seen.append(cpus)
        n, busy, used = len(cpus), threads["busy_p90"], threads["used_p90"]
        why = ""
        if busy > 2 * n or used > 0.85 * n:
            why = "the game keeps %d threads busy (%.1f CPUs of work): too many for %d CPUs" % (busy, used, n)
        elif name == "cores" and threads["shared"] < 0.02:
            why = "busy threads never shared a physical core"
        elif name == "nobg" and threads["on_background"] < 0.02:
            why = "the game hardly runs on the cores kept for background work"
        out.append({"layout": name, "cpus": sorted(cpus), "status": "dropped" if why else "pending", "reason": why,
                    "pairs": [], "strikes": 0})
    n = sum(c["status"] == "pending" for c in out)
    for c in out:
        c["of"] = n             # fixed here: what each look's significance level is divided by
    return out


# ---- comparing two layouts (reusable: nothing here knows what the two arms are) ----------------------

def block_metrics(frames, span, load=0.0):
    """Frame statistics of one measured window from its frame times (seconds), or None when it cannot be used."""
    if len(frames) < MIN_FRAMES or span <= 0:
        return None
    s = fl.Stats()
    for dt in frames:
        s.add(dt, 0)
    if s.total < MIN_COVERAGE * span:
        return None
    mean = s.total / s.frames
    jitter = sum(abs(a - b) for a, b in zip(frames, frames[1:])) / (len(frames) - 1) / mean
    return {"fps": 1 / mean, "low1": s.low(0.01), "jitter": max(jitter, 1e-4), "stutters": s.stutters,
            "load": load}


def pair_ok(d, c):
    """Whether two blocks show comparable scenes. Symmetric in the arms, so dropping a pair cannot favour one."""
    if abs(math.log(c["fps"] / d["fps"])) > math.log(MAX_FPS_CHANGE):
        return False
    a, b = d["load"], c["load"]
    return not (max(a, b) > 0.5 and abs(math.log(max(a, 0.1) / max(b, 0.1))) > math.log(MAX_LOAD_CHANGE))


def signed_rank_p(values):
    """Exact one-sided p-value of Wilcoxon's signed-rank test for "the values tend to be above zero": the part of all
    sign assignments whose positive rank sum reaches the observed one. Zeros are dropped, ties get the mean rank."""
    v = sorted((x for x in values if abs(x) > 1e-12), key=abs)
    ranks, i = [], 0
    while i < len(v):
        j = i
        while j + 1 < len(v) and abs(abs(v[j + 1]) - abs(v[i])) <= 1e-12:
            j += 1
        ranks += [i + j + 2] * (j - i + 1)          # twice the mean rank: a whole number
        i = j + 1
    seen = sum(r for r, x in zip(ranks, v) if x > 0)
    count = collections.Counter({0: 1})
    for r in ranks:
        for total, n in list(count.items()):
            count[total + r] += n
    return sum(n for total, n in count.items() if total >= seen) / 2 ** len(ranks)


def median(v):
    v = sorted(v)
    n = len(v)
    return (v[n // 2] + v[(n - 1) // 2]) / 2 if n else 0.0


def differences(pairs):
    """Per pair and measure (1 % low, pacing, stutters), above zero favouring the candidate. A trial that was cut short
    because the candidate collapsed is the worst there is in all three."""
    low = [WORST if p.get("abort") else math.log(p["c"]["low1"] / p["d"]["low1"]) for p in pairs]
    jit = [WORST if p.get("abort") else math.log(p["d"]["jitter"] / p["c"]["jitter"]) for p in pairs]
    stu = [WORST if p.get("abort") else p["d"]["stutters"] - p["c"]["stutters"] for p in pairs]
    return low, jit, stu


def compare(pairs):
    """Numbers about candidate (c) against default (d) over paired blocks; ratios above 1 favour the candidate."""
    low, jit, stu = differences(pairs)
    half = sorted(low)
    k = max(int(len(low) / 2 - math.sqrt(len(low))), 0)         # about a 95 % interval of the median
    whole = [p for p in pairs if not p.get("abort")]
    return {"pairs": len(pairs), "aborted": len(pairs) - len(whole),
            "low1": math.exp(median(low)), "jitter": math.exp(median(jit)),
            "low1_range": [math.exp(half[k]), math.exp(half[-1 - k])] if low else [1.0, 1.0],
            "fps": median([0.0 if p.get("abort") else p["c"]["fps"] / p["d"]["fps"] for p in pairs]) if pairs else 1.0,
            "stutters_default": sum(p["d"]["stutters"] for p in whole),
            "stutters_candidate": sum(p["c"]["stutters"] for p in whole),
            "p": [signed_rank_p(low), signed_rank_p(jit), signed_rank_p(stu)]}


def judge(pairs, strikes=0, candidates=1):
    """(None while more pairs are needed, "kept" or "rejected"; reason). Kept only at exactly PAIRS or PAIRS_MAX pairs,
    each look with half of the candidate's share of ALPHA; rejecting early is free, since it can never make a false
    change more likely. candidates: how many were chosen for this game."""
    if strikes >= STRIKES:
        return "rejected", "much slower in %d trials" % strikes
    if len(pairs) < 6:
        return None, ""
    low = differences(pairs)[0]
    worst = math.exp(median(low))
    if worst < 1 / 1.10 and signed_rank_p([-x for x in low]) < 0.05:
        return "rejected", "1%% lows clearly worse (%+.0f %%)" % max((worst - 1) * 100, -100)
    if len(pairs) not in (PAIRS, PAIRS_MAX):
        return None, ""
    s = compare(pairs)
    alpha = ALPHA / (3 * max(candidates, 1) * 2)
    a, b = s["stutters_default"], s["stutters_candidate"]
    fewer = b <= (1 - MIN_STUTTER_DROP) * a and a - b >= len(pairs) / 2
    better = []
    if s["low1"] >= MIN_LOW1 and s["p"][0] < alpha:
        better.append("1%% lows %+.0f %%" % ((s["low1"] - 1) * 100))
    if s["jitter"] >= MIN_JITTER and s["p"][1] < alpha:
        better.append("frame pacing %+.0f %%" % ((s["jitter"] - 1) * 100))
    if fewer and s["p"][2] < alpha:
        better.append("stutters %d instead of %d" % (b, a))
    if not better:
        if len(pairs) < PAIRS_MAX and (s["low1"] >= MIN_GAIN or s["jitter"] >= MIN_GAIN or fewer):
            return None, ""             # something may be there: the second look decides
        return "rejected", "no clear improvement"
    if s["fps"] < MAX_FPS_LOSS:
        return "rejected", "average frame rate %+.0f %%" % ((s["fps"] - 1) * 100)
    more = b > 1.1 * a + 2 and signed_rank_p([-x for x in differences(pairs)[2]]) < 0.05
    if s["low1"] < 0.98 or s["jitter"] < 0.95 or more or b > 1.5 * a + len(pairs):     # the last: rare large bursts
        return "rejected", "better in one measure, worse in another"
    return "kept", ", ".join(better)


def cap_of(windows):
    """The frame rate the game sits at when a limiter or vsync holds it and nothing disturbs it, else None."""
    if len(windows) < OBSERVE_WINDOWS:
        return None
    fps = [w["fps"] for w in windows]
    mid = median(fps)
    if max(fps) > 1.02 * min(fps) or median([w["low1"] / w["fps"] for w in windows]) < 0.88 \
            or sum(w["stutters"] for w in windows) > len(windows):
        return None
    near = min((30, 36, 40, 45, 48, 50, 60, 70, 72, 75, 80, 90, 100, 120, 144, 165, 180, 240), key=lambda c: abs(c - mid))
    return near if abs(near - mid) <= 0.012 * near else None


# ---- what the threads do ---------------------------------------------------------------------------

class Sampler:
    """One look at the game's threads and the CPUs: /proc/PID/task/*/{stat,schedstat}, /proc/stat and cpufreq."""

    def __init__(self, proc="/proc", sys_root="/sys", clock=time.monotonic):
        self.proc, self.sys, self.clock = proc, sys_root, clock
        self.last = {}          # tid -> (run ns, wait ns, cpu)
        self.cpus = {}          # cpu -> (busy ticks, all ticks)
        self.at = None
        self.tick = os.sysconf("SC_CLK_TCK")

    def _small(self, path):
        fd = os.open(path, os.O_RDONLY)
        try:
            return os.read(fd, 1024)
        finally:
            os.close(fd)

    def threads(self, pids):
        """{tid: (name, run ns, wait ns, cpu, pid)}."""
        out = {}
        for pid in pids:
            base = "%s/%d/task" % (self.proc, pid)
            try:
                tids = os.listdir(base)
            except OSError:
                continue
            for tid in tids:
                if len(out) >= MAX_THREADS:
                    return out
                try:
                    stat = self._small("%s/%s/stat" % (base, tid))
                    end = stat.rindex(b")")
                    rest = stat[end + 2:].split()
                    try:
                        run, wait = self._small("%s/%s/schedstat" % (base, tid)).split()[:2]
                        run, wait = int(run), int(wait)
                    except (OSError, ValueError):
                        run, wait = (int(rest[11]) + int(rest[12])) * 10 ** 9 // self.tick, 0
                    out[int(tid)] = (stat[stat.index(b"(") + 1:end].decode("utf-8", "replace"), run, wait,
                                     int(rest[36]), pid)
                except (OSError, ValueError, IndexError):
                    continue
        return out

    def cpu_times(self):
        out = {}
        for line in (read(self.proc + "/stat") or "").splitlines():
            f = line.split()
            if f and f[0][:3] == "cpu" and f[0][3:].isdigit():
                v = [int(x) for x in f[1:9]]
                out[int(f[0][3:])] = (sum(v) - v[3] - v[4], sum(v))
        return out

    def sample(self, pids, cores, background=None):
        """None for the first look; then {"used", "busy": [(name, share, pid, tid, cpu)], "shared", "moved",
        "other", "wait", "on_background", "mhz", "threads"} since the last one."""
        now, threads, cpus = self.clock(), self.threads(pids), self.cpu_times()
        span = None if self.at is None else now - self.at
        busy, used, wait, moved, on_bg = [], 0.0, 0.0, 0, 0.0
        for tid, (name, run, waited, cpu, pid) in threads.items():
            old = self.last.get(tid)
            if old is None or not span or span <= 0:
                continue
            share = max(run - old[0], 0) / 1e9 / span
            used += share
            wait += max(waited - old[1], 0) / 1e9 / span
            if background and cpu in background:
                on_bg += share
            if share > BUSY:
                busy.append((name, share, pid, tid, cpu))
                moved += cpu != old[2]
        total = sum((c[0] - self.cpus[n][0]) / self.tick for n, c in cpus.items() if n in self.cpus)
        self.last = {t: (v[1], v[2], v[3]) for t, v in threads.items()}
        self.cpus, self.at = cpus, now
        if not span or span <= 0:
            return None
        core_of = {c: i for i, core in enumerate(cores) for c in core.cpus}
        per_core = collections.Counter(core_of.get(b[4]) for b in busy)
        mhz = [int(v) for v in (read("%s/devices/system/cpu/cpu%d/cpufreq/scaling_cur_freq" % (self.sys, c))
                                for c in cpus) if v and v.isdigit()]
        busy.sort(key=lambda b: -b[1])
        return {"used": used, "busy": busy, "threads": len(threads), "wait": wait,
                "shared": sum(per_core[core_of.get(b[4])] > 1 for b in busy) / len(busy) if busy else 0.0,
                "moved": moved / len(busy) if busy else 0.0, "other": max(total / span - used, 0.0),
                "on_background": on_bg / used if used else 0.0,
                "mhz": sum(mhz) / len(mhz) / 1000 if mhz else 0}


def summary(samples):
    """What the thread samples of a session say, in the numbers kept and shown."""
    if not samples:
        return None
    pick = lambda k, q=0.5: sorted(s[k] for s in samples)[min(int(q * len(samples)), len(samples) - 1)]
    counts = sorted(len(s["busy"]) for s in samples)
    names = collections.Counter()
    main = 0.0
    for s in samples:
        for name, share, pid, tid, _cpu in s["busy"]:
            names[name] += share
        main += next((b[1] for b in s["busy"] if b[2] == b[3]), 0.0)
    top, total = names.most_common(1)[0] if names else ("", 0.0)
    return {"threads": int(pick("threads")), "busy": counts[len(counts) // 2],
            "busy_p90": counts[min(int(0.9 * len(counts)), len(counts) - 1)],
            "used": round(pick("used"), 2), "used_p90": round(pick("used", 0.9), 2),
            "busiest": top[:32], "busiest_share": round(total / len(samples), 2),
            "main_share": round(main / len(samples), 2),
            "shared": round(pick("shared"), 2), "moved": round(pick("moved"), 2), "other": round(pick("other"), 2),
            "wait": round(pick("wait"), 2), "on_background": round(pick("on_background"), 3),
            "mhz": int(pick("mhz"))}


# ---- the tuner -------------------------------------------------------------------------------------

class Game:
    def __init__(self, key, appid, pid, now):
        self.key, self.appid, self.pid, self.start = key, appid, pid, now
        self.session = time.time_ns()
        self.frames = collections.deque(maxlen=60000)       # (wine seconds, frame time, window)
        self.samples = collections.deque(maxlen=600)        # thread samples of the default arm
        self.loads = collections.deque(maxlen=100)          # (time, CPUs of work)
        self.windows = []                                   # default windows watched before any trial
        self.window_at = None
        self.block = self.pair = None
        self.last_pair = None
        self.done = 0               # pairs of this session
        self.failed = 0             # times a layout did not take effect
        self.attempts = 0           # pairs started this session
        self.at_limit = 0           # of them, at a frame limit
        self.unapplied = None       # since when a kept layout has not been in force
        self.looked = set()         # processes whose environment has been looked at
        self.own_topology = False   # one of them has WINE_CPU_TOPOLOGY
        self.unreadable = False     # the start script's cannot be read: nothing is tried
        self.off = ""               # why nothing is tried for the rest of this session
        self.record = None
        self.group = None
        self.topology = None        # (online CPUs, cores), read once


class Tuner:
    """Driven by the watcher's loop: tick() with the running games, frames() for every frame. frames() is the only way
    frame times come in, so another source than norn_framelog can feed it."""

    def __init__(self, dry=False, now=None, rng=None, proc="/proc", sys_root="/sys", directory=None, request=None,
                 settings=None, sampler=None):
        self.dry = dry
        self.now = now or (lambda: fl.wine_now() / 1e6)
        self.rng = rng or random.Random()
        self.proc, self.sys, self.dir = proc, sys_root, directory
        self.request_file = request_path() if request is None else request
        self.settings = settings or mode
        self.sampler = sampler or Sampler(proc, sys_root)
        self.game = None
        self.requested = None
        self.released = -math.inf   # when a layout was last asked to be undone: the root helper takes a few seconds
        self.state = ""             # what it is doing, in words

    def frames(self, key, window, t, dt):
        """One frame of the game `key`: window names the swapchain or window it was presented to (any hashable), t is
        the present's time in microseconds of CLOCK_MONOTONIC_RAW, dt the seconds since that window's previous one."""
        if self.game and key == self.game.key:
            self.game.frames.append((t / 1e6, dt, window))

    # -- the request to root/norn: the layout's name and a process of the game, refreshed at every tick
    def request(self, layout):
        if self.dry or not self.request_file:
            return
        try:
            if layout is None:
                os.unlink(self.request_file)
            else:
                os.makedirs(os.path.dirname(self.request_file), exist_ok=True)
                tmp = "%s.tmp%d" % (self.request_file, os.getpid())
                with open(tmp, "w") as f:
                    f.write("%s %d\n" % (layout, self.game.pid))
                os.replace(tmp, self.request_file)
        except FileNotFoundError:
            pass
        except OSError as e:
            log_once("could not write the layout request: %s" % e)
        if layout is None and self.requested is not None:
            self.released = self.now()
        self.requested = layout

    def say(self, text):
        if text != self.state:
            self.state = text
            if text:
                log(("AppId=%s: " % self.game.appid if self.game else "") + text)

    def drop(self):
        if self.game:
            self.request(None)
            self.save()
            self.game = None
        self.state = ""

    shutdown = drop

    def save(self):
        g = self.game
        if not g or not g.record or self.dry:
            return
        threads = summary(g.samples)
        if threads:
            g.record["threads"] = threads
        try:
            if g.record.get("saved") and not os.path.exists(record_path(g.record["key"], self.dir)):
                g.record, g.block, g.pair = None, None, None        # reset by the user: start again
                return
            g.record["saved"] = True
            save_record(g.record["key"], g.record, self.dir)
        except OSError as e:
            log_once("could not save: %s" % e)

    def note(self, text):
        notes = self.game.record.setdefault("notes", [])
        if not notes or notes[-1][1] != text:
            notes.append([int(time.time()), text])
            del notes[:-NOTES]
        self.say(text)

    def tick(self, games):
        """games: {reaper key: (AppId, the game's pids, its cgroup directory or None, pid for the request, argv,
        launch_processes)}."""
        how = self.settings()
        if how == "off" or len(games) != 1:
            self.drop()
            return
        key, (appid, pids, group, pid, argv, launch) = next(iter(games.items()))
        if not str(appid).isdigit():
            self.drop()
            return
        now = self.now()
        if self.game is None or self.game.key != key:
            self.drop()
            self.game = Game(key, str(appid), pid, now)
            self.sampler.last, self.sampler.cpus, self.sampler.at = {}, {}, None
        g = self.game
        g.group, g.pid = group, pid
        g.topology = g.topology or nl.topology(self.sys)
        online, cores = g.topology
        if not cores:
            return
        if g.record is not None and g.record["context"].get("sched") != scheduler(self.sys):
            self.reschedule(scheduler(self.sys))
        if g.record is None:
            self.open_record(appid, argv, now)
        background = self.background(online)
        why = g.off or user_choice(appid) or self.environment(launch)
        cands = g.record.get("candidates")
        # sampled only while there is something left to learn: not without frames, not once all is decided, and in
        # watch mode not once the candidates are chosen
        wanted = not why and g.frames and now - g.frames[-1][0] <= NO_FRAMES \
            and (cands is None or (how == "auto" and any(c["status"] == "pending" for c in cands)))
        if wanted:
            s = self.sampler.sample(pids, cores, background)
            if s:
                g.loads.append((now, s["used"]))
                if self.requested is None:
                    g.samples.append(s)
        else:
            self.sampler.at = None          # the next look starts afresh
        if why:
            return self.stop_trial(why)
        if now - g.start < WARMUP:
            return self.stop_trial("watching; nothing is tried in the first %d minutes" % (WARMUP // 60))
        if not g.frames or now - g.frames[-1][0] > NO_FRAMES:
            return self.stop_trial("no frame times: nothing reports every frame of this game (it takes \"norn set frame_times on\" "
                                   "and a Proton with the frame-time interface; an average alone decides nothing)")
        if "candidates" not in g.record:
            return self.observe(now, pids, online, cores, background)
        if g.record.get("capped"):
            return self.stop_trial("limited to %d fps, no change needed" % g.record["capped"])
        pending = [c for c in g.record["candidates"] if c["status"] == "pending"]
        kept = next((c for c in g.record["candidates"] if c["status"] == "kept"), None)
        if how == "watch":
            self.stop_trial("watching only; would try: %s" % (", ".join(WORDS[c["layout"]] for c in pending)
                                                             or "nothing"))
            return
        if g.unreadable:
            why = "the environment of Proton's start script cannot be read: nothing is tried"
            log_once("AppId=%s: %s" % (g.appid, why))
            return self.stop_trial(why)
        if self.requested is None and g.pair is None and now - self.released > DISCARD and self.limited(pids, online):
            return
        if kept:
            return self.keep(now, kept["layout"], online, cores, background)
        if not pending:
            return self.stop_trial("keeping all threads")
        if not group:
            return self.stop_trial("the game has no cgroup of its own that Norn can change")
        cand = next((c for c in pending if layout_cpus(c["layout"], online, cores, background)), None)
        if g.pair:
            cand = next((c for c in pending if c["layout"] == g.pair["layout"]), None)
        if cand is None:
            return self.stop_trial("nothing that could be tried is available now")
        self.trial(now, cand, online, cores, background)

    def keep(self, now, layout, online, cores, background):
        """Use a kept layout, and check that it is really in force."""
        g = self.game
        cpus = layout_cpus(layout, online, cores, background)
        if cpus is None or not g.group:
            return self.stop_trial("%s was kept but is not available now" % WORDS[layout])
        self.request(layout)
        if self.applied() == cpus:
            g.unapplied = None
        elif g.unapplied is None:
            g.unapplied = now
        elif now - g.unapplied > APPLY:
            g.off = "the layout did not take effect (is the root part running with tuning on auto?)"
            return self.stop_trial(g.off)
        self.say("using %s, as decided" % WORDS[layout])

    def environment(self, launch):
        """Why the game's launch environment rules tuning out, or "" (also when there is nothing to read). launch: what
        launch_processes gave. Each is read once and only WINE_CPU_TOPOLOGY is looked for; nothing from it is kept or
        logged. A start script that is there but cannot be read sets the game's unreadable."""
        g = self.game
        g.unreadable = False
        for pid, start, comm, script in launch:
            if pid in g.looked:
                continue
            # the number may belong to another process by now: its name and start time, right before the open
            stat = read("%s/%d/stat" % (self.proc, pid)) or ""
            fields = stat[stat.rfind(")") + 2:].split()
            if stat[stat.find("(") + 1:stat.rfind(")")] != comm or len(fields) < 20 or fields[19] != str(start):
                continue
            try:
                with open("%s/%d/environ" % (self.proc, pid), "rb") as f:
                    found = any(v.startswith(b"WINE_CPU_TOPOLOGY=") and v[18:] for v in f.read(1 << 20).split(b"\0"))
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError:
                g.unreadable = g.unreadable or script
                continue
            g.looked.add(pid)
            g.own_topology = g.own_topology or found
        return "WINE_CPU_TOPOLOGY is set in the game's launch options or Steam's environment" if g.own_topology else ""

    def background(self, online):
        """The CPUs the core split keeps background work on right now (none: it is not applied)."""
        base = "%s/app.slice/cpuset.cpus" % gp.USERCG
        cpus = nl.parse_cpulist(read(os.environ.get("NORN_BACKGROUND_CPUSET") or base))
        return cpus if cpus and cpus < set(online) else None

    def open_record(self, appid, argv, now):
        g = self.game
        key = fl.game_key(int(appid))
        ctx = context(appid, argv, self.proc, self.sys)
        r = load_record(key, self.dir)
        # another scheduler keeps its own results beside these; anything else changing drops them all
        held = dict(r["context"], sched=ctx["sched"]) if r and "sched" in r["context"] else None
        if held != ctx:
            old = r
            r = {"v": 1, "key": key, "appid": str(appid), "name": gp.GameNames().name(str(appid)), "context": ctx,
                 "notes": []}
            if old:
                r["notes"] = [[int(time.time()), "the game, Proton or CPU changed: starting over"]]
        elif r["context"]["sched"] != ctx["sched"]:
            switch_scheduler(r, ctx["sched"])
        if r.pop("capped", None):       # a frame limit is a setting that may have changed: look again
            r.pop("candidates", None)
        g.record = r

    def reschedule(self, sched):
        """The CPU scheduler changed under the game: what was measured so far stays with the old one."""
        g = self.game
        self.stop_trial("the CPU scheduler changed")
        self.save()
        if g.record is None:            # reset by the user meanwhile
            return
        switch_scheduler(g.record, sched)
        if g.record.pop("capped", None):
            g.record.pop("candidates", None)
        g.samples.clear()
        g.loads.clear()
        g.windows, g.window_at = [], None

    def observe(self, now, pids, online, cores, background):
        g = self.game
        if g.window_at is None:
            g.window_at = now
        if now - g.window_at >= BLOCK:
            m = self.measure(g.window_at, now)
            g.window_at = now
            if m:
                g.windows.append(m)
        if len(g.windows) < OBSERVE_WINDOWS or len(g.samples) < 5:
            self.say("watching the game")
            return
        if self.limited(pids, online):
            return
        threads = summary(g.samples)
        capped = cap_of(g.windows[-OBSERVE_WINDOWS:])
        if capped:
            g.record["capped"] = capped
            g.record["candidates"] = []
            self.note("limited to %d fps, no change needed" % capped)
            self.save()
            return
        g.record["candidates"] = choose(threads, online, cores, background)
        self.save()

    def limited(self, pids, online):
        """Someone else restricting the game (taskset, a launch option) is the user's choice too: then nothing is tried.
        Only meaningful while no layout of ours is requested."""
        for pid in pids:
            line = next((l for l in (read("%s/%d/status" % (self.proc, pid)) or "").splitlines()
                         if l.startswith("Cpus_allowed_list:")), "")
            allowed = nl.parse_cpulist(line.partition(":")[2].strip())
            if allowed and not allowed >= set(online):
                self.game.off = "something else already limits the game's CPUs"
                self.stop_trial(self.game.off)
                return True
        return False

    def measure(self, start, end):
        g = self.game
        rows = [f for f in g.frames if start < f[0] <= end]
        if not rows:
            return None
        window = collections.Counter(f[2] for f in rows).most_common(1)[0][0]
        loads = [v for t, v in g.loads if start < t <= end]
        return block_metrics([f[1] for f in rows if f[2] == window], end - start,
                             sum(loads) / len(loads) if loads else 0.0)

    def stop_trial(self, why):
        """Back to the default; a pair in progress is thrown away."""
        g = self.game
        g.block = g.pair = g.unapplied = None
        self.request(None)
        self.say(why)

    def applied(self):
        """The CPUs the game's cgroup really lets it use, or None where it has no cpuset."""
        v = read("%s/cpuset.cpus.effective" % self.game.group)
        return nl.parse_cpulist(v) if v else None

    def begin(self, now, arm, cand):
        self.game.block = {"arm": arm, "start": now, "bad": False}
        self.request(cand["layout"] if arm == "c" else None)

    def trial(self, now, cand, online, cores, background):
        g = self.game
        cpus = layout_cpus(cand["layout"], online, cores, background)
        if cpus is None:
            return self.stop_trial("%s is not available now" % WORDS[cand["layout"]])
        if g.pair is None:
            if g.done >= PAIRS_SESSION or g.attempts >= ATTEMPTS_SESSION or g.at_limit >= CAPPED_SESSION \
                    or (g.last_pair is not None and now - g.last_pair < PAIR_EVERY):
                self.request(None)
                return
            order = ["d", "c"]
            self.rng.shuffle(order)
            g.pair = {"order": order, "m": {}, "layout": cand["layout"]}
            g.last_pair = now
            g.attempts += 1
            self.say("trying %s" % WORDS[cand["layout"]])
            return self.begin(now, order[0], cand)
        if g.pair["layout"] != cand["layout"]:
            return self.stop_trial("the choice changed")
        b = g.block
        if now - b["start"] >= DISCARD:
            have = self.applied()
            if (b["arm"] == "c" and have != cpus) or (b["arm"] == "d" and have is not None and not have >= online):
                b["bad"] = True
        abort = False
        first = g.pair["m"].get("d")
        if b["arm"] == "c" and first and not b["bad"] and now - b["start"] >= DISCARD + 9:
            recent = [f[1] for f in g.frames if f[0] > now - 8]
            abort = len(recent) > 30 and len(recent) / sum(recent) < ABORT_FPS * first["fps"]
        if now - b["start"] < BLOCK and not abort:
            return self.request(cand["layout"] if b["arm"] == "c" else None)
        if abort:
            cand["strikes"] += 1
            # only the candidate is ever cut short, so leaving the pair out would favour it: it counts, as the worst
            self.finish_pair(cand, valid=True, abort=True)
            return
        g.pair["m"][b["arm"]] = None if b["bad"] else self.measure(b["start"] + DISCARD, now)
        if b["bad"]:
            g.failed += 1
            if g.failed >= 2:
                g.off = "the layout did not take effect (is the root part running with tuning on auto?)"
                return self.stop_trial(g.off)
        nxt = [a for a in g.pair["order"] if a not in g.pair["m"]]
        if nxt:
            return self.begin(now, nxt[0], cand)
        m = g.pair["m"]
        if m["d"] and m["c"] and m["c"]["fps"] < BAD_FPS * m["d"]["fps"]:
            cand["strikes"] += 1
        valid = bool(m["d"] and m["c"] and pair_ok(m["d"], m["c"]))
        if valid and all(cap_of([m[a]] * OBSERVE_WINDOWS) for a in ("d", "c")):
            valid = False               # both at a frame limit without a hitch: nothing to tell apart
            g.at_limit += 1
            self.say("limited to %d fps at the moment" % cap_of([m["d"]] * OBSERVE_WINDOWS))
        self.finish_pair(cand, valid)

    def finish_pair(self, cand, valid, abort=False):
        g = self.game
        if valid:
            keep = ("fps", "low1", "jitter", "stutters", "load")
            row = {"abort": 1} if abort else {a: {k: round(g.pair["m"][a][k], 4) for k in keep} for a in ("d", "c")}
            cand["pairs"].append(dict(row, s=g.session))
            g.done += 1
        g.block = g.pair = None
        self.request(None)
        verdict, why = judge(cand["pairs"], cand["strikes"], cand["of"])
        if verdict:
            cand["status"], cand["reason"] = verdict, why
            self.note("%s %s: %s" % (WORDS[cand["layout"]], "kept" if verdict == "kept" else "not kept", why))
        if verdict == "kept":
            for c in g.record["candidates"]:
                if c["status"] == "pending":
                    c["status"], c["reason"] = "dropped", "another layout was kept first"
        self.save()


# ---- in words ----------------------------------------------------------------------------------------

def needed(n):
    """The pairs of the next look (of the last one, for a candidate already decided)."""
    return PAIRS if n <= PAIRS else PAIRS_MAX


def verdict(r):
    """(short result, the layout in use)."""
    if r.get("capped"):
        return "limited to %d fps, no change needed" % r["capped"], "default"
    cands = r.get("candidates")
    if cands is None:
        return "still watching", "default"
    for c in cands:
        if c["status"] == "kept":
            return "kept %s (%s)" % (WORDS[c["layout"]], c["reason"]), c["layout"]
    pending = [c for c in cands if c["status"] == "pending"]
    if pending:
        n = len(pending[0]["pairs"])
        return "testing %s (%d of %d pairs)" % (WORDS[pending[0]["layout"]], n, needed(n + 1)), "default"
    return "keeps all threads: nothing was clearly better", "default"


def details(r, cores=None):
    """One game's record with the statistics worked out: what `norn tune show --json` prints."""
    text, layout = verdict(r)
    cands = []
    for c in r.get("candidates") or []:
        cands.append({"layout": c["layout"], "words": WORDS[c["layout"]], "status": c["status"], "reason": c["reason"],
                      "cpus": c["cpus"], "pairs": len(c["pairs"]),
                      "pairs_needed": needed(len(c["pairs"]) + (c["status"] == "pending")),
                      "sessions": len({p["s"] for p in c["pairs"]}),
                      "result": compare(c["pairs"]) if c["pairs"] else None})
    kept = next((c for c in cands if c["status"] == "kept"), None)
    launch = next_launch(kept["layout"], kept["cpus"], cores) if kept and cores else None
    others = [{"scheduler": n, "verdict": verdict(v)[0]} for n, v in r.get("schedulers", {}).items()]
    return {"appid": r["appid"], "name": r["name"], "verdict": text, "layout": layout, "context": r["context"],
            "other_schedulers": others,
            "threads": r.get("threads"), "capped_fps": r.get("capped"), "candidates": cands,
            "next_launch": launch, "notes": r.get("notes", [])}


def report(d):
    """details() as plain sentences."""
    words = lambda n: "the kernel's own" if n == "none" else n
    out = ["%s (AppId %s)" % (d["name"], d["appid"]), "Result: %s" % d["verdict"],
           "CPU scheduler: %s" % words(d["context"].get("sched", "none"))]
    out += ["Under the scheduler %s: %s" % (words(o["scheduler"]), o["verdict"]) for o in d["other_schedulers"]]
    t = d["threads"]
    if t:
        out.append("Threads: %d, of which %d usually busy (%d at peaks); %.1f CPUs of work." %
                   (t["threads"], t["busy"], t["busy_p90"], t["used"]))
        if t["busiest"]:
            out.append("Busiest thread: %s, %d %% of one CPU (main thread %d %%)." %
                       (t["busiest"], t["busiest_share"] * 100, t["main_share"] * 100))
        out.append("Cores: busy threads shared a physical core %d %% of the time, %d %% changed CPU between looks; "
                   "other programs used %.1f CPUs%s." % (t["shared"] * 100, t["moved"] * 100, t["other"],
                                                         "; about %d MHz" % t["mhz"] if t["mhz"] else ""))
    for c in d["candidates"]:
        out.append("Tried or considered: %s: %s%s" % (c["words"], c["status"], " (%s)" % c["reason"] if c["reason"] else ""))
        s = c["result"]
        if s:
            out.append("  %d of %d pairs in %d sessions: 1%% lows %+.0f %% (likely %+.0f to %+.0f), frame pacing "
                       "%+.0f %%, stutters %d against %d, average %+.0f %%." %
                       (s["pairs"], c["pairs_needed"], c["sessions"], (s["low1"] - 1) * 100, (s["low1_range"][0] - 1) * 100,
                        (s["low1_range"][1] - 1) * 100, (s["jitter"] - 1) * 100, s["stutters_candidate"],
                        s["stutters_default"], (s["fps"] - 1) * 100))
            if s["aborted"]:
                out.append("  %d of them were cut short, the layout being far slower, and count as the worst." % s["aborted"])
    if d["next_launch"]:
        out.append("For the next start, so that the game also sizes its thread pools for it: norn game %s --cores %s "
                   "(this ends live tuning for the game)." % (d["appid"], d["next_launch"]))
    return "\n".join(out)
