# Norn

Gives games on a Linux desktop first call on memory, CPU and video memory, and lets you list
"companion" apps (for example a sim dashboard or an overlay tool) that should be treated like the game.
It works with Feral GameMode and does not replace it.

Unofficial. Not affiliated with or endorsed by Feral Interactive.

> Early development. See [docs/PLAN.md](docs/PLAN.md) for what is planned.

In Norse myth the Norns decide what each being is given. This one decides which programs get the hardware.

## What it does

- A small root service protects the memory that Steam, its games and your desktop session are using,
  so other programs are swapped out first. If you run virtual machines or containers under Proxmox,
  their memory is protected too. Without Proxmox this part does nothing.
- The protected memory includes Steam's page cache (file data it has read), not just program memory.
- While a Steam game runs, the same service raises the CPU weight of your user's groups. Guests get CPU
  weight 300 (default 100). On kernels with the `dmem` controller it also protects video memory.
- Guests started from a terminal inherit the desktop apps' out-of-memory score (600); the service sets those
  back to 0, selecting them by control group, not by name.
- A user service (the watcher) registers running Steam games and your companion apps with GameMode and
  moves the companions into `gaming.slice`, where Steam and games already live.
- Systemd drop-ins put Steam in `gaming.slice`, make other desktop apps the first to be killed when memory
  runs out, and keep the desktop session in memory.
- A sysctl file makes the kernel start reclaiming memory earlier. When zram swap is active it also prefers
  swap over dropping file cache; without zram only the reclaim setting is installed.
- On systems with an AMD GPU the installer writes the `[gpu]` section of `/etc/gamemode.ini`, because
  GameMode reads that section only from `/etc`. If there are several AMD cards, the one with the most video
  memory is used. Card numbers can change between boots, so re-run the installer if you add or swap GPUs.
- A Steam tree that holds a mod-manager launcher (Mod Organizer 2, Vortex; the list can be extended) counts as a
  running game only while a real game program runs under it, not while only the launcher, Wine/Proton plumbing
  or a modding tool (xEdit, DynDOLOD, LOOT, Nemesis ...) is up. Only active games are registered with GameMode.
- Game mode (optional, off until you ask): while a game is active the root service can keep system services and
  background apps on a few CPUs, hold them to a small part of the L3 cache, and freeze jobs you name. All of it is
  undone when the game ends. See "Game mode" below.
- Non-Steam shortcuts show their real name, read from Steam's `shortcuts.vdf`.
- The window (PyQt6) has a "Games" tab (what is in `gaming.slice`, the state of both services, the companion
  list) and a "Health" tab: a read-only check of Resizable BAR, VRR, services, GameMode, `/dev/ntsync`,
  `vm.max_map_count`, swap, L3 allocation support and the game mode settings, plus CPU boost, idle states,
  governor and disk schedulers as information only. An Attention row can be ticked "Intentional" (saved in
  `~/.config/norn/health.json`) and then shows as "OK (intentional)". Norn never changes these settings.

## Requirements

Linux with systemd and cgroup v2, Steam, GameMode (`gamemoded`), Python 3, `python3-dbus`, `python3-pyqt6`.
Games' video-memory protection needs a kernel with `dmem` cgroup support; without it that
step is skipped. The installer checks for missing packages and names them; it does not install them.

## Install

```
sudo ./install.sh        # root part; run from your own account, it uses the id sudo gives it
sudo ./install.sh --game-mode   # the same, and turns game mode on (see below)
./install.sh --user      # per-user part, no sudo
```

The root part installs `/usr/local/sbin/norn`, the template unit `norn@.service` (started
as `norn@<your uid>.service`), a sysctl file, `/etc/norn.conf` (every game mode feature off) and, if an AMD GPU
is present, `/etc/gamemode.ini`.
The user part installs into `~/.local/lib/norn`, `~/.local/bin`, `~/.config/systemd/user` and
`~/.local/share/applications`, and enables `norn-watch.service`.

The installer never overwrites a file it did not write: it skips it, says so, and exits non-zero. The
exception is a user systemd drop-in with exactly the same settings as ours, which is replaced by the marked
copy. A failed step is named in the final message and the service is only enabled when both the helper and
its unit were written by the installer.

## Game mode

The watcher touches `$XDG_RUNTIME_DIR/norn/game-active` every few seconds while a real game is active and removes
it otherwise. The root service treats it as "a game is running" only if it is a regular file (not a symlink)
younger than 15 seconds; it never reads its content. This also decides when the CPU weight is raised.

Settings live in `/etc/norn.conf`, which the root service reads **only when it starts** (restart
`norn@<uid>.service` after editing). It is parsed against a fixed list of keys and never run as a script. The file
is refused (everything off, with a log line) unless it is a regular file owned by root and not writable by group
or others. Unknown keys and bad values are logged once and ignored; the default is off.

