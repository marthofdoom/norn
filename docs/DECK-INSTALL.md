# The Steam Deck installer

Used on one Steam Deck (LCD) so far; otherwise tested against a fake SteamOS tree (`tests/test_deck_install.py`).

`deck/deck-install.sh` installs Norn on SteamOS 3.9 or later (x86_64), for the user who runs it. Run it as that user,
not with `sudo`; it uses `sudo` for the system files only, after its questions.

```
curl -fsSL https://github.com/marthofdoom/norn/releases/download/v0.3.0/deck-install.sh | bash
```

## Commands and options

| | |
|---|---|
| (no command) | install, or update to the script's version |
| `update` | install the newest release, pre-releases included |
| `--uninstall` | undo what was installed |
| `proton status [--json]` | the Proton build and Steam's default |
| `proton install` / `default` / `undo` | unpack the build; make it Steam's default; put the old default back |
| `--yes` | take the default answers, ask nothing |
| `--dry-run` | say what would be done; only downloads the release to a temporary folder, which is removed |
| `--no-proton` | do not touch Proton (remembered by `update`) |
| `--no-sd` | all three SD card options off |
| `--version X.Y.Z` | install that release |

After installing, the same script is `/var/lib/norn-app/deck-install.sh`.

The end of an installation, and `proton status`, list the installed games that have their own Proton setting in Steam
and so do not follow the default, and count such non-Steam entries. The list is for information: no game's setting is
changed.

## Questions

All are asked before the first change, then a summary and `Install now? [Y/n]`.

| Question | `--yes` | Setting |
|---|---|---|
| Make GE-Proton11-19-merismus Steam's default Proton? (about 500 MB download; "no" downloads nothing) | yes | the `"0"` entry of `CompatToolMapping` in `config.vdf` |
| Read further ahead on the SD card? | yes | `SD_READAHEAD` in `/etc/norn.conf` |
| Limit unsaved data on the SD card? | yes | `SD_WRITE_LIMIT` |
| Preload SD card games into spare memory? Experimental. | no | `SD_PRELOAD` |

Answers are kept in `~/.local/share/norn/deck-answers`: running the installer again or `update` does not ask them again,
and leaves hand edits of `/etc/norn.conf` alone. To change one, edit `/etc/norn.conf`. `--no-sd` sets all three to off.

## Without a terminal

The questions are read from the terminal, not from the pipe. Without one (for example `ssh deck@... 'curl ... | bash'`),
pass `--yes`; without it nothing is changed. `sudo` must then not need a password, or use `ssh -t`.

## Steam

Steam rewrites `config.vdf` when it closes, so the default is only changed while it is closed. In Gaming Mode the
installer asks (the summary says so), masks `steam-launcher.service` (the session would start it again at once
otherwise), asks Steam to exit the way the service's own stop does, makes the change, unmasks and starts it, also when something fails. It stops Steam once at most, and
waits until Steam has run for a minute. In Desktop Mode it asks you to quit Steam before `Install now?`; with `--yes` it
does not ask, leaves the default and says how to set it later. While a game runs it changes nothing there.

An update that brings a newer build follows it only while the default is still the one Norn set, and then removes older
builds it installed that no Steam setting names.

The entry is written as Steam writes it (name, empty `config`, priority `75`; per-game choices have `250`). Valve does
not document this; see `src/norn_proton.py` for files it was taken from. The previous entry and a copy of `config.vdf`
are kept in `~/.local/share/norn/`.

## What is where

- System: `/var/lib/norn-app/` (programs, this script, the list of installed files), and the files the release's
  `deck/MANIFEST` puts in `/etc`.
- Yours: `~/.local/bin/norn*`, `~/.config/systemd/user/`, and `~/.local/share/Steam/compatibilitytools.d/`.
- Only files with a `norn-managed-file` line are replaced or removed. A file of yours in the way is reported and left.
- An edited `/etc/norn.conf` is kept by updates and by uninstall.

Every download is checked against the checksum file of its release before use. The running script keeps the expected
checksum itself (not in a file), and the system part copies the release file to a folder only root can write and checks
that copy before installing from it. This catches damaged or incomplete downloads and a file changed on disk in between.
It does not protect against a tampered release, since the checksums come from the same place, nor against a program that
already runs as you.

## Uninstalling

If the list of installed files is gone, `--uninstall` removes Norn's known files in `/etc` and says so. With
`--no-proton` the Proton build stays; the installer names its folder.

`--uninstall` puts Steam's previous default Proton back (only if the setting is still Norn's), removes the Proton builds
it unpacked unless a Steam setting still names one, stops the services and removes the installed files. Kept:
`~/.config/norn` (companion list), `~/.local/share/norn` (backups and records), and an edited `/etc/norn.conf`. While
Steam launch options name `norn-run`, it stays as a script that only starts the game.

An interrupted install or uninstall is finished by running it again.

## Release files

`packaging/build-deck.sh OUTDIR [COMMIT]` writes `norn-deck-X.Y.Z.tar.gz`, `deck-install.sh` and `SHA256SUMS`, the same
bytes for the same commit. A release has one `SHA256SUMS`: put the release's existing one in OUTDIR first and the lines
for the other files are kept. Upload all three.

The Proton build comes from the `marthofdoom/proton-ge-custom` release tagged with its name, as `<name>.tar.gz` and
`<name>.sha512sum`. The name is `PROTON_NAME` at the top of the script.
