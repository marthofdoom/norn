# Changelog

## Unreleased

- Launch page: shows each game's Steam launch options and the line that adds `norn-run`; applies and restores it only
  while Steam is closed, with a backup.
- `norn-run`: a chosen core layout (all threads unless you choose) and, if switched on, frame-rate lines from Wine; starts
  the game unchanged if anything goes wrong. `norn-setup --user` writes it to `~/.local/bin`; it keeps games starting
  after Norn is removed.
- Health page: BORE, NTsync loaded at boot, and what is in effect for running games.
- Not tested with a real game.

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
