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
The core split, cache split, job pausing and the RAM cache are not available.

The settings file must stay while the service runs: stop `norn@UID.service` before removing `/etc/norn.conf`. If it
disappears or is refused while the service runs, everything is put back and nothing is applied.

The user side reads the mode from `/etc/norn.conf` itself (the helper's status file is in a directory only root can read,
and the setting has to be known while the helper is not running).

## Files

`deck/MANIFEST` lists what goes where. `/usr` is read-only, so program files live in `/var/lib/norn-app` (root owned).

- D-Bus policy: `/etc/dbus-1/system.d`.
- D-Bus activation: `/etc/dbus-1/system-services`. It is one of the standard system service directories in
  [dbus-daemon(1)](https://dbus.freedesktop.org/doc/dbus-daemon.1.html), named there for a read-only `/usr`, and
  [dbus-broker's launcher](https://github.com/bus1/dbus-broker/blob/main/src/launch/launcher.c) searches it too.
- polkit action: `/etc/polkit-1/actions`, read since
  [polkit 126](https://github.com/polkit-org/polkit/blob/main/NEWS.md). With an older polkit the action is unknown and
  every switch change is refused; nothing else is affected.
- `/etc/atomic-update.conf.d/norn.conf`: the files a SteamOS update keeps
  ([background](https://blogs.igalia.com/berto/?p=954)). The one-path-per-line format with `*` has not been checked
  against SteamOS's own example file.

After installing: reload the bus and, if `/etc/polkit-1/actions` did not exist before, restart polkit; then
`systemctl enable --now norn@UID.service` and, as the user, `systemctl --user enable --now norn-watch.service`.
