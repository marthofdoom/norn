"""Simulated games with a known truth for the live tuner's statistics: frame times are generated per block and go
through the real block_metrics, pair_ok and judge, in the tuner's own order (candidate after candidate, strikes, early
rejection). "python3 tests/tune_sim.py [runs]" prints the rates for every scenario."""
import math
import multiprocessing
import random
import sys

import _path  # noqa: F401
import norn_tune as nt

SPAN = 10.0         # measured seconds per simulated block: fewer frames than real, so noisier than real
FPS = 60.0


def block(rng, scene, hitch=1.6, stutter=0.001, cost=1.0, noise=0.08, loading=0.0, cap=None):
    base = cost * scene / FPS
    out, total = [], 0.0
    pause = SPAN * loading
    while total < SPAN - pause:
        if cap:
            dt = max(1 / cap, base * 0.5) * math.exp(rng.gauss(0, 0.004))
        else:
            dt = base * math.exp(rng.gauss(0, noise))
            r = rng.random()
            if r < stutter:
                dt *= 3
            elif r < stutter + 0.03:        # the slow tail: what the 1 % low is made of
                dt *= hitch * math.exp(rng.gauss(0, 0.05))
        out.append(dt)
        total += dt
    return nt.block_metrics(out, SPAN, 3.0)


# name: (how the candidate differs, options of the game)
SCENARIOS = {
    "equal": ({}, {}),
    "noisy": ({}, {"wobble": 0.12, "noise": 0.2}),
    "drifting": ({}, {"drift": 0.06}),
    "loading": ({}, {"loading_share": 0.4}),
    "10 % better lows": ({"hitch": 1.45}, {}),
    "25 % better lows": ({"hitch": 1.25}, {}),
    "15 % worse lows": ({"hitch": 1.85, "stutter": 0.003}, {}),
    "slower average": ({"hitch": 1.25, "cost": 1.06}, {}),
    "better, loading": ({"hitch": 1.25}, {"loading_share": 0.4}),
}


def run(seed, change, game, candidates=1, limit=60):
    """"kept", "rejected" or "undecided" after at most `limit` pairs per candidate."""
    rng = random.Random(seed)
    scene = [1.0]

    def one(extra):
        scene[0] *= math.exp(rng.gauss(0, game.get("drift", 0.0)))
        here = scene[0] * math.exp(rng.gauss(0, game.get("wobble", 0.04)))
        loading = 0.5 if rng.random() < game.get("loading_share", 0.0) else 0.0
        return block(rng, here, noise=game.get("noise", 0.08), loading=loading, **extra)

    result = "rejected"
    for _ in range(candidates):
        pairs, strikes, tries, verdict = [], 0, 0, None
        while verdict is None and tries < limit:
            tries += 1
            order = ["d", "c"]
            rng.shuffle(order)
            m = {a: one(change if a == "c" else {}) for a in order}
            if m["d"] and m["c"]:
                if m["c"]["fps"] < nt.BAD_FPS * m["d"]["fps"]:
                    strikes += 1
                if nt.pair_ok(m["d"], m["c"]):
                    pairs.append(m)
            verdict = nt.judge(pairs, strikes)[0]
        if verdict == "kept":
            return "kept"
        if verdict is None:
            result = "undecided"
    return result


def rate(name, runs, candidates=1, first=0):
    change, game = SCENARIOS[name]
    got = [run(first + i, change, game, candidates) for i in range(runs)]
    return got.count("kept") / runs, got.count("undecided") / runs


def _row(job):
    name, runs, candidates, first = job
    return name, candidates, rate(name, runs, candidates, first), runs


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 300
    jobs = [(name, n, 1, 0) for name in SCENARIOS] + [("equal", n, 3, 10000)]
    with multiprocessing.Pool() as pool:
        for name, candidates, (kept, open_), runs in pool.imap(_row, jobs):
            print("%-18s candidates %d  kept %5.1f %%  undecided %5.1f %%  (%d runs)"
                  % (name, candidates, kept * 100, open_ * 100, runs), flush=True)