| Key | Values | Meaning |
|---|---|---|
| `CORE_SPLIT` | `on` / `off` | Write `cpuset.cpus` of `system.slice` and your `app.slice` and `background.slice` to the background CPUs. Child groups, `gaming.slice`, `session.slice` and kernel threads are never touched. |
| `BACKGROUND_CPUS` | `auto` or a list like `0-1,16-17` | `auto` is the first 2 physical cores with their SMT siblings, and only on a CPU with at least 6 physical cores in one L3 domain; otherwise it logs "unsupported" and does nothing. A list must be online and leave at least 4 CPUs for games. |
| `SPLIT_GUESTS` | `on` / `off` (default `off`) | Also move `qemu.slice` and `lxc` to the background CPUs. Off: guests keep all their CPUs. |
| `CACHE_SPLIT` | `on` / `off` | Needs `CORE_SPLIT=on` and a CPU with L3 allocation (`cat_l3`). Creates two resctrl groups: `norn-game` (the whole cache) with the threads of `gaming.slice` and `session.slice`, and `norn-background` (the lowest ways) on the background CPUs. Only L3 lines are written, never memory bandwidth. If another tool already uses resctrl, Norn leaves it alone. |
| `BACKGROUND_CACHE_WAYS` | `auto` or a number | `auto` is 1/8 of the ways, at least 2 and at least the CPU's minimum. |
| `PAUSE` | `"system:a.service user:b.service"` | Units to freeze while a game is active and thaw afterwards. Empty by default. Only units directly under `system.slice`, or your `app.slice` / `background.slice`, are considered. A list of known core services (`systemd-*`, D-Bus, SSH, network, display managers, audio, polkit, storage, Proxmox, QEMU, LXC, Norn and others) is refused; the list cannot be complete, so choose units with care. Stopping a paused unit can wait for its stop timeout, and units with `WatchdogSec` must not be listed (a frozen unit would be killed by its watchdog). |

`sudo ./install.sh --game-mode` installs the file with `CORE_SPLIT=on` and `CACHE_SPLIT=on` (`SPLIT_GUESTS=off`,
`PAUSE` empty). A plain install never changes an existing `/etc/norn.conf`; `--game-mode` changes only one that
carries the installer's mark.

Every change is recorded in `/run/norn/<uid>.state` before it is made and put back by one restore path: when the
game ends, on stop, when the service starts (after a crash) and in `ExecStopPost` (`norn --reset`). Frozen units are
thawed first, whatever else fails; `--reset` also thaws every unit listed in `PAUSE`. A `cpuset.cpus` group that held the background list with no record of Norn (state lost) is cleared at start and by `--reset`; a group whose original was empty is restored with an empty line, or with the full online CPU list where the kernel refuses that. A `cpuset.cpus` value is
restored only if it still holds what Norn wrote. Groups without a `cpuset.cpus` file (the cpuset controller is not enabled there) are logged once and left alone. To undo everything by hand: set the features to `off`, restart the
service (or run `sudo /usr/local/sbin/norn --reset <uid>`), or remove `/etc/norn.conf`.

After upgrading the root part, run `./install.sh --user` too: the CPU weight now follows the watcher's
game-active signal, so an old watcher would leave it at the default. Norn raises the signal only when a game
process of the tree is inside `gaming.slice`; a game started outside it gets no game mode.

## Uninstall

```
sudo ./install.sh uninstall
./install.sh --user uninstall
```

Only files the installer wrote are removed (including a marked `/etc/norn.conf`). Your companion list (`~/.config/norn/companions.json`)
is kept. The reclaim and swap settings return to normal at the next boot.

## Limits

- One gaming user per machine is supported: the guest settings the root service changes are shared state.
- Early version. Developed on Debian with KDE Plasma, Steam and an AMD GPU; other setups are untested.
- The GameMode GPU file is written only for AMD (`amdgpu`) cards. Other GPUs are left alone.
- Disk priority is not handled yet.
- Game mode: during a game, background programs (and guests, if `SPLIT_GUESTS=on`) have fewer CPUs and a smaller
  share of the L3 cache and are slower; paused jobs make no progress and resume afterwards. Guests keep all their
  CPUs and share the L3 cache unless `SPLIT_GUESTS` is on. The L3 split needs a CPU with cache allocation
  (`cat_l3` in `/proc/cpuinfo`; some AMD and Intel server and desktop parts) and a kernel with resctrl.
- Launcher detection works from process names; a tool not in the built-in list counts as a game until you add it
  to `~/.config/norn/launchers.json` as `{"launchers": [], "ignore": []}` (names like `MyTool.exe`, `*` allowed in `ignore`).
- Flatpak Steam: game names are read, but its games get no priority yet.
- Non-Steam shortcuts have no game name on disk and show as "Non-Steam game (AppId N)"; Steam games with no
  manifest in any library show as "Steam game (AppId N)".
- A companion rule that names only an interpreter (python, bash, java, wine ...) is refused. For script apps
  use the script's path; path rules also match the script argument.
- Name rules match whole names only, so "Overlay" does not match `overlay-pw`. When a typed name matches
  nothing running but something similar is running, the window offers those programs, and an entry that is
  not running shows "not running (similar: ...)".
- The root service writes cgroup files directly. On stop (and in `ExecStopPost`, which also covers a kill)
  it puts back what it wrote: memory protection and CPU weight of the user groups go to the defaults (0 and
  100), and guest values go back to what they were when it first changed them (kept in
  `/run/norn/<uid>.state`). The `dmem` controller it enables on the parent groups stays enabled.
- Moving a companion into `gaming.slice` uses a transient systemd unit; the app is not restarted, and it
  stays there until it exits.

## Tests

`python3 -m unittest discover -s tests` runs without root, cgroups or D-Bus; `tests/run_all.sh` runs the test
modules in parallel (a few seconds). `tests/gui_smoke.py` checks
the window headless (`QT_QPA_PLATFORM=offscreen`) and needs PyQt6.

## Licence

GPL-3.0-or-later. See [LICENSE](LICENSE).
