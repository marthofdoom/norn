# Packaging notes

## norn-run must survive removal of the package

Steam launch options name `norn-run` by its full path, `~/.local/bin/norn-run`. If that file disappeared, those games
would no longer start, and a package's removal scripts must not edit files in home directories. So the package does not
ship the file that launch options name:

1. The package installs the program under `/usr/libexec/norn/` (`norn_launch.py`, `norn_layout.py` and the rest).
2. `norn-setup --user` writes `~/.local/bin/norn-run`, a shell stub pointing at `/usr/libexec/norn/norn_launch.py`.
   It is the same text `install.sh --user` writes. The stub belongs to the user.
3. Remove, purge and upgrade do nothing about it. The stub checks that the program runs and otherwise executes the
   command unchanged, so without the package it is a pass-through by itself.
4. `norn-setup --user --undo` replaces it with a plain pass-through while any Steam configuration it can find (native,
   `~/.steam/steam`, Flatpak) or Norn's record of applied lines names `norn-run`, and removes it otherwise.
   `install.sh --user uninstall` does the same.

The alternative, refusing removal while any user's launch options name `norn-run`, would need the package to search
every home directory and would still miss unmounted ones.

## The stub's interface is permanent

A user's stub is written once and is never refreshed by package upgrades (only by running `norn-setup --user` again).
So what it asks of the program must keep working in every later version, at the same path:

- `/usr/libexec/norn/norn_launch.py --check` exits 0 when the program can run.
- `norn_launch.py --sigign <hex mask> COMMAND [ARG...]` runs the command; the mask is `SigIgn` from
  `/proc/<shell>/status`.

`tests/test_launch.py` runs a frozen copy of the first stub against the current program. Do not update that copy.
