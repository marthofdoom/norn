# Changelog

## 0.3.0 - 2026-12-22

- Live tuning, whose `auto` mode has not yet tried a layout in a real game: watches (by default) or, with `norn tune auto`, tries other CPU layouts
  while you play and keeps one only when frames are clearly steadier (docs/TUNING.md). Going back to an older version:
  its root helper and switch service refuse a switches file holding `TUNE=` as a whole, so remove that line from
  `/var/lib/norn/UID.switches` first.
- The health check no longer reads the environment of the game's own processes, only that of Proton's start script.
- Frame times from Proton's frame-time interface: with `frame_times` on, a game on a Proton that has it is measured
  without a launch option, and `norn-run` adds no `WINEDEBUG` options for it. Tried with GTA V Enhanced on a Steam Deck and Starfield on a desktop.
- `norn status` and `norn games` show the running game's average frame rate and lows, or say why there are none.
- `norn doctor`: `kscreen-doctor` is not started in Gaming Mode or without a display (it dumped core); in the Deck's
  layout a running game is no longer reported as "No game is active".
- `norn proton status` and the Deck installer list the games that have their own Proton setting. None is changed.

## 0.2.1 - 2026-12-21

Never published; everything here is part of 0.3.0, which has been installed on one Steam Deck (LCD).

- `deck-install.sh`: installs, updates and removes Norn on SteamOS with one command (docs/DECK-INSTALL.md), and can make a
  patched GE-Proton Steam's default.
- Steam Deck core: `LAYOUT=scopes` protects each game's own systemd scope while it runs; a
  `norn` command for a terminal (docs/CLI.md); a master switch (`norn on`, `norn off`); files for the Deck installer in
  `deck/` (docs/DECK.md).
- SD card options, off by default, effect not yet measured: more read-ahead, a cap on unwritten data, preloading games on
  the card into spare memory; `norn storage` reports where games are and how long they waited for storage.

## 0.2.0 - 2026-12-21

Nothing in this release has been tested with a real game.

- Launch page: shows each game's Steam launch options and the line that adds `norn-run`; applies and restores it only
  while Steam is closed, with a backup. The `norn-options` command does the same from a terminal.
- `norn-run`: a chosen core layout (all threads unless you choose; nothing chooses one by itself) and, if switched on,
  frame-rate lines from Wine; starts
  the game unchanged if anything goes wrong. `norn-setup --user` writes it to `~/.local/bin`; it keeps games starting
  after Norn is removed.
- Health page: BORE, NTsync loaded at boot, and what is in effect for running games.
- Frame times (experimental, off by default): one switch on the Launch page; the watcher stores each game's average frame
  rate from Wine's debug output, shown in the Cache tab. Nothing is loaded into the game.
- Detailed frame times (lows, stutters) require GE-Proton in a release with Norn's frame-time patch
  (no release had it when 0.2.0 came out). Other Proton
  versions give average frame rates only, where they report them. Once the PC has been up for more than 10.67 days (sleep
  not counted), measuring needs a reboot or a Proton with the fix in
  https://github.com/GloriousEggroll/proton-ge-custom/pull/1164.

## 0.1.0 - 2026-12-21

First release. Nothing in it has been tested with a real game.

- Priority for games and companion apps: memory, CPU weight and video memory protection, out-of-memory order, GameMode
  registration by a per-user watcher, non-Steam shortcut names.
- Game mode (off until asked): core split, L3 cache split (adaptive), pausing jobs; switches in the window through a small
  root D-Bus service authorised by polkit.
- Window (PyQt6) with Games, Health and Cache tabs, a tray icon drawn from its own files, and "Start in the tray at login"
  (an autostart entry that KDE starts after its panel).
- RAM cache per game: learns which 1 MiB pieces of a game's files are loaded and preloads them before the next start,
  confirmed early pieces first, then probable ones, then by score; probable pieces are shown apart from the learned size;
  warm and cold starts are judged against the profile's own pieces; a session under 3 minutes is called the whole session;
  the with/without comparison needs a real preload.
- A session-bus service of the watcher (`io.github.marthofdoom.norn.Watch`) offering the data of the three tabs and two narrow,
  validated writes (companion list, cache settings or forgetting a game), for the same user only.
- Debian package (`norn_0.1.0-1_all.deb`): installing it changes nothing until `sudo norn-setup USER` and
  `norn-setup --user` are run; `--undo` and removing the package reverse it; it refuses to run next to an `install.sh`
  installation.
- Flatpak (`io.github.marthofdoom.norn`, window and tray only): reads everything through the watcher's service, uses the
  Background portal for autostart and the file chooser portal for "Choose executable".
- `install.sh` for installing from the source.
