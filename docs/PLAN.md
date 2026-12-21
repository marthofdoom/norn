# Plan

Goal: console-like priority for games on a Linux desktop that may also run VMs and containers.
Consistency comes first: steady frame times and stable clocks beat higher peaks. Norn works with Feral
GameMode, adds what it lacks, and will profile games to keep only the settings that help.

## Phase 1: priority and companions (code written, first real-game test pending)
- Memory and video-memory protection, CPU weight, out-of-memory order.
- Companion apps, automatic GameMode registration, and a window to manage them.
- Disk priority was tried and dropped: the real-time I/O class under mq-deadline can hold back all other I/O on
  the same disks. It returns only if profiling shows disk contention hurting games.

## Phase 2: Game Mode
Switched on when a game starts and undone when it exits.
Done (settings in `/etc/norn.conf`, re-read by the root service within seconds of a change):
- Real game versus launcher: a mod-manager tree counts only while a game program runs; GameMode registration
  and a game-active signal file follow that.
- L3 cache: whole cache for games, a few ways for background work (resctrl).
- CPU: system services and background apps on a few cores; guests only if asked.
- Pause chosen background jobs and resume them afterwards. Guests are never paused.
- Health tab in the window (read-only, "Intentional" marks).
- Non-Steam shortcut names.
- In-app switches for the core split, the cache split and pausing, through a small root D-Bus service
  (`norn-control`) that accepts only `GetStatus` and `SetFeature(core_split|cache_split|pause, on)`, authorises
  with polkit and stores only `/var/lib/norn/<uid>.switches`. The helper applies changes mid-game and reports
  what is supported and applied in `/run/norn/<uid>.status`. Which jobs, cores and cache size are used stays in
  `/etc/norn.conf`.
- Tray icon: closing hides the window, a menu with the switches, one instance per user, optional start in the tray.

- RAM cache per game (code written, not tested with a real game): learns which 1 MiB pieces of a game's files (install folder,
  Proton prefix, Mod Organizer 2 mod, overwrite and stock game folders) become cached during play, using `cachestat()`, keeps a
  decaying score per piece in a private per-game profile, and reads the best ones back with read-ahead from a low-priority process
  in `gaming.slice` before the next start. It holds back a rotating 20% of the profile each launch to estimate the hit rate (an upper estimate),
  halves its budget for a hit rate under 30% over 3 sessions, and measures the wait on storage from `io.pressure` (halving the budget
  after 3 sessions of "not holding back"). Setting and "Forget" in a Cache tab. Software cannot choose what the L3 cache holds, only
  how it is shared, so the L3 part is the adaptive split below.
- Adaptive L3 split: with `BACKGROUND_CACHE_WAYS=auto` the background share moves between 1/16 and 1/4 of the ways from the occupancy
  counters (one way per 30 s at most, with a dead band, a 3 minute start-up grace, only while the whole cache is idle, and only with one L3 domain), and the numbers go to the status file and the Cache tab.

Next:
- GPU: full clocks or a fixed, sustainable clock. Raising the power limit is off by default.
- Norn never changes firmware settings or CPU clock limits.

## Phase 3: profiling
- Record: frame times (MangoHud), CPU per thread, L3 use and memory bandwidth, GPU load, clocks and video
  memory, disk latency, memory stalls.
- Explain: name the likely limit and show the evidence.
- Test: change one setting at a time over repeated runs of the same scene. Rank by 1% lows and frame-time
  variation first, average FPS last, and say "no clear difference" when that is the result.
- Remember: one profile per game, applied at launch. Suggestions need approval; nothing tunes itself mid-game.
- Measurement stays outside the game apart from MangoHud, which is off for anti-cheat games unless enabled.

## Phase 4: release
- Debian package and Flatpak window (0.1.0, built; untested with a real game). AMD first; Intel and NVIDIA are marked untested until someone tests them.
- CI runs the tests against a fake cgroup tree.

## Before each release
- Settings return to their original values after a normal exit, a game crash and a killed service.
- Guests stay responsive during a game.
