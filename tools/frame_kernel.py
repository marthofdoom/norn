# norn-managed-file
"""EXPERIMENTAL, for development only: frame times guessed from kernel events, used by frame-capture.sh and
frame-analyze.py. Norn itself does not use it: it measures from the game's own frametime trace (norn_framelog.py).
Nothing is loaded into the game or reads its memory.

It owns a tracefs instance of its own, filtered to the threads of the game's processes, with two events:
  gpu_scheduler/drm_sched_job_queue   a GPU job queued, in the context of the submitting thread
  syscalls/sys_enter_ioctl            filtered in the kernel to the dma-buf sync file import, which Mesa does once
                                      per present when the compositor has no explicit sync
A frame time is the interval between two present markers where those exist, otherwise between two bursts of GPU
submissions of the game's main submitting thread. The kernel sees no present, so a guess can be wrong by a whole
factor; it is only believed when it agrees with Wine's own frame counter."""
import collections
import math
import os
import re
import shutil

import norn_framelog as fl

IMPORT_SYNC_FILE = 0x40086203           # DMA_BUF_IOCTL_IMPORT_SYNC_FILE
BLOCK_S = 4.0                           # events are judged in stretches of this length
PAUSE_GAP = fl.PAUSE_GAP
MIN_CONFIDENCE, MAX_DIFF, MIN_WINDOWS = 0.8, 0.03, 10
MIN_EVENTS = 8
MAX_SUBMITS = 32                        # more submissions per marker than this: the markers are not the presents
READ_LIMIT = 8 << 20                    # bytes taken from the pipe in one pass
MAX_PENDING = 200000                    # events waiting for their block; more is treated as lost
BUFFER_KB = 512                         # per CPU

# the end of the fields before the event name: -TID [CPU] flags TIMESTAMP:  (the thread name before it may hold anything)
HEAD = r"-(\d+)\s+(?:\(\s*[\d-]+\)\s+)?\[\d+\]\s+(?:\S+\s+)?(\d+\.\d+): "
JOB_RE = re.compile(HEAD + r"drm_sched_job_queue: .*?ring=([^,\s]+),.*?client_id:(\d+)")
IOCTL_RE = re.compile(HEAD + r"sys_(?:enter_)?ioctl[(:].*?cmd: (?:0x)?([0-9a-fA-F]+)")
LOST_RE = re.compile(r"\[LOST (?:(\d+) )?EVENTS\]")


def parse_line(line):
    """("J", t, tid, client, ring) / ("I", t, tid, cmd) / ("L", number lost) / None."""
    if "drm_sched_job_queue" in line:
        m = JOB_RE.search(line)
        return ("J", float(m.group(2)), int(m.group(1)), int(m.group(4)), m.group(3)) if m else None
    if "ioctl" in line:
        m = IOCTL_RE.search(line)
        return ("I", float(m.group(2)), int(m.group(1)), int(m.group(3), 16)) if m else None
    if "LOST" in line:
        m = LOST_RE.search(line)
        return ("L", int(m.group(1) or 1)) if m else None
    return None


