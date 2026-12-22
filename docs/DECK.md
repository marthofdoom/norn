<!-- norn-managed-file -->
# Steam Deck

Measured on SteamOS 3.9.5. There is no `gaming.slice`: Steam is the user service `app.slice/steam-launcher.service`, each
game is a scope `app.slice/app-steam-app<AppId>-<pid>.scope`, gamescope is in `session.slice`.

## What Norn does there

`LAYOUT=scopes` in `/etc/norn.conf` selects this mode; it is never guessed. While a game runs, the root helper sets

- `memory.low` and `cpu.weight` on every game scope and companion scope,
- `memory.low` on `session.slice` (what gamescope uses) and `app.slice` (what the protected scopes use),
- `memory.low` on `user.slice`, `user-UID.slice` and `user@UID.service` (the sum), at most total memory less 3 GiB,
- the `cpu` controller for the children of `user@UID.service` and `app.slice`, where it was off.

Everything is recorded first and put back when the game ends, on `norn off`, when the service stops, at the next start
after a crash and by `norn --reset`. No `dmem` file is written (SteamOS's own `dmemcg-booster` handles video memory).
The core split, cache split, job pausing and the RAM cache are not available. Live tuning ([TUNING.md](TUNING.md); `norn
tune auto`, by default it only watches) may give a game's scope one thread per physical core for short trials; it enables
the cpuset controller on the way down for that and turns it off again after the game.
`norn set frame_times on` measures games on a
Proton with the frame-time interface without any launch option (README, "Frame times"); `norn status` shows the running
game's numbers. `norn doctor` does not ask `kscreen-doctor` about variable refresh rate in Gaming Mode or without a
display (it would crash there). SD card options (all off by default) are
described in [CLI.md](CLI.md#sd-card).

The Deck's `norn@.service` and `norn-watch.service` also state the layout (`Environment=NORN_LAYOUT=scopes`). With it,
a `/etc/norn.conf` that is missing, refused or does not say `LAYOUT=scopes` means nothing is applied, at start, while
running and at `--reset`; what was applied before is put back. The slice layout's writes never happen on a Deck.

The user side reads the mode from `/etc/norn.conf` itself (the helper's status file is in a directory only root can read,
and the setting has to be known while the helper is not running).

## Files

`deck/MANIFEST` lists what goes where. `/usr` is read-only, so program files live in `/var/lib/norn-app` (root owned).

- D-Bus policy: `/etc/dbus-1/system.d`.
- D-Bus activation: `/etc/dbus-1/system-services`, which dbus-broker's launcher searches
  ([launcher.c](https://github.com/bus1/dbus-broker/blob/v37/src/launch/launcher.c),
  `launcher_load_standard_system_services`; SteamOS 3.9 has dbus-broker 37). `norn-control` starts on the first call
  and exits when idle.
- polkit action: `/etc/polkit-1/actions`, read since
  [polkit 126](https://github.com/polkit-org/polkit/blob/main/NEWS.md); SteamOS 3.9 has polkit 127.
- `/etc/atomic-update.conf.d/norn.conf`: the files a SteamOS update keeps
  ([background](https://blogs.igalia.com/berto/?p=954)). Valve's sync script reads them as rsync patterns, so `#`
  comments and `*` work.

The installer is `deck/deck-install.sh` (docs/DECK-INSTALL.md). If `/etc/polkit-1/actions` did not exist before the
installation, polkit may need a restart, not only a reload, to see the action.
