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
- The window (PyQt6) shows what is in `gaming.slice`, the state of both services, and edits the companion list.

## Requirements

Linux with systemd and cgroup v2, Steam, GameMode (`gamemoded`), Python 3, `python3-dbus`, `python3-pyqt6`,
`pgrep` (procps). Games' video-memory protection needs a kernel with `dmem` cgroup support; without it that
step is skipped. The installer checks for missing packages and names them; it does not install them.

## Install

```
sudo ./install.sh        # root part; run from your own account, it uses the id sudo gives it
./install.sh --user      # per-user part, no sudo
```

The root part installs `/usr/local/sbin/norn`, the template unit `norn@.service` (started
as `norn@<your uid>.service`), a sysctl file and, if an AMD GPU is present, `/etc/gamemode.ini`.
The user part installs into `~/.local/lib/norn`, `~/.local/bin`, `~/.config/systemd/user` and
`~/.local/share/applications`, and enables `norn-watch.service`.

The installer never overwrites a file it did not write: it skips it, says so, and exits non-zero. The
exception is a user systemd drop-in with exactly the same settings as ours, which is replaced by the marked
copy. A failed step is named in the final message and the service is only enabled when both the helper and
its unit were written by the installer.

## Uninstall

```
sudo ./install.sh uninstall
./install.sh --user uninstall
```

Only files the installer wrote are removed. Your companion list (`~/.config/norn/companions.json`)
is kept. The reclaim and swap settings return to normal at the next boot.

## Limits

- One gaming user per machine is supported: the guest settings the root service changes are shared state.
- Early version. Developed on Debian with KDE Plasma, Steam and an AMD GPU; other setups are untested.
- The GameMode GPU file is written only for AMD (`amdgpu`) cards. Other GPUs are left alone.
- Disk priority is not handled yet.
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

`python3 -m unittest discover -s tests` runs without root, cgroups or D-Bus. `tests/gui_smoke.py` checks
the window headless (`QT_QPA_PLATFORM=offscreen`) and needs PyQt6.

## Licence

GPL-3.0-or-later. See [LICENSE](LICENSE).
