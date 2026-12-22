# Launch rules

What `norn-run` and the Launch page do, and why. A setting is used only with a source and a clear benefit.

Line numbers refer to the `proton` script of these builds: Valve 9.0-4f, 10.0-4b, 11.0-3 and Experimental
11.0-20261209; GE-Proton 10-14, 10-34, 11-1; proton-cachyos 10.0-20260424 and 11.0-20260602; UMU-Proton 9.0-4e.
Proton's README is <https://github.com/ValveSoftware/Proton/blob/proton_11.0/README.md>.

## Summary

With nothing configured, `norn-run` changes nothing about the game. Synchronisation is already automatic.

| Setting | Norn |
| --- | --- |
| NTsync, fsync, esync | sets nothing |
| Wayland, HDR | sets nothing |
| `WINE_CPU_TOPOLOGY` + affinity | only when you choose a core layout |
| `WINEDEBUG=+fps` | only with `measure_frames`, on a Proton without the frame-time interface |
| DXVK, VKD3D, shader caches, MangoHud | sets nothing |
| `gamemoderun` | neither adds nor removes it |

## NTsync, fsync, esync

| Build | NTsync | Source |
| --- | --- | --- |
| Valve 9, 10; UMU-Proton 9 | none; fsync and esync are on | 10.0: 1643-1667; 9.0: 1495-1521; UMU: 1646-1676; no `/dev/ntsync` in their `wineserver` |
| Valve 11, Experimental | used when `/dev/ntsync` opens; off with `PROTON_NO_NTSYNC=1` | `get_inproc_device_fd` in [server/inproc_sync.c](https://github.com/ValveSoftware/wine/blob/proton_11.0/server/inproc_sync.c); README, compatibility options |
| GE-Proton 10 | on by default (`WINENTSYNC=1`) | 10-34: 1917, 1924-1927; 10-14: 1766-1779 |
| GE-Proton 11, CachyOS 11 | on by default, `PROTON_NO_NTSYNC=1` turns it off | GE 11-1: 1937-1943; `/dev/ntsync` in their `wineserver` |
| CachyOS 10 | on by default for Steam games (a few excepted); `PROTON_USE_NTSYNC=0/1` decides | 1352, 1892, 1974-1977 |

- fsync is set by default in all of these and remains the fallback (11.0: 1804-1807; in `inproc_sync.c` the server
  falls back to fsync, then to server-side synchronisation).
- `PROTON_NO_ESYNC` is obsolete from Proton 11 (README, `noesync`).
- So no launch option is needed. The only work is on the system: the `ntsync` module must be loaded (in the kernel
  since 6.14, [drivers/misc/ntsync.c](https://github.com/torvalds/linux/blob/v6.14/drivers/misc/ntsync.c), device
  mode 0666). The Health page shows this and the command to fix it; Norn never runs it.
- Checking a running game: its `wineserver` holds `/dev/ntsync`, processes hold `anon_inode:ntsync` objects
  (the driver creates them with that name), or they map `/dev/shm/wine-*-fsync` / `-esync`.

## CPU layout: `WINE_CPU_TOPOLOGY`

- Format `N:cpu,cpu,...`; `Ns:` followed by 2N CPUs in sibling pairs reports SMT. Every CPU number must be below the
  number of online CPUs. `fill_cpu_override` in
  [dlls/ntdll/unix/system.c](https://github.com/ValveSoftware/wine/blob/proton_11.0/dlls/ntdll/unix/system.c).
- It only changes what the game is told; the affinity makes it true. For a known Proton build Norn sets both. For an
  unknown build or a native game it sets the affinity only (a kernel feature, safe for any program).
- A known build is one whose `version` file names exactly `GE-Proton<N>-<n>`, `cachyos-<N>.0-<date>[-slr]`,
  `UMU-Proton-<N>.0-<x>` or `proton-<N>.0-<x>` / `experimental-<N>.0-<x>`, with N from 9 to 11.
- Norn does neither when: you set `WINE_CPU_TOPOLOGY` or `PROTON_CPU_TOPOLOGY` (11.0: 1556-1558), Proton's
  `user_settings.py` mentions it, something already restricted the CPUs (`taskset`), or this Proton limits this game
  itself: `default_cpu_limit` (11.0: 1475, 1559) or a protonfixes game fix, which would step aside for our value
  (GE 11-1 `protonfixes/util.py`: 981-992).
- Cores are taken performance cores first, then from the die with the largest L3, and the first two cores of the
  machine last (where Norn's core split keeps background work by default). Of two equal dies, the one without those
  two cores is used when the number fits in it.
- Default is all threads. No layout is claimed to be faster; choose per game and measure.

## Wine logging and frame measuring

- Proton sets `WINEDEBUG=-all`, `DXVK_LOG_LEVEL=none` and `VKD3D_DEBUG=none` unless already set ("for performance,
  logging is disabled by default", 11.0: 1775-1779). Norn leaves them.
- `PROTON_LOG` turns on verbose logging into a file (11.0: 1764-1773, 2123-2126). Norn never sets it.
- The `fps` channel prints `... trace:fps:... @ approx N fps, total M fps` about every 1.5 s for Vulkan presents,
  which includes DXVK and VKD3D
  ([dlls/win32u/vulkan.c](https://github.com/ValveSoftware/wine/blob/proton_11.0/dlls/win32u/vulkan.c), `TRACE_ON(fps)`).

With `"measure_frames": true` (off by default; the "Measure frame rates" box on the Launch page):

A Proton with the frame-time interface (a `win32u.so`, x86_64 or i386, that holds the string `PROTON_FRAMETIME_DIR`)
publishes present times by itself, and `norn-run` adds nothing to `WINEDEBUG` for it. The watcher creates
`/dev/shm/proton-frametime-<uid>/` (mode 0700), or the folder `PROTON_FRAMETIME_DIR` names in its environment, reads
the files there about once a second. Other readers can share the folder: Norn removes it (when measuring is switched
off or the watcher stops) only if Norn made it, which it notes in its state directory. It opens the files read-only,
reads only those of processes in a running game's process tree, and removes a file only when its process has ended and
it has had no record for 10 seconds. The format is in Proton's `docs/FRAMETIME.md`. No launch option is needed. Where several processes or windows present, the
running game's numbers are those of the one with the most frames in the last five seconds.

For other known Proton builds:

- `+microsecs,+pid,+fps` are appended to your `WINEDEBUG` (`-all,+microsecs,+pid,+fps` when unset: Proton's default
  plus these), and `+frametime` when the build's `win32u.so` has that channel (searched once per build and
  remembered in `~/.cache/norn/wine-channels.json`; a search that runs out of time adds no `+frametime` that once
  and is not remembered). No public build examined has it; lows and stutters need GE-Proton in a release with Norn's
  frame-time patch (https://github.com/GloriousEggroll/proton-ge-custom/pull/1164, not merged).
- If your own `WINEDEBUG` turns anything on (any entry other than a switch-off such as `-all` or `fixme-all`, `+fps`
  included), nothing is measured for that launch, so your log never changes. The Launch page says so when the
  setting is in the game's launch options.
- A small filter process behind the game's standard error copies the frame lines to a file and passes everything
  else on.
- Nothing is added when `PROTON_LOG` is set, `WINEDEBUG` is empty or turns one of these channels off,
  `user_settings.py` sets `WINEDEBUG` or `PROTON_LOG`, or standard input, output or error is closed.
- **If the filter process is killed on its own** (out of memory, or by hand), the game's next write to standard error
  fails with a broken pipe (`SIGPIPE`), which can end a game. Holding a second reader open would instead freeze the
  game once the pipe filled. Leave measuring off if that matters; Stop in Steam ends both together.

### Interface for readers

`$XDG_RUNTIME_DIR/norn/wine-fps/<AppId>.log` holds Wine's raw lines containing `:trace:fps:` or `:trace:frametime:`,
unchanged,
for example `1234.567890:0020:0024:trace:fps:win32u_vkQueuePresentKHR 0x... @ approx 59.94fps, total 60.01fps`
(the time is Wine's performance counter in seconds, then process and thread). The file is emptied when the game
starts. Beyond 1 MiB it is renamed to `<AppId>.log.1` (replacing the previous one) and a new file is started, so
reopen it when its inode changes. No file or no new lines means no measurement, not 0 fps. A start through `norn-run`
that is not measured removes the file and its older copy, and the watcher ignores a file that nothing wrote to during the
session. For a non-Steam shortcut the AppId is the upper half of `SteamGameId`.

## Not set

- **Wayland** (`PROTON_ENABLE_WAYLAND`) and **HDR** (`PROTON_ENABLE_HDR`): opt-in in GE and CachyOS (GE 11-1:
  1920-1936, 2136, 2165-2186, which also notes that Steam input does not work on Wayland). A choice about the
  display, not a performance default.
- **DXVK / VKD3D tuning**: defaults are left.
- **Shader cache variables**: Steam and the Proton builds manage caches; no source shows a general benefit.
- **MangoHud**: an overlay the user chooses (`mangohud %command%`,
  [README](https://github.com/flightlessmango/MangoHud#normal-usage)). Kept if present, never added.

## gamemoderun

`norn-watch` registers each running game with GameMode. A game also launched through `gamemoderun`
([README](https://github.com/FeralInteractive/gamemode/blob/1.8.2/README.md)) is just a second client: the daemon
enters game mode with the first and leaves with the last (`daemon/gamemode-context.c`: 691, 791). So there is no
conflict and Norn keeps your line; the page only says it may be removed. `renice` and `ioprio` from `gamemode.ini`
(both 0 in the [example](https://github.com/FeralInteractive/gamemode/blob/1.8.2/example/gamemode.ini)) apply to the
registered process, so keep `gamemoderun` if you rely on them.

## BORE

`kernel.sched_bore` is 1 when [BORE](https://github.com/firelzrd/bore-scheduler) is on (its default). It is a
system setting, so there is nothing to put in launch options; the Health page reports it.

## The launch line

`norn-run` is put immediately before `%command%`; the rest of your line stays byte for byte, so your variables and
wrappers work as before and `norn-run` sees what they set. The original is also recorded for Restore. The other
design, moving your options into Norn's own store, would need them re-parsed at every start and would lose them if
Norn were removed. Options without `%command%` that start with `-` or `+` are game arguments and become
`norn-run %command% <arguments>`. Anything else (quoted or repeated `%command%`, comments) is left alone.

`norn-run` is a shell stub: if Python or Norn's files are missing or broken it runs the command unchanged. Its
preparation is limited to 1 second; on any failure, including of the final `exec`, the command is run unchanged
(by `/bin/sh` if need be). Ignored signals are passed on as inherited. `NORN_DISABLE=1` in the launch options bypasses it. Uninstalling keeps a
pass-through stub while any launch options still name it.

Settings: `~/.config/norn/launch.json`

```json
{"measure_frames": false, "layout": "all", "games": {"1234": {"layout": "physical"}}}
```

`layout` is `"all"`, `"physical"` (one thread per physical core) or a number of cores. A file that cannot be read
means the game starts unchanged.
