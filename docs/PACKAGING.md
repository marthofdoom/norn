# Packaging notes

## norn-run must survive removal of the package

Steam launch options name `norn-run` by its full path. If that file disappears, those games no longer start, and a
package's removal scripts must not edit files in home directories.

So a package (Debian or other) must **not** ship the file that launch options name. It should:

1. Install the program under `/usr/lib/norn/` (`norn_launch.py`, `norn_layout.py`).
2. Have each user's setup write `~/.local/bin/norn-run`, the same shell stub `install.sh --user` writes, pointing at
   `/usr/lib/norn/norn_launch.py`. The stub belongs to the user, not to the package.
3. Do nothing about it on removal or purge. The stub checks that the program runs and otherwise executes the command
   unchanged, so it becomes a pass-through by itself.

The alternative, refusing removal while any user's launch options name `norn-run`, would need the package to search
every home directory and would still miss unmounted ones.

`install.sh --user uninstall` handles the source install: it leaves a pass-through while any Steam configuration it
can find (native, `~/.steam/steam`, Flatpak) names `norn-run`.
