"""Simulated games with a known truth for the live tuner's statistics: frame times are generated per block, as long as
the measured part of a real one, and go through the real block_metrics, pair_ok and judge in the tuner's own order
(candidate after candidate, trials cut short, strikes, both looks, early rejection). Not simulated: sessions, frame
limits and layouts that do not take effect. "python3 tests/tune_sim.py [runs]" prints the rates for every scenario."""
import math
import multiprocessing
import random
import sys

import _path  # noqa: F401
import norn_tune as nt

SPAN = float(nt.BLOCK - nt.DISCARD)     # measured seconds of a block
FPS = 60.0


def frames(rng, scene, hitch=1.6, stutter=0.001, cost=1.0, noise=0.08, loading=0.0, cap=None, dips=0.0):
    base = cost * scene / FPS
    out, total = [], 0.0
    length = SPAN * (1 - loading)
    start = stop = -1.0
    if dips and rng.random() < dips:            # a stretch of 2 to 10 s at a third of the frame rate, in either arm
        stop = rng.uniform(2, 10)
        start = rng.uniform(0, SPAN - stop)
        stop += start
    while total < length:
        if cap:
            dt = max(1 / cap, base * 0.5) * math.exp(rng.gauss(0, 0.004))
        else:
            dt = base * math.exp(rng.gauss(0, noise))
            r = rng.random()
            if r < stutter:
                dt *= 3
            elif r < stutter + 0.03:        # the slow tail: what the 1 % low is made of
                dt *= hitch * math.exp(rng.gauss(0, 0.05))
            if start <= total < stop:
                dt *= 3
        out.append(dt)
        total += dt
    return out


def block(rng, scene, **kw):
    return nt.block_metrics(frames(rng, scene, **kw), SPAN, 3.0)


def cut_short(times, default_fps):
    """The tuner's abort: looked at every 3 s from 9 s into the measured part, over the last 8 s."""
    ends, t = [], 0.0
    for dt in times:
        t += dt
        ends.append(t)
    for at in range(9, int(SPAN) + 1, 3):
        recent = [dt for dt, end in zip(times, ends) if at - 8 < end <= at]
        if len(recent) > 30 and len(recent) / sum(recent) < nt.ABORT_FPS * default_fps:
            return True
    return False


# name: (how the candidate differs, options of the game)
TEN, QUARTER = {"hitch": 1.45}, {"hitch": 1.25}
SCENARIOS = {
    "equal": ({}, {}),
    "noisy": ({}, {"wobble": 0.12, "noise": 0.2}),
    "drifting": ({}, {"drift": 0.06}),
    "loading": ({}, {"loading_share": 0.4}),
    "equal, dips 5 %": ({}, {"dips": 0.05}),
    "equal, dips 10 %": ({}, {"dips": 0.10}),
    "equal, dips 20 %": ({}, {"dips": 0.20}),
    "10 % better lows": (TEN, {}),
    "10 %, dips 5 %": (TEN, {"dips": 0.05}),
    "10 %, dips 10 %": (TEN, {"dips": 0.10}),
    "10 %, dips 20 %": (TEN, {"dips": 0.20}),
    "25 % better lows": (QUARTER, {}),
    "25 %, loading": (QUARTER, {"loading_share": 0.4}),
    "15 % worse lows": ({"hitch": 1.85, "stutter": 0.003}, {}),
    "slower average": ({"hitch": 1.25, "cost": 1.06}, {}),
}


def run(seed, change, game, candidates=1, of=None, limit=100):
    """("kept", "rejected" or "undecided", whether the first look's cut-off ended a candidate): `candidates` are tried
    one after another, each judged as one of `of` (default: of those), with at most `limit` pairs started each."""
    rng = random.Random(seed)
    scene = [1.0]

    def one(extra):
        scene[0] *= math.exp(rng.gauss(0, game.get("drift", 0.0)))
        here = scene[0] * math.exp(rng.gauss(0, game.get("wobble", 0.04)))
        loading = 0.5 if rng.random() < game.get("loading_share", 0.0) else 0.0
        return frames(rng, here, noise=game.get("noise", 0.08), loading=loading, dips=game.get("dips", 0.0), **extra)

    result, cut = "rejected", False
    for _ in range(candidates):
        pairs, strikes, tries, verdict, why = [], 0, 0, None, ""
        while verdict is None and tries < limit:
            tries += 1
            order = ["d", "c"]
            rng.shuffle(order)
            m, aborted = {}, False
            for a in order:
                times = one(change if a == "c" else {})
                if a == "c" and m.get("d") and cut_short(times, m["d"]["fps"]):
                    aborted = True
                    break
                m[a] = nt.block_metrics(times, SPAN, 3.0)
            if aborted:
                strikes += 1
                pairs.append({"abort": 1})
            elif m["d"] and m["c"]:
                if m["c"]["fps"] < nt.BAD_FPS * m["d"]["fps"]:
                    strikes += 1
                if nt.pair_ok(m["d"], m["c"]):
                    pairs.append(m)
            verdict, why = nt.judge(pairs, strikes, of or candidates)
        cut = cut or (why == "no clear improvement" and len(pairs) == nt.PAIRS)
        if verdict == "kept":
            return "kept", cut
        if verdict is None:
            result = "undecided"
    return result, cut


def rate(name, runs, tried=1, of=None, first=0, cutoff=True):
    """(part kept, part undecided, part ended by the cut-off at the first look)."""
    change, game = SCENARIOS[name]
    old = nt.MIN_GAIN
    nt.MIN_GAIN = old if cutoff else 0.0
    try:
        got = [run(first + i, change, game, tried, of) for i in range(runs)]
    finally:
        nt.MIN_GAIN = old
    return (sum(r == "kept" for r, _ in got) / runs, sum(r == "undecided" for r, _ in got) / runs,
            sum(c for _, c in got) / runs)


def table():
    """(label, scenario, candidates tried, candidates the level is shared by, cut-off on)."""
    rows = [(name, name, 1, 1, True) for name in SCENARIOS]
    rows += [("equal, 2 tried", "equal", 2, 2, True), ("equal, 3 tried", "equal", 3, 3, True),
             ("equal, dips 20 %, 3", "equal, dips 20 %", 3, 3, True), ("10 %, one of 3", "10 % better lows", 1, 3, True),
             ("equal, no cut-off", "equal", 1, 1, False), ("10 %, no cut-off", "10 % better lows", 1, 1, False)]
    return rows


def _row(job):
    (label, name, tried, of, cutoff), runs, first = job
    return label, tried, of, rate(name, runs, tried, of, first, cutoff)


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 50
    jobs = [(row, n, 10000 * (row[2] - 1)) for row in table()]
    print("%d runs each; cut: ended at the first look as \"under %d %% gain\"" % (n, round((nt.MIN_GAIN - 1) * 100)))
    with multiprocessing.Pool() as pool:
        for label, tried, of, (kept, open_, cut) in pool.imap(_row, jobs):
            print("%-22s tried %d of %d  kept %5.1f %%  undecided %5.1f %%  cut %5.1f %%"
                  % (label, tried, of, kept * 100, open_ * 100, cut * 100), flush=True)
