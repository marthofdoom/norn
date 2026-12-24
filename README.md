<p align="center"><img src="assets/io.github.marthofdoom.norn.svg" width="128" alt="Norn icon"></p>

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
  their memory is protected too. Without Proxmox this part does nothing. The part kept unprotected for the rest of the system
  is 8 GiB, or a quarter of RAM when that is less (so a machine with 8 GB still protects 6 GB; 32 GB and above are unchanged).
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
  undone when the game ends. The window has a "Game mode" group with one checkbox per feature. See "Game mode" below.
- Non-Steam shortcuts show their real name, read from Steam's `shortcuts.vdf`.
- The watcher can learn which files a game loads and read them into memory before the next start (on by default, nothing
  learned leaves your computer). See "RAM cache per game".
- The window (PyQt6) has four tabs: "Games" (the game mode switches, what is in `gaming.slice`, the state of both
  services, the companion list), "Cache" (what was learned per game, and frame results), "Launch" (see "Launch
  options") and "Health": a read-only check of Resizable BAR, VRR, services, GameMode, `/dev/ntsync`,
  `vm.max_map_count`, swap, L3 allocation support and the game mode settings, plus CPU boost, idle states,
  governor and disk schedulers as information only. An Attention row can be ticked "Intentional" (saved in
  `~/.config/norn/health.json`) and then shows as "OK (intentional)". Norn never changes these settings.

## Launch options

The **Launch** page (or `norn-options list`) shows each game's Steam launch options and the line that adds `norn-run`
to them. Nothing is written until you click Apply, only while Steam is closed, with a backup and a Restore button.
Non-Steam shortcuts and Flatpak Steam are shown but not written. `norn-run` is set up by `norn-setup --user` (package)
or `./install.sh --user`; both also provide the `norn-options` command.

`norn-run %command%` applies a game's core layout (all threads by default) and, if switched on, records its frame
rate (see "Frame times"). Nothing chooses a core layout by itself yet: an automatic choice is planned. It starts the game unchanged if anything goes wrong. The Health page reports BORE, NTsync and, for running
games, what is actually in effect. Rules and sources: [docs/LAUNCH-RULES.md](docs/LAUNCH-RULES.md).

## Requirements

Linux with systemd and cgroup v2, Steam, GameMode (`gamemoded`), Python 3, `python3-dbus`, `python3-gi`,
`python3-pyqt6`, and polkit (`polkitd`) for the switches in the window.
Games' video-memory protection needs a kernel with `dmem` cgroup support; without it that
step is skipped. The installer checks for missing packages and names them; it does not install them.

## Install

There are three ways: the Debian package (recommended on Debian, Ubuntu and derivatives), the Flatpak (the window and tray
only) and `install.sh` from the source. This is an early version: memory protection and
frame times have run with two games so far, GTA V Enhanced on a Steam Deck and Starfield on a desktop ([what has been tried](#limits)).

### Proton for frame times

Norn does not need a particular Proton, except for exact frame times (1% and 0.1% lows, stutters). Those come from
[GE-Proton11-19-merismus](https://github.com/marthofdoom/proton-ge-custom/releases/tag/GE-Proton11-19-merismus), an unofficial
GE-Proton build with a frame-time interface. With it, every Proton game is measured **with no launch option**. Please do not
report problems with that build to GE or Valve.

GE's own releases don't have the interface and won't get it: GE
[declined it](https://github.com/GloriousEggroll/proton-ge-custom/pull/1164) because it would have to be kept stable for good.
Other Proton versions give average frame rates only, where they report them, and need `norn-run` in the launch options.

Wine's precise log times are wrong once the PC has been up for more than 10.67 days (time asleep not counted). This only
matters for measuring without the interface. The build above has the fix, and GE has accepted it, so it should be in
GE-Proton releases after GE-Proton11-19. Until then, a reboot helps.

### With Merismus (3D sound for headphones)

[Merismus](https://github.com/marthofdoom/hrtf-linux) is a separate, optional project; Norn works without it. The build above
is named after it because it also contains Windows spatial audio changes.

- **Merismus switched on for everything** (tray icon): games need no launch option for it, with any Proton.
- **Games that use Windows spatial audio,** such as GTA V Enhanced, also need no option with the build above: it detects
  Merismus when Merismus offers 7.1 (`layout = "auto"` or `"7.1"`). Without Merismus, for example on real surround speakers,
  add `PROTON_SPATIAL_AUDIO_OBJECTS=128` in front of the launch options. Other Protons play some of these games' sounds on
  the wrong channels; a fix is [proposed to GE](https://github.com/GloriousEggroll/proton-ge-custom/pull/1171).

### Debian package

`norn_0.3.0-1_all.deb` (build it with `packaging/build-deb.sh OUTDIR`) contains everything: the root service
(`norn@UID`), the switches service with its D-Bus and polkit files, the watcher, the window (`/usr/bin/norn`), the tray
icon, the desktop and AppStream files, the icons and `/etc/norn.conf` (a conffile, every game mode feature off). Programs are
in `/usr/libexec/norn`, units in `/usr/lib/systemd`, D-Bus and polkit files in `/usr/share`.

**Installing it changes nothing about how the system behaves.** No service is enabled, no sysctl or GameMode file is
written, no systemd drop-in is active. (The switches service is only started by D-Bus when the window asks, and it refuses
any user who has not been set up.) D-Bus and polkit are reloaded, never restarted. Dependencies: `python3`, `python3-pyqt6`,
`python3-dbus`, `python3-gi`, `polkitd`, `systemd` and a D-Bus system bus; `gamemode` is only recommended, because the
priority, memory protection and window work without it (only the GameMode registration does nothing); so is
`python3-pyqt6.qtsvg`, which draws the tray icon from its own file (Qt's SVG plugin is the fallback).

```
sudo apt install ./norn_0.3.0-1_all.deb
sudo norn-setup YOURNAME                # enables norn@UID, writes the sysctl file and /etc/gamemode.ini (only if absent or ours)
sudo norn-setup YOURNAME --game-mode    # the same, and turns the core split and cache split on in /etc/norn.conf
norn-setup --user                       # as yourself: the watcher service, the systemd drop-ins and ~/.local/bin/norn-run
```

Setup is a command and not a systemd preset because a preset can only enable units, cannot install the per-user drop-ins and
is applied silently by `preset-all`; a command is explicit, reports what it did and has an exact undo. Setup never overwrites
a file it did not write (it names it and exits non-zero). `sudo norn-setup --undo` and `norn-setup --user --undo` reverse it
exactly: services disabled, marked files removed, the game mode lines in `/etc/norn.conf` put back to off. Removing the package
runs the root undo; purging also removes `/etc/norn.conf` and the `/var/lib/norn/*.switches` files that match the strict
format. Run `norn-setup --user --undo` before removing the package (a package cannot clean your home directory; if you
do not, `~/.local/bin/norn-run` stays and simply starts your games unchanged). Your
companion list and other settings in `~/.config/norn` are always kept, and so are the frame results in
`~/.local/state/norn/frames` and, in `~/.local/share/norn`, the original launch lines and the backups of
`localconfig.vdf`.

`norn-setup --game-mode` edits `/etc/norn.conf`, which is a conffile: a later upgrade of the package that changes the shipped file makes `apt` ask whether to keep your version (keep it, and look at the new shipped file in `/usr/share/norn/norn.conf` for new keys); an upgrade that does not change it asks nothing.

Upgrading the package restarts the root services that were running (`norn@UID`, the switches service) after reloading the
units. A watcher already running in your session keeps the old code until you run `systemctl --user restart norn-watch` or log
in again: a package never restarts user services by itself.

Switching over from `install.sh`: remove that install first, then install the package. `norn-setup` refuses to run (and
`--undo` touches nothing) while any file of an `install.sh` installation is still there (`/etc/systemd/system/norn@.service`,
`/usr/local/sbin/norn`, `~/.config/systemd/user/norn-watch.service`, `~/.local/lib/norn`), says which, and prints the removal
step; removing or purging the package leaves the shared files alone in that case. `sudo ./install.sh uninstall` also removes
`/etc/norn.conf`, so the package then installs its own without a prompt. If you kept an edited `/etc/norn.conf` (for example
with `--game-mode` on), `apt` asks whether to keep your version: answer with keep (`N`) to keep it, and note that `norn-setup`
only changes a copy that carries the marker line.

```
sudo ./install.sh uninstall             # from the source folder you installed from
./install.sh --user uninstall           # as yourself
sudo apt install ./norn_0.3.0-1_all.deb
sudo norn-setup YOURNAME && norn-setup --user
```

### Flatpak

`io.github.marthofdoom.norn` (build: `flatpak-builder --default-branch=stable --repo=repo build packaging/flatpak/io.github.marthofdoom.norn.yml`, then
`flatpak build-bundle --runtime-repo=https://dl.flathub.org/repo/flathub.flatpakrepo repo norn.flatpak io.github.marthofdoom.norn stable`, so the
bundle names the `stable` branch and where to fetch the runtime; KDE runtime
6.11 and `com.riverbankcomputing.PyQt.BaseApp` 6.11) is **only the window and the tray icon**. It asks for no filesystem or host access of its own
(the KDE runtime adds a read-only view of `kdeglobals` and talks to `org.kde.KGlobalSettings`, `org.kde.kconfig.notify` and
`com.canonical.AppMenu.Registrar`) and cannot watch games: that needs the background part from the .deb or `install.sh`. Without it the window says so. With it,
the window reads what the Games, Cache and Health tabs show, the frame results and the per-game status included, from the
watcher's session-bus service `io.github.marthofdoom.norn.Watch` (read-only methods, plus two narrow writes: the companion list, and the cache settings or forgetting a game; only the same user may call
them), and the switches still go to `io.github.marthofdoom.norn.Control` on the system bus. Permissions: Wayland and X11
fallback, IPC, and talking to the tray watcher and the notification service (the Watch name needs no entry: an app may talk to
every name under its own id). "Choose executable" uses only the file name from the portal, and "Start in the tray at login"
uses the Background portal. Not available in the Flatpak: marking Health rows "Intentional", and the Launch tab, which
says it needs the installed version (the sandbox cannot see Steam's settings).

Security note for the Flatpak: any program that is allowed to talk to the watcher's `io.github.marthofdoom.norn.Watch` service on
your session bus can read the game list, the process list, the frame results and the per-game status, and can change the companion list and the cache settings. The
watcher only checks that the caller is the same user; it cannot tell the window from another program of that user. A sandboxed
app reaches the service only when it is granted the name, but any program that has full session-bus access (every normal,
unsandboxed program of yours, and Flatpak apps with `--socket=session-bus`) can reach it too.

### install.sh (from the source)

```
sudo ./install.sh        # root part; run from your own account, it uses the id sudo gives it
sudo ./install.sh --game-mode   # the same, and turns game mode on (see below)
./install.sh --user      # per-user part, no sudo
```

The root part installs `/usr/local/sbin/norn`, the template unit `norn@.service` (started
as `norn@<your uid>.service`), a sysctl file, `/etc/norn.conf` (every game mode feature off) and, if an AMD GPU
is present, `/etc/gamemode.ini`. It also installs the switches service (see "Switches in the window"):
`/usr/local/libexec/norn-control`, `/etc/systemd/system/norn-control.service`,
`/usr/local/share/dbus-1/system-services/io.github.marthofdoom.norn.Control.service`,
`/etc/dbus-1/system.d/io.github.marthofdoom.norn.Control.conf` and
`/usr/local/share/polkit-1/actions/io.github.marthofdoom.norn.policy`. D-Bus is told to reload its configuration
(never restarted) and polkit is reloaded (it does not notice an actions directory created after it started). The
service itself starts on demand and is not enabled; a running `norn-control` is stopped after an upgrade so the new code
is used, and D-Bus starts it again on the next call.
The user part installs into `~/.local/lib/norn`, `~/.local/bin`, `~/.config/systemd/user`,
`~/.local/share/applications` (`io.github.marthofdoom.norn.desktop`; the older `norn-gui.desktop` is removed if Norn
wrote it) and `~/.local/share/icons/hicolor/scalable/apps` (the app icon and two tray marks), and enables
`norn-watch.service`.

The installer never overwrites a file it did not write: it skips it, says so, and exits non-zero. The
exception is a user systemd drop-in with exactly the same settings as ours, which is replaced by the marked
copy. A failed step is named in the final message and the service is only enabled when both the helper and
its unit were written by the installer.

## Steam Deck (early test version)

**Untested on real hardware.** For SteamOS 3.9 or later, without a window. In a terminal, as your normal user (set a
password with `passwd` first if you never did):

```
curl -fsSL https://github.com/marthofdoom/norn/releases/download/v0.3.0/deck-install.sh | bash
```

(The address names a version on purpose: GitHub's `releases/latest` skips pre-releases, and all releases so far are.)

It asks a few questions, shows what it will do, and then:

- installs Norn's services (system files in `/var/lib/norn-app` and `/etc`, using `sudo`; the read-only system partition
  stays as it is) and your own part in `~/.local` and `~/.config`;
- if you say yes to it, downloads the patched Proton build `GE-Proton11-19-merismus` and makes it Steam's default (only
  Steam's default entry changes, with a backup; Steam has to be closed, and in Gaming Mode it is stopped and started for you);
- sets the three SD card options in `/etc/norn.conf` as you answered.

Options go after `bash -s --`, for example `... | bash -s -- --yes --no-proton`. To update or remove it:

```
/var/lib/norn-app/deck-install.sh update
/var/lib/norn-app/deck-install.sh --uninstall
```

Uninstalling keeps your own settings. Details, all options and what is kept: [docs/DECK-INSTALL.md](docs/DECK-INSTALL.md).

## Game mode

The watcher touches `$XDG_RUNTIME_DIR/norn/game-active` every few seconds while a real game is active and removes
it otherwise. The root service treats it as "a game is running" only if it is a regular file (not a symlink)
younger than 15 seconds; it never reads its content. This also decides when the CPU weight is raised.

Settings live in `/etc/norn.conf`, which the root service re-reads within a few seconds of a change (mtime, inode,
size or ctime, so a changed owner or mode is noticed too) and applies mid-game; a feature that is switched off is put back by the same restore step as at game end.
It is parsed against a fixed list of keys and never run as a script. The file
is refused (everything off, with a log line) unless it is a regular file owned by root and not writable by group
or others, or if it is missing: then every feature is off, whatever the switches say. Unknown keys and bad values are
logged once and ignored; the default is off.

| Key | Values | Meaning |
|---|---|---|
| `CORE_SPLIT` | `on` / `off` | Write `cpuset.cpus` of `system.slice` and your `app.slice` and `background.slice` to the background CPUs. Child groups, `gaming.slice`, `session.slice` and kernel threads are never touched. |
| `BACKGROUND_CPUS` | `auto` or a list like `0-1,16-17` | `auto` is the first 2 physical cores with their SMT siblings, and only on a CPU with at least 6 physical cores in one L3 domain; otherwise it logs "unsupported" and does nothing. A list must be online and leave at least 4 CPUs for games. |
| `SPLIT_GUESTS` | `on` / `off` (default `off`) | Also move `qemu.slice` and `lxc` to the background CPUs. Off: guests keep all their CPUs. |
| `CACHE_SPLIT` | `on` / `off` | Needs `CORE_SPLIT=on` and a CPU with L3 allocation (`cat_l3`). Creates two resctrl groups: `norn-game` (the whole cache) with the threads of `gaming.slice` and `session.slice`, and `norn-background` (the lowest ways) on the background CPUs. Only L3 lines are written, never memory bandwidth. If another tool already uses resctrl, Norn leaves it alone. |
| `BACKGROUND_CACHE_WAYS` | `auto` or a number | A number is a fixed count of ways and never changes. `auto` starts at 1/8 of the ways (at least 2 and at least the CPU's minimum) and then adapts, see "The L3 split that adapts". |
| `PAUSE` | `"system:a.service user:b.service"` | Units to freeze while a game is active and thaw afterwards. Empty by default. Only units directly under `system.slice`, or your `app.slice` / `background.slice`, are considered. A list of known core services (`systemd-*`, D-Bus, SSH, network, display managers, audio, polkit, storage, Proxmox, QEMU, LXC, Norn and others) is refused; the list cannot be complete, so choose units with care. Stopping a paused unit can wait for its stop timeout, and units with `WatchdogSec` must not be listed (a frozen unit would be killed by its watchdog). |

`sudo ./install.sh --game-mode` installs the file with `CORE_SPLIT=on` and `CACHE_SPLIT=on` (`SPLIT_GUESTS=off`,
`PAUSE` empty). A plain install never changes an existing `/etc/norn.conf`; `--game-mode` changes only one that
carries the installer's mark.

Every change is recorded in `/run/norn/<uid>.state` before it is made and put back by one restore path: when the
game ends, on stop, when the service starts (after a crash) and in `ExecStopPost` (`norn --reset`). Frozen units are
thawed first, whatever else fails; `--reset` also thaws every unit listed in `PAUSE`. A `cpuset.cpus` group that held the background list with no record of Norn (state lost) is cleared at start and by `--reset`; a group whose original was empty is restored with an empty line, or with the full online CPU list where the kernel refuses that. A `cpuset.cpus` value is
restored only if it still holds what Norn wrote. While a game runs with `CORE_SPLIT` on, the helper enables the `cpuset` controller (`+cpuset` in `cgroup.subtree_control` of the root group, `user.slice`, `user-UID.slice` and `user@UID.service`), because stock systemd does not. It does not turn it off again at the end: disabling fails while any child group uses it, systemd manages the file itself, and an enabled controller with no limits costs nothing. Groups that still have no `cpuset.cpus` file are logged once and left alone, and the window says "cpuset controller not enabled" as the reason. To undo everything by hand: set the features to `off` (and remove `/var/lib/norn/<uid>.switches`), or remove
`/etc/norn.conf`; the helper puts everything back within a few seconds, or run `sudo /usr/local/sbin/norn --reset <uid>`.

After upgrading the root part, run `./install.sh --user` too: the CPU weight now follows the watcher's
game-active signal, so an old watcher would leave it at the default. Norn raises the signal only when a game
process of the tree is inside `gaming.slice`; a game started outside it gets no game mode.

## The L3 split that adapts

With `CACHE_SPLIT=on` and `BACKGROUND_CACHE_WAYS=auto` the helper reads the occupancy counters of resctrl (`llc_occupancy` and
`mbm_total_bytes` in `mon_data` of its own two groups, summed over the L3 domains; a value of "Unavailable" or "Error" counts as a bad
read). The game's share is the part of the cache background work does not hold. Background work gets one more way (up to 1/4 of
the ways) only when the game's occupancy stayed below 70% of its share for 60 s while all of the cache (both groups plus the default group, read from the top-level `mon_data`) was under 60% full, never in the first 3 minutes after the split is made, and gives one back (down to 1/16 of the ways, never below
the CPU's minimum) as soon as the game has been above 85% for 10 s; between 70% and 85% nothing changes, and there is at most one step
per 30 s. Only the background mask changes (one write; the game group always keeps the whole cache). If a write is refused the old mask stays,
and if even that cannot be written both groups are removed. Each change is logged with the numbers. Without monitoring support
(or after 5 unreadable reads in a row, or when the L3 size cannot be read from sysfs) the split stays at its default and says so once.
With more than one L3 domain (separate caches, as on some multi-chiplet or multi-socket CPUs) it does not adapt: the split stays at its default and says so once. The size of the cache is taken from the L3 in sysfs. Occupancy, share and
memory traffic of both groups are added to `/run/norn/<uid>.status` (and shown in the Cache tab). The numbers are not tested against a real
game yet.

## RAM cache per game

Norn can learn which parts of a game's files get loaded during a session (the whole session, from start to exit) and read them into memory before the next start. It is on by
default ("Learn games and preload their files" in the Cache tab) and needs no root.

What it learns. When a real game starts (the same detection as above), a separate process of the watcher lists the game's files: its
install folder, its Proton prefix and, when a Mod Organizer 2 process belongs to the same session, the mod, overwrite and stock game
folders named in its `ModOrganizer.ini` (`base_directory`, `%BASE_DIR%`, `Z:` and the prefix's drive letters are understood). Only regular
files owned by you are looked at, symlinks are never followed, and at most 600,000 files are used (real modlists have 260,000 to 350,000; for a game over the limit the rest is ignored, logged and shown in the Cache tab). With the
`cachestat()` system call (Linux 6.5 or newer) it checks which 1 MiB pieces of those files are in the page cache at the start, about 3 minutes
into the game and when the game exits. Pieces that became cached while the game ran are remembered with a score and a note whether
they were needed in the first 3 minutes. A piece that was cached at the first scan and is not in the profile is taken as a probable early read and starts with a lower score (0.4, own mark in the profile), but only after a cold start (under 25% of the game's pieces cached at the first scan; measured against the pieces in the profile, or without a profile against the smaller of the candidate pieces and RAM), at most as many as the preload budget or 20% of the profile cap allows (smaller files first, then shallower paths), and it is dropped after 3 launches in which it was observed unused (not cached at the first scan, not preloaded, not skipped); seeing it in the first scan again on a cold start resets its age. Preload order: confirmed early pieces, probable early pieces, then by score. The Cache tab shows guessed pieces apart from the learned size.
The child process starts as soon as the game (or its Mod Organizer 2) is seen, but the first scan still takes a while on a big modlist: pieces the game read before that scan finished are only guessed that way. Where Mod Organizer 2 opened first, the scan made then is the baseline. Files written during the session (saves, logs, caches) are not learned; a file whose size or modification time
changed is dropped from the profile. If `cachestat()` is missing or blocked the feature switches itself off and says why.

Where it is stored. `~/.local/state/norn/cache/` (mode 0700, files 0600, written atomically, one profile per game, at most about 48 MiB each,
corrupt files set aside as `.bad`), plus the setting in `~/.config/norn/cache.json`. A profile belongs to the Steam AppId (a shortcut's own identity) and, with
Mod Organizer 2, the instance folder, so each modlist has its own. Nothing leaves your computer. "Forget what was learned" in the Cache tab deletes one game's
profile; the setting off keeps what was learned but learns and preloads nothing.

What it does with it. When a game with a profile starts, or as soon as its Mod Organizer 2 instance opens, a low-priority process inside `gaming.slice`
(nice 19, the idle I/O class where the scheduler honours it) asks the kernel to read the best pieces ahead, early ones first, then by score, so the pages
are charged to `gaming.slice`. The budget is the smaller of your limit (a number of GiB, or automatic: at most 25% of RAM) and `MemAvailable` minus a reserve of the larger of
8 GiB and 15% of RAM and minus the memory the game still needs to reach its recorded peak (the anonymous memory of `gaming.slice`, sampled during the session), checked again about every 256 MiB. It pauses on memory or I/O pressure (`/proc/pressure` and the pressure of `gaming.slice`) and gives up if that
lasts 20 s; it skips pieces that are already cached and stops when the game exits. Memory is never locked, but the pages are charged to `gaming.slice`, whose memory is protected while the game runs, so the kernel does not take them back first. One read-ahead call
reads at most a few hundred KiB (512 KiB measured here), so a piece is requested in 128 KiB steps.

How it checks itself. `cachestat()` cannot tell whether a preloaded page was used. So on every launch a rotating 20% of the profile (each piece is held back once in five
launches) is not preloaded, and the 3 minute and exit scans show whether the game loaded it anyway. That fraction is the estimated hit rate. It is an upper estimate: the kernel reads ahead beside what the game asks for, so some pieces count as used that the game never needed.
Scores: a piece we did not observe (it was cached already, or we preloaded it) keeps its score. A piece we observed cold (held back, or beyond the budget) goes up by 1 (to at most 3) when the game loaded it and is halved when it did not, and is dropped below 0.3. In a simulation with 300 live and 700 dead pieces, 90% of the dead ones were gone after 10 launches and no live one was lost.
If the estimate stays below 30% over 3 sessions the budget is halved, and the window and the log say so. It also measures how long the game waited on storage:
the `total=` counters of `io.pressure` of the game's own cgroup (else `gaming.slice`), over the first 3 minutes and the whole session. The value includes everything else that
waited in that group, and the preloader's own reads; nothing is subtracted. Under 2% of the time is "storage is not holding this game back", 2 to 10% "some waiting", above 10%
"storage is slowing loading". After 3 sessions of "not holding back" the budget for that game is halved too, but only sessions that had no preload and a mostly cold start count (a warm cache or our own preload would make any storage look fast). Missing files or counters that go backwards give "not measured yet". The
numbers shown are major page faults and bytes read in the first 3 minutes with and without preload, where both are known.

Limits. Software cannot choose what the L3 cache holds, only how it is shared between groups (above); this feature fills the page cache in RAM, not the CPU caches. It reads
files, so it can only help a game that is limited by loading them, and it can do nothing for a game limited by its engine. The files are listed as a stream and only those with cached or profiled pieces are kept. A whole session over 350,000 generated one-page files (real child, first scan and exit scan) took 97 MiB peak memory and about 21.5 s of CPU when 10% were cached at the start, and 108 MiB and 21.6 s of CPU with every file cached (a warm start adds no probable pieces). A full scan of 200,000 small files took about 4.3 s of CPU on the
development machine (three scans per session, in the low-priority process). It has not been tested with a real game.

## Frame times (experimental)

For games run through Proton, Norn can note per session the average frame rate, 1% and 0.1% low, stutters and length,
listed in the window's Cache tab, and shows them for a running game in `norn status` and `norn games`. It uses only
what Proton itself publishes: nothing of Norn's is loaded into or attached to the game, and nothing is read from its
memory. It is off until you tick "Measure frame rates" on the Launch page (or `norn set frame_times on`), and the
results are recorded by the watcher. Tried with the frame-time interface in GTA V Enhanced on a Steam Deck and Starfield on a desktop.

With a Proton that has the frame-time interface, every Proton game is measured, with no launch option: Norn creates a
folder in `/dev/shm` in which Proton keeps the present times, and reads it. Other Proton builds are measured only for
games whose launch options use `norn-run` and whose build is recognised, from what Wine writes when asked through
`WINEDEBUG`; a game whose own `WINEDEBUG` turns something on is not measured. For those:

- Every frame needs the `frametime` debug channel, which only Norn's patched GE-Proton builds have (see
  "Proton for frame times").
- Other Protons give Wine's `fps` lines where they report them: the average only.
- Otherwise, and for native Linux games: not measured.
- 1% low (0.1% low): the number of frames in the slowest 1% (0.1%) divided by the sum of their frame times. Stutter: a
  frame longer than twice the median of the 120 before it and at least 8 ms longer. Intervals over 1 s are pauses.
- With several windows: among those with enough frames and at least a tenth of the longest one's time, the one that
  drew the most frames since the last of them appeared counts, so that a launcher or a small later window does not.
- "preload" means files were preloaded during the session; "preload enabled" only that the setting was on.
- After 10.67 days up (sleep not counted) Wine's precise log times are wrong: reboot, or use a Proton with the fix.
- Developers: `tools/frame-times.py LOG [--mangohud FILE.csv]` judges a log. `tools/frame-capture.sh` and
  `tools/frame-analyze.py` are an experiment in guessing frames from kernel events; Norn does not use them.

## Switches in the window

The "Game mode" group at the top of the Games tab has one checkbox each for the core split, the cache split and
pausing jobs. Each shows its state: "off", "on, applies when a game starts", "active now", or why it cannot work
("this CPU has no cache allocation", "needs the core split", "no jobs listed in /etc/norn.conf", "root part not
installed" ...). A checkbox is disabled when the feature is unsupported, when there are no jobs to pause or when the
root part is missing. A change is never shown before the root service has accepted it: the box keeps its real value
and waits (disabled) while a request is pending, and goes back with a one-line message if the request is denied or fails.

How it works. `norn-control` is a small root program on the system bus (`io.github.marthofdoom.norn.Control`,
started by D-Bus when needed, gone after 60 s idle, hardened by its unit: no capabilities, no network, read-only
system, `/var/lib/norn` as its only writable path). It has exactly two methods:
`GetStatus()` (JSON for the caller's own uid, no authorisation) and `SetFeature(feature, on)` where `feature` is
exactly `core_split`, `cache_split` or `pause`. The caller's uid is the one the bus daemon reports, never an argument;
root and users without an enabled `norn@<uid>.service` are refused. `SetFeature` asks polkit
(`io.github.marthofdoom.norn.set-feature`, answered asynchronously so a password prompt never blocks `GetStatus`);
any polkit error or timeout counts as a denial. The only thing it stores is `/var/lib/norn/<uid>.switches`
(root-owned 0644 in a root-only directory, strict `KEY=on|off` lines for `CORE_SPLIT`, `CACHE_SPLIT`, `PAUSE`, written
atomically and fsynced). A switch overrides only the on/off of `CORE_SPLIT` and `CACHE_SPLIT` and whether the `PAUSE` list
is used; `BACKGROUND_CPUS`, `BACKGROUND_CACHE_WAYS`, `SPLIT_GUESTS` and the `PAUSE` list stay in `/etc/norn.conf`, which
`norn-control` never writes. No switches file means `/etc/norn.conf` decides; a corrupt or wrongly owned one is ignored and logged.

The helper writes `/run/norn/<uid>.status` (what is configured, supported and applied, and why not) when it changes and
touches it at least every 30 s; `GetStatus` adds the stored switches and says if the helper is not running or the file
is stale (older than 90 s). Support is probed without mounting or changing anything.

Who can flip switches: polkit's default for the action is "yes" for a user in an active local session and
administrator authentication for everyone else (inactive or remote sessions); a site can change that with a polkit rule.
The worst a local program running as you can do with this access is turn your own three features on or off, within
what the root-owned `/etc/norn.conf` already allows: slower background programs and frozen jobs (only the ones you
listed there, never core services) during a game, or the performance features off. It cannot choose cores, units,
cache size or paths, cannot touch another user, and cannot change any file other than your own switches file.
The service exits after 60 s without a call, but not while the window is open and polling (every 2 s); while the window
sits in the tray nothing polls it, so it can exit. A remote session of a user who also has an active local session may
not be asked for a password: polkit can treat such a request as coming from the active session. Rapid changes are
limited to one stored change per user per second ("try again"), and asking for the value already stored just succeeds.
Flatpak: the window needs `--system-talk-name=io.github.marthofdoom.norn.Control` (no other system bus access) to reach the service.

## Tray

When a system tray is available, closing the window hides it and Norn keeps running; the first time it shows one short
notification saying so (remembered in `~/.config/norn/ui.json`). A left click on the tray icon shows or hides the
window. The menu has Open, the three game mode switches (same state, pending and disabled behaviour as the checkboxes,
never shown before the root service accepts a change), "Start in the tray at login" and Quit. Quit is the only thing that
ends the app. The tooltip reads "Norn: no game running" or the names of the running games. Starting Norn again raises
the running window (a user-only socket in `$XDG_RUNTIME_DIR/norn`); `norn-gui --tray` waits up to 15 s for a tray (the panel may not be up yet at login), starts hidden when one
appears and shows the window otherwise. A tray that appears later is picked up within a few seconds. Once quitting, the tray icon goes away, the socket is closed and
requests to show the window are ignored. Without a tray, closing quits as before; if the tray disappears while the
window is hidden, the window is shown again. Logout ends the app cleanly.

While hidden, Norn refreshes every 15 s and only reads the names of the running games for the tooltip; the root service
is asked once each time the menu opens. "Start in the tray at login" (off by default) writes or removes
`~/.config/autostart/io.github.marthofdoom.norn.desktop` carrying the installer's mark; a file there that Norn did not
write is never touched. The tray mark follows the panel's brightness (the application palette's window text colour).

## Uninstall

```
sudo ./install.sh uninstall
./install.sh --user uninstall
```

Only files the installer wrote are removed (including a marked `/etc/norn.conf`, the switches service files and the
`/var/lib/norn/<uid>.switches` files that match the strict format; D-Bus is reloaded, not restarted). Your companion list (`~/.config/norn/companions.json`)
is kept, and so is everything else in `~/.config/norn` (the health marks, the launcher list, the window and cache settings). What the cache learned
(`~/.local/state/norn/cache`) and the frame results (`~/.local/state/norn/frames`) are kept too, as are the original
launch lines and the backups of `localconfig.vdf` in `~/.local/share/norn`; delete those folders by hand to remove them. The reclaim and swap settings return to normal at the next boot.

If any Steam launch options still name `norn-run`, the user uninstall leaves a pass-through script in its place so
those games still start; `norn-setup --user --undo` does the same. Use **Restore all** on the Launch page first to remove
it completely.

## Limits

- One gaming user per machine is supported: the guest settings the root service changes are shared state.
- Tried with real games so far: memory protection and frame times, in GTA V Enhanced on a Steam Deck and Starfield on a desktop (one short
  run), on one PC and one Deck. The effect of game mode (core split, L3 split, pausing), the RAM cache, live tuning's `auto`
  mode and the SD card options on a real game has not been measured.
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

`python3 -m unittest discover -s tests` runs without root or cgroups; `tests/run_all.sh` runs the test
modules in parallel (under a minute; `tests/bench_scan.py` times one scan of many small files and is run by hand). The cache tests use generated files and fake `/proc`, pressure, `cachestat()` and resctrl trees, plus one real `cachestat()`/read-ahead check on a temp file that is skipped where the kernel or filesystem cannot do it. The switches service is tested on a private `dbus-daemon` started by the test
(with stand-ins for polkit and systemd, never the real system bus) and is skipped without `python3-dbus`,
`python3-gi` and `dbus-daemon`. The Watch service and the window in Flatpak mode are tested on a private session bus with a fake watcher and a fake Background portal; `norn-setup` is tested against a fake root. `tests/gui_smoke.py` checks
the window headless (`QT_QPA_PLATFORM=offscreen`); it needs PyQt6, and `run_all.sh` runs it when that is there.

## Credits

The icon's four arrows are the rune Kenaz and its centre is Ingwaz.

## Licence

GPL-3.0-or-later. See [LICENSE](LICENSE).
