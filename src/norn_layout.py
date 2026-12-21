"""CPU topology from sysfs and the core layout of a game. No Qt and nothing outside the standard library, so
norn-run can use it. See docs/LAUNCH-RULES.md."""
# norn-managed-file
import os

ALL, PHYSICAL = "all", "physical"   # a layout is one of these or a number of physical cores (int)
WINE_MAX_CPUS = 64                  # the MAXIMUM_PROCESSORS Wine accepts in WINE_CPU_TOPOLOGY


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def parse_cpulist(text):
    """"0-3,8" -> {0,1,2,3,8}; bad or empty input gives an empty set."""
    out = set()
    try:
        for part in (text or "").split(","):
            if part.strip():
                a, _, b = part.partition("-")
                out.update(range(int(a), int(b or a) + 1))
    except ValueError:
        return set()
    return out


class Core:
    __slots__ = ("cpus", "l3", "l3_size", "performance")

    def __init__(self, cpus, l3, l3_size, performance):
        self.cpus, self.l3, self.l3_size, self.performance = cpus, l3, l3_size, performance


def topology(sys_root="/sys"):
    """(online CPUs, [Core] ordered by lowest CPU); ([], []) when sysfs does not tell."""
    base = sys_root + "/devices/system/cpu"
    online = parse_cpulist(_read(base + "/online"))
    pcores = parse_cpulist(_read(sys_root + "/devices/cpu_core/cpus"))     # Intel hybrid: the P cores
    if not pcores:
        caps = {c: _read("%s/cpu%d/cpu_capacity" % (base, c)) for c in online}
        if all(v and v.isdigit() for v in caps.values()) and caps:
            top = max(int(v) for v in caps.values())
            pcores = {c for c, v in caps.items() if int(v) == top}
    cores, seen = [], set()
    for c in sorted(online):
        if c in seen:
            continue
        d = "%s/cpu%d" % (base, c)
        sib = parse_cpulist(_read(d + "/topology/thread_siblings_list")) & online
        if c not in sib:
            return set(), []
        seen |= sib
        l3, size = None, 0
        for i in range(8):
            if _read("%s/cache/index%d/level" % (d, i)) == "3":
                l3 = frozenset(parse_cpulist(_read("%s/cache/index%d/shared_cpu_list" % (d, i))))
                s = (_read("%s/cache/index%d/size" % (d, i)) or "").upper().rstrip("K")
                size = int(s) if s.isdigit() else 0
                break
        cores.append(Core(sorted(sib), l3, size, not pcores or c in pcores))
    return online, cores


def preference(cores, count=0):
    """The order in which a limited layout takes cores: performance cores first, then the largest L3 (the larger
    die of a two-die CPU), and within a die the first two cores last. Those two are where the helper's core split
    keeps background work by default (BACKGROUND_CPUS=auto), and core 0 also takes interrupts. Of two equal dies,
    one without those cores comes first when count cores fit in it."""
    first = sorted(cores, key=lambda c: c.cpus[0])[:2]
    busy = {c.l3 for c in first}
    free = {c.l3 for c in cores if c.l3 not in busy
            and count <= sum(1 for x in cores if x.l3 == c.l3 and x.performance)}
    low = {min(c.cpus) for c in first}
    return sorted(cores, key=lambda c: (not c.performance, -c.l3_size, c.l3 not in free,
                                        min(c.l3) if c.l3 else 0, c.cpus[0] in low, c.cpus[0]))


def plan(layout, online, cores, allowed=None):
    """(CPU set for the affinity, WINE_CPU_TOPOLOGY value) for a layout, or None when nothing should be changed:
    the layout is "all", it would not restrict anything, something else already restricted the CPUs, or Wine could
    not express it."""
    if not cores or layout == ALL:
        return None
    if allowed is not None and set(allowed) != set(online):
        return None                                             # taskset and the like: the user's choice stands
    if layout == PHYSICAL:
        groups = [[c.cpus[0]] for c in cores]
    elif type(layout) is int and 0 < layout < len(cores):
        groups = [c.cpus for c in preference(cores, layout)[:layout]]
        groups.sort()
    else:
        return None
    cpus = [x for g in groups for x in g]
    if len(cpus) >= len(online) or len(cpus) > WINE_MAX_CPUS or max(cpus) >= len(online):
        return None             # Wine rejects a CPU number that is not below the number of online CPUs
    if all(len(g) == 2 for g in groups):
        head = "%ds" % len(groups)          # "s": the list is in pairs of SMT siblings
    else:
        head = "%d" % len(cpus)
    return set(cpus), "%s:%s" % (head, ",".join(map(str, cpus)))


def choose_layout(appid, online, cores):
    """The automatic choice for a game, used when nothing is set for it. It does not decide anything yet: a later
    version replaces the body (with measurements); callers only rely on getting a layout back."""
    return ALL


def valid(layout):
    return layout in (ALL, PHYSICAL) or (type(layout) is int and layout > 0)