def median(values):
    s = sorted(values)
    return s[len(s) // 2] if s else 0.0


def share_near(values, lo, hi):
    """The part of the values within [lo, hi] times their median."""
    if not values:
        return 0.0
    m = median(values)
    return sum(1 for v in values if lo * m <= v <= hi * m) / len(values)


def split_gap(gaps):
    """(threshold, ratio of the two groups' geometric means) splitting the gaps between submissions into gaps inside a
    frame and between frames (Otsu on the logarithms), or (None, 1). Very long gaps are cut so stutters do not decide."""
    s = sorted(gaps)
    cap = 2 * s[len(s) * 95 // 100]        # the 95th percentile is between frames for up to 12 submissions a frame
    logs = [math.log(max(min(g, cap), 1e-6)) for g in s]
    total, n, left, best = sum(logs), len(logs), 0.0, (0.0, None, 1.0)
    for i in range(1, n):
        left += logs[i - 1]
        a, b = left / (i), (total - left) / (n - i)
        score = i * (n - i) * (b - a) ** 2
        if score > best[0] and logs[i] > logs[i - 1]:
            best = (score, math.exp((logs[i] + logs[i - 1]) / 2), math.exp(b - a))
    return best[1], best[2]


def repeats(gaps):
    """How strongly the sequence of gaps repeats with a period of 2 to 8 (0 = not at all). A repeating pattern of
    unequal gaps means several submissions per frame."""
    n = len(gaps)
    mean = sum(gaps) / n
    var = sum((g - mean) ** 2 for g in gaps) / n
    if n < 24 or mean <= 0 or math.sqrt(var) / mean < 0.1:
        return 0.0
    return max(sum((gaps[i] - mean) * (gaps[i + k] - mean) for i in range(n - k)) / ((n - k) * var) for k in range(2, 9))


def burst_frames(times):
    """(frame end times, confidence 0..1) from the submission times of one thread. The last burst of the input is never
    returned: it may not be complete yet."""
    gaps = [b - a for a, b in zip(times, times[1:]) if b - a <= PAUSE_GAP]
    if len(gaps) < MIN_EVENTS - 1:
        return [], 0.0
    theta, ratio = split_gap(gaps)
    if theta is not None and ratio >= 3 and sum(1 for g in gaps if g > theta) >= 0.08 * len(gaps):
        ends, sizes, size = [], [], 0
        for i, t in enumerate(times):
            size += 1
            if i + 1 < len(times) and times[i + 1] - t > theta:
                ends.append(t)
                sizes.append(size)
                size = 0
        if len(ends) >= 4 and sum(sizes) / len(sizes) >= 1.5:
            mode = collections.Counter(sizes).most_common(1)[0][1] / len(sizes)
            frames = [b - a for a, b in zip(ends, ends[1:]) if b - a <= PAUSE_GAP]
            conf = min(1.0, ratio / 6) * share_near(frames, 0.5, 1.8) * (0.5 + 0.5 * mode)
            if conf >= 0.6:
                return ends, conf
    conf = share_near(gaps, 0.6, 1.6)
    if repeats(gaps) >= 0.5 or median(gaps) < 0.001:
        conf = min(conf, 0.4)              # a pattern inside the "frames", or a rate no game has
    return times[:-1], conf


class Detector:
    """Feed parsed events; keeps Stats and a confidence. One per game session."""

    def __init__(self):
        self.reset()
        self.lost = 0
        self.blocks = self.bad_blocks = 0
        self.upto = 0.0                 # everything before this time has been judged
        self.saw_jobs = False

    def reset(self):
        self.jobs, self.marks = [], []
        self.stats = fl.Stats(counts=True)
        self.method = None              # "marker" or "bursts"
        self.last = None                # end of the previous frame
        self.start = None               # start of the current block
        self.newest = 0.0
        self.conf_sum, self.conf_n = 0.0, 0

    def feed(self, ev):
        if ev is None:
            return
        if ev[0] == "L":
            self.lose(ev[1])
            return
        t = ev[1]
        if ev[0] == "J":
            if not ev[4].startswith(("gfx", "comp")):
                return                  # page table updates and copies, queued by the kernel on the game's behalf
            self.saw_jobs = True
            self.jobs.append((t, ev[2], ev[3], ev[4].startswith("gfx")))
        elif ev[3] == IMPORT_SYNC_FILE:
            self.marks.append((t, ev[2]))
        else:
            return
        self.newest = max(self.newest, t)
        if self.start is None:
            self.start = t
        if len(self.jobs) + len(self.marks) > MAX_PENDING:
            self.lose(len(self.jobs) + len(self.marks))

    def lose(self, n):
        """Events are missing: nothing pending is judged and the interval across the hole is not a frame."""
        self.lost += n
        self.blocks += 1
        self.bad_blocks += 1
        if self.start is not None:
            for sec in range(int(self.start), int(self.newest) + 2):
                self.stats.counts[sec] = None
        self.jobs, self.marks = [], []
        self.last = self.start = None

    def advance(self, final=False):
        """Judge every complete block (with final, also what is left)."""
        while self.start is not None and self.newest - self.start >= BLOCK_S + 0.5:
            self.judge(self.start + BLOCK_S)
        if final and self.start is not None:
            self.judge(self.newest + 1)
            self.jobs, self.marks, self.start = [], [], None

    def take(self, times, conf):
        for t in times:
            if self.last is not None:
                dt = t - self.last
                if 0 < dt <= PAUSE_GAP:
                    self.stats.add(dt, t)
                    self.conf_sum += conf
                    self.conf_n += 1
            self.last = t

    def judge(self, end):
        self.jobs.sort()
        self.marks.sort()
        jobs = [j for j in self.jobs if j[0] < end]
        marks = [m for m in self.marks if m[0] < end]
        rest_jobs, rest_marks = self.jobs[len(jobs):], self.marks[len(marks):]
        self.blocks += 1
        by_tid = collections.Counter(m[1] for m in marks)
        if by_tid and by_tid.most_common(1)[0][1] >= max(MIN_EVENTS, len(jobs) / MAX_SUBMITS):
            top = by_tid.most_common(2)
            if self.method == "bursts":             # exact markers showed up: what was guessed before is dropped
                self.stats, self.last, self.conf_sum, self.conf_n = fl.Stats(counts=True), None, 0.0, 0
            self.method = "marker"
            times = [t for t, tid in marks if tid == top[0][0]]
            gaps = [b - a for a, b in zip(times, times[1:]) if b - a <= PAUSE_GAP]
            conf = 0.97 * share_near(gaps, 0.33, 3.0)
            if len(top) > 1 and top[1][1] >= 0.5 * top[0][1]:
                conf *= 0.5             # two threads present about equally often: which one is the game?
            self.take(times, conf)
        elif self.method != "marker":
            times, conf, held = self.bursts(jobs)
            if times:
                self.method = "bursts"
                self.take(times, conf)
            rest_jobs = held + rest_jobs
        self.upto = end
        self.jobs, self.marks = rest_jobs, rest_marks
        left = [e[0] for e in (self.jobs[:1] + self.marks[:1])]
        self.start = max(end, min(left)) if left else None

    def bursts(self, jobs):
        """(frame ends, confidence, jobs to keep for the next block) of the main thread of the main GPU client."""
        pool = [j for j in jobs if j[3]] or jobs
        if len(pool) < MIN_EVENTS:
            return [], 0.0, []
        clients = collections.Counter(j[2] for j in pool).most_common(2)
        mine = [j for j in pool if j[2] == clients[0][0]]
        tid = collections.Counter(j[1] for j in mine).most_common(1)[0][0]
        chosen = [j for j in mine if j[1] == tid]
        times, conf = burst_frames([j[0] for j in chosen])
        if len(clients) > 1 and clients[1][1] >= 0.5 * clients[0][1]:
            conf *= 0.5                 # two GPU clients about equally busy
        if not times:
            return [], 0.0, []
        held = [j for j in chosen if j[0] > times[-1]]
        if self.last is not None:
            times = [t for t in times if t > self.last]
        return times, conf, held

    def confidence(self):
        c = self.conf_sum / self.conf_n if self.conf_n else 0.0
        if self.blocks and self.bad_blocks > 0.02 * self.blocks:
            c *= 0.5
        return c

    def result(self):
        s = self.stats
        fps = lambda v: None if v is None else round(v, 2)
        return {"method": self.method, "confidence": round(self.confidence(), 3), "frames": s.frames,
                "duration_s": round(s.total, 1), "avg_fps": fps(s.frames / s.total if s.total else None),
                "low1_fps": fps(s.low(0.01)), "low01_fps": fps(s.low(0.001)), "stutters": s.stutters, "lost": self.lost}


# ---- the tracefs instance ---------------------------------------------------------------------

class Tracer:
    """One tracing instance of our own; the global trace buffer and other instances are never written.
    fake (tests): files are created on write and removing the instance removes its tree."""

    def __init__(self, root="/sys/kernel/tracing", name="norn-capture", fake=False):
        self.path = "%s/instances/%s" % (root, name)
        self.fake = fake
        self.fd = None
        self.rest = b""
        self.pids = set()

    def write(self, name, value, append=False):
        flags = os.O_WRONLY | (os.O_APPEND if append else os.O_TRUNC) | (os.O_CREAT if self.fake else 0)
        try:
            if self.fake:
                os.makedirs(os.path.dirname("%s/%s" % (self.path, name)), exist_ok=True)
            fd = os.open("%s/%s" % (self.path, name), flags, 0o600)
            try:
                os.write(fd, (value + "\n").encode())
            finally:
                os.close(fd)
            return True
        except OSError:
            return False

    def present(self):
        return os.path.isdir(self.path)

    def remove(self):
        """Remove the instance (the kernel disables its events). The kernel refuses while someone reads its pipe."""
        self.close()
        if not self.present():
            return True
        try:
            if self.fake:
                shutil.rmtree(self.path)
            else:
                os.rmdir(self.path)
            return True
        except OSError:
            return False

    def add_pids(self, tids):
        new = sorted(set(tids) - self.pids)
        if new and self.write("set_event_pid", "\n".join(map(str, new)), append=True):
            self.pids.update(new)
        return not (set(new) - self.pids)

    def create(self, tids, ioctls=(IMPORT_SYNC_FILE,), extra=()):
        """A fresh instance tracing the given threads. False (and nothing left behind) if it cannot be set up.
        The thread filter is in place before any event is enabled: without it every process would be traced."""
        if not tids or not self.remove():
            return False
        try:
            os.mkdir(self.path, 0o700)
        except OSError:
            return False
        ok = self.write("trace_clock", "mono") and self.write("options/event-fork", "1") and self.add_pids(tids)
        self.write("buffer_size_kb", str(BUFFER_KB))
        flt = " || ".join("cmd == 0x%x" % c for c in ioctls)
        ok = ok and self.write("events/syscalls/sys_enter_ioctl/filter", flt)
        ok = ok and self.write("events/gpu_scheduler/drm_sched_job_queue/enable", "1")
        if ok:
            self.write("events/syscalls/sys_enter_ioctl/enable", "1")      # without it bursts still work
            for e in extra:
                self.write("events/%s/enable" % e, "1")
            ok = self.write("tracing_on", "1")
        if ok:
            try:
                if self.fake:
                    os.close(os.open(self.path + "/trace_pipe", os.O_WRONLY | os.O_CREAT, 0o600))
                self.fd = os.open(self.path + "/trace_pipe", os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                ok = False
        if not ok:
            self.remove()
        return ok

    def read(self):
        """The complete lines waiting in the pipe (at most READ_LIMIT bytes per call)."""
        if self.fd is None:
            return []
        parts, size = [self.rest], 0
        while size < READ_LIMIT:
            try:
                b = os.read(self.fd, 65536)
            except OSError:
                break
            if not b:
                break
            parts.append(b)
            size += len(b)
        data = b"".join(parts)
        cut = data.rfind(b"\n") + 1
        data, self.rest = data[:cut], data[cut:]
        if len(self.rest) > 65536:
            self.rest = b""
        return data.decode("utf-8", "replace").splitlines()

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        self.rest, self.pids = b"", set()


# ---- which processes are the game -------------------------------------------------------------

def find_games(proc="/proc", uid=None):
    """{appid: (start time of the reaper, set of thread ids of its tree)} of the user's Steam launches. Reads the process
    list and thread ids; the arguments (which are part of a process's memory) only of Steam's reaper, never the game's."""
    info, reapers = {}, []
    try:
        names = os.listdir(proc)
    except OSError:
        return {}
    for n in names:
        if not n.isdigit():
            continue
        d = "%s/%s" % (proc, n)
        try:
            if uid is not None and os.stat(d).st_uid != uid:
                continue
            with open(d + "/stat", "rb") as f:
                head, tail = f.read().rsplit(b")", 1)
            fields, argv = tail.split(), []
            ppid, start = int(fields[1]), int(fields[19])
            if head.split(b"(", 1)[1] == b"reaper":
                with open(d + "/cmdline", "rb") as f:
                    argv = f.read(65536).decode("utf-8", "replace").split("\0")
        except (OSError, ValueError, IndexError):
            continue
        info[int(n)] = ppid
        if "SteamLaunch" in argv and any(a.endswith("/reaper") for a in argv[:2]):
            for a in argv:
                if a.startswith("AppId=") and a[6:].isdigit() and len(a) < 30:
                    reapers.append((int(a[6:]), start, int(n)))
                    break
    kids = collections.defaultdict(list)
    for pid, ppid in info.items():
        kids[ppid].append(pid)
    out = {}
    for appid, start, pid in reapers:
        tids, todo, seen = set(), list(kids[pid]), set()
        while todo:
            p = todo.pop()
            if p in seen:
                continue
            seen.add(p)
            todo.extend(kids[p])
            try:
                tids.update(int(t) for t in os.listdir("%s/%d/task" % (proc, p)) if t.isdigit())
            except OSError:
                pass
        if tids:
            old = out.get(appid, (0, set()))
            out[appid] = (max(start, old[0]), tids | old[1])
    return out


# ---- the comparison with Wine's frame counter --------------------------------------------------

class WineWindows:
    """Collects fps lines with the time they were read and turns them into windows on the monotonic clock."""

    def __init__(self):
        self.lines = {}             # counter -> [(tick, fps)]
        self.offset = None          # monotonic - tick: the smallest seen, the least delayed read

    def add(self, line, now):
        p = fl.parse_fps_line(line)
        if p is None or p[0] is None:
            return
        tick, key, fps = p
        self.offset = now - tick if self.offset is None else min(self.offset, now - tick)
        self.lines.setdefault(key, []).append((tick, fps))

    def windows(self):
        """[(start, end, fps)] of the counter with the most lines. Its first line is dropped: it has no start."""
        if not self.lines:
            return []
        rows = max(self.lines.values(), key=len)
        return [(a[0] + self.offset, b[0] + self.offset, b[1]) for a, b in zip(rows[1:], rows[2:])
                if 1.0 < b[0] - a[0] < 5.0]


def compare(counts, windows):
    """(windows used, our average, Wine's average) over the Wine windows whose every second we counted."""
    used, ours, wine, span = 0, 0.0, 0.0, 0.0
    for a, b, fps in windows:
        frames, ok = 0.0, b > a
        for sec in range(int(a), int(b) + 1):
            part = min(b, sec + 1) - max(a, sec)
            if part <= 0:
                continue
            n = counts.get(sec)
            if n is None:
                ok = False
                break
            frames += n * part
        if ok and frames > 0:           # a stretch without frames of ours is a pause on both sides or not comparable
            used += 1
            ours += frames
            wine += fps * (b - a)
            span += b - a
    return used, ours / span if span else None, wine / span if span else None


def judge(summary, comparison):
    """(believed, reason in words) of a result from kernel events."""
    if summary.get("confidence", 0) < MIN_CONFIDENCE:
        return False, "the frames could not be told apart reliably"
    used, ours, wine = comparison
    if used >= MIN_WINDOWS and wine:
        if abs(ours - wine) / wine > MAX_DIFF:
            return False, "does not agree with Wine's frame counter (%.1f against %.1f fps)" % (ours, wine)
        return True, "agrees with Wine's frame counter"
    if summary.get("method") == "marker":
        return True, "from present markers; no Wine counter to compare with"
    return False, "no Wine frame counter to check against"
