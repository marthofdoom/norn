<!-- norn-managed-file -->
# Live tuning

Does a game get steadier frames with another CPU layout? Norn can find out per game while you play. It has not yet been
confirmed with a real game.

`norn tune watch|auto|off` (or the Launch page, or `TUNE=` in `/etc/norn.conf`):

- `watch` (default): observes and shows what it would try. Changes nothing.
- `auto`: tries layouts in short trials and keeps one only when it is clearly better.
- `off`.

`norn tune` lists what was learned, `norn tune show ID [--json]` one game, `norn tune reset ID` forgets it.

## What it needs

- Frame times of every frame: `norn-run` in the game's launch options, frame measuring on, and a Proton with the
  `frametime` debug channel. With only Wine's average frame rate nothing is ever decided.
- One game running, in a cgroup of its own that the root helper accepts: a Steam game scope (Steam Deck), or a group
  under `gaming.slice` holding Steam's reaper (desktop; Steam itself shares it there, so it is limited too in a trial).

Everything is read from outside the game: `/proc/PID/task/*/{stat,schedstat}`, `/proc/PID/status`, `/proc/stat`, sysfs
and the frame log. Nothing is attached to the game, loaded into it or read from its memory.

## Layouts

`default` (all threads), `cores` (one thread per physical core), `nobg` (without the cores the core split keeps
background work on; only while that split is applied), `l3` (one L3 cache group, on CPUs with several). None leaves a
game fewer than 4 CPUs. A layout is not tried when the thread data makes it pointless (more busy threads than twice its
CPUs, more work than 85 % of them, busy threads that never share a core, a game that hardly runs on the background
cores), and the reason is shown.

A layout of your own for the game (or for all games) in `norn game` / the Launch page, `taskset` in the launch options,
or an affinity set by anything else turns tuning off for it. A `WINE_CPU_TOPOLOGY` written into Steam's launch options
by hand is not seen.

## Trials

Nothing happens in the first 3 minutes. Then a pair of 30 s blocks, default and candidate in random order, at most every
3 minutes and 6 times a session (the candidate runs a sixth of the time at most). The first 8 s of a block are not
measured. A pair is thrown away when a block has under 300 frames or less than 90 % of its time covered by frames
(loading, pause), when the two average frame rates differ by more than 1.35 times or the CPU work by more than 1.6 times
(another scene, alt-tab, focus lost), when both sit at a frame limit, or when the layout did not take effect. These
filters treat both blocks alike, so they cannot favour either.

A frame limit (three steady windows within 1.2 % of a usual limit, lows near the average, no stutters) is reported as
"limited to N fps, no change needed" and nothing is tried; it is looked at again next session.

## Decision

Measures per block: 1 % low, frame pacing (mean difference of neighbouring frame times over their mean) and stutters.
For each pair `log(low1_c / low1_d)`, `log(pacing_d / pacing_c)` and `stutters_d - stutters_c` are formed. The test is
Wilcoxon's signed-rank test with its exact distribution. Within a pair the order of the arms is random, so if the layout
makes no difference every difference is as likely positive as negative, whatever the frame times look like or how the
scene drifts; that is all the test assumes.

No peeking: a candidate is judged for being better once, after exactly 18 valid pairs (at least 3 sessions, as one gives
6). It is kept when at least one measure has both a median improvement of at least 5 % (1 % low), 10 % (pacing) or 30 %
fewer stutters, and a one-sided p below 0.02 / 9 (Bonferroni: up to 3 candidates, 3 measures, so at most 2 % false
changes per game), and nothing else suffers: median average frame rate at least 98 %, 1 % low at least 98 %, pacing at
least 95 %, stutters at most 1.1 times plus 2. Anything else means the default.

Ending early only ever rejects, which cannot add false changes: after 6 pairs with the 1 % low more than 9 % worse and
p < 0.05, or after 3 trials in which the candidate ran under 75 % of the default's frame rate (under 60 % ends the block
at once).

A decision holds until the game's build, the Proton version or the CPU changes, or `norn tune reset`. A kept layout is
applied from the 4th minute of each session while frames arrive.

Simulated rates (`python3 tests/tune_sim.py 500`) are a check of the method, not of real games. Improvements of about
10 % are often missed: the 1 % low is noisy.

## The request and the cpuset

The watcher writes `$XDG_RUNTIME_DIR/norn/tune-request` ("LAYOUT PID") and refreshes it every 3 s. The root helper
accepts only the three layout names and a process of yours; the CPUs and the cgroup are its own findings. A request older
than 12 s means default, so a watcher that dies leaves the default within about 17 s. It acts only with `TUNE=auto` and a
game active. The original `cpuset.cpus` is recorded first and put back at the end of the game, on stop, after a crash and
by `norn --reset`.

A scope has `cpuset.cpus` only when every group above it enables the cpuset controller. The helper enables it where it is
off and turns it off again after the game (but leaves the levels the core split uses while that is applied).

What systemd does with this:

- The kernel only allows top-down enabling, and refuses to disable a controller that a child group has enabled
  ([cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html), "Enabling and Disabling").
- `user@.service` delegates `pids memory cpu`, not cpuset
  ([unit](https://github.com/systemd/systemd/blob/v257/units/user%40.service.in)).
- systemd asks for cpuset only for units with `AllowedCPUs` or `AllowedMemoryNodes`
  ([cgroup.c](https://github.com/systemd/systemd/blob/v257/src/core/cgroup.c), `unit_get_cgroup_mask`), and when it sets
  up a group again it writes `+` or `-` for every controller it knows
  ([cgroup-setup.c](https://github.com/systemd/systemd/blob/v257/src/shared/cgroup-setup.c), `cg_enable_everywhere`).
  So a `daemon-reload` or a unit starting nearby can turn cpuset off again. The layout is then lost, which is the default;
  the helper enables it at its next pass, and the watcher checks `cpuset.cpus.effective` and throws the pair away.
- systemd's [delegation rules](https://systemd.io/CGROUP_DELEGATION/) ask others not to write attributes of groups it
  created. Norn does (as for its core split and the scopes protection), and relies only on the above being harmless.

Read from systemd 257's source; not tried on a Steam Deck.
