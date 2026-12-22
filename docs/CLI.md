<!-- norn-managed-file -->
# The `norn` command

Norn from a terminal (the Steam Deck version has no window). `norn --help` lists the commands.

Exit codes: 0 ok, 1 failed, 2 usage error, 3 not set up or a service is unavailable. No colour codes are written.

`--json` is on every command that reads. The keys below are stable: keys may be added, not renamed or removed.

## Commands

| Command | Does |
|---|---|
| `status [--watch] [--json]` | what runs and what is applied; `--watch` repeats until Ctrl-C (one JSON object per line with `--json`) |
| `on`, `off` | the master switch for all protection, kept across restarts (default on); `off` puts everything back within a few seconds |
| `set FEATURE on\|off` | `core_split`, `cache_split`, `pause`, `ram_cache`, `frame_times`, `sd_readahead`, `sd_write_limit`, `sd_preload` |
| `tune [status\|watch\|auto\|off] [--json]` | live tuning of CPU layouts ([TUNING.md](TUNING.md)): the mode and what was learned |
| `tune show ID [--json]`, `tune reset ID` | one game's threads, trials and result; forget it |
| `games [--json]` | installed games and non-Steam shortcuts with their core setting |
| `storage [--json]` | each Steam game's library (SD card or internal), size and measured storage wait; report only |
| `game ID [--cores all\|physical\|N] [--json]` | show or set one game's cores; works only with `norn-run` in its launch options |
| `options ID [--apply\|--undo] [--json]` | the game's Steam launch options; changes need Steam closed, are backed up and can be undone |
| `companion add MATCH [--name N]`, `companion remove NAME`, `companion list [--json]` | apps treated like games |
| `proton status [--json]\|install\|default\|undo [--yes]` | passed to the Deck installer (`deck-install.sh proton ...`) |
| `doctor [--json]` | read-only check; no user name, host name or home path in the output |
| `logs [-n LINES] [--json]` | recent messages of Norn's services |
| `update [--yes]`, `uninstall [--yes]` | passed to the Deck installer (`update`, `--uninstall`); `sudo` needs a terminal for its password |
| `--version`, `--help` | |

Switches of the root part (`on`, `off`, `core_split`, `cache_split`, `pause`, `sd_*`) go through `norn-control` and polkit. On the
machine itself no password is asked. Over SSH an administrator password is needed: with a terminal, `norn` runs
`pkttyagent` for the call so that it can be typed there. An account without a password has to set one first (`passwd`).

On the Steam Deck `core_split`, `cache_split`, `pause` and `ram_cache` are not available yet and cannot be switched on.

## JSON

`status`: `version`, `layout` (`slice`, `scopes`, `unknown`), `helper` (`ok`, `not running`, `stale`, `not installed`,
`not set up`, `unavailable`), `error`, `watcher` (`running`, `not running`, `unknown`), `protection` (`on`, `off`,
`unknown`), `game_active`, `games` (`[{appid, name}]`), `features` (name to `{on, supported, applied, reason}` for
`core_split`, `cache_split`, `pause`, `ram_cache`, `frame_times`, `sd_readahead`, `sd_write_limit`, `sd_preload`),
`protected_mib` (number or null), `game_scopes`,
`companion_scopes`. Exit 3 when `helper` is not `ok`; the object is still printed. Each entry of `games` also has
`frames`, see below.

`tune status`: `mode`, `helper_mode` (what the root helper acts on, or null), `games` (`[{appid, name, verdict, layout}]`). `tune show`: `appid`, `name`, `verdict`, `layout`,
`context` (`{game, proton, cpu}`), `threads`, `capped_fps`, `candidates` (`[{layout, words, status, reason, cpus, pairs,
pairs_needed, sessions, result}]`), `next_launch`, `notes`.

`games`: `games` (`[{appid, name, shortcut, cores, running}]`, `cores` is `default`, `all`, `physical` or a number),
`default_cores`. A running game also has `frames`.

`frames`: `state` is `measured`, `waiting` (not enough frames yet: 300 and 30 s are needed), `off` (`frame_times` is
off), `unavailable` (this Proton does not provide frame times), `not_proton` or `no_data` (the watcher has reported
nothing). With `measured`: `source` (`frametime`: from every present call; `fps`: Wine's counter, average only),
`avg_fps`, `lost` (records read too late) and, with `frametime`, `low1_fps`, `low01_fps`, `stutters`. The numbers are
those of the session so far.

`storage`: `games` (`[{appid, name, location, size_bytes, wait_percent, reason, sessions}]`, `location` is `card`,
`internal` or `unknown`; `sessions` is `[{when, duration_s, wait_percent, reason}]`), `space`
(`{card, internal: {free_bytes, total_bytes}}`), `suggestions` (`[{appid, name, wait_percent, size_bytes, fits}]`).

`game`: `appid`, `name`, `cores`, `default_cores`, `norn_run`.

`options`: `appid`, `entries` (`[{name, shortcut, current, proposed, reason, applied}]`).

`companion list`: `companions` (`[{name, match, enabled}]`), `file` (`ok`, `missing`, `corrupt`).

`proton status`: the installer's object; `own_games` (`[{appid, name, proton}]`) lists the installed games that have a
Proton setting of their own and so do not follow the default, `own_non_steam` is the number of non-Steam entries with
one. Nothing changes a game's setting.

`doctor`: `version`, `rows` (`[{id, item, status, found, todo}]`, plus `marked` on the rows of the health check).

`logs`: `helper`, `watcher` (lists of lines).

`on`, `off` and `set` of a root-side feature print that the switch was stored, then what the root helper really does about
it (in force, or why not), waiting a few seconds for it. Their exit code 0 means stored, not in force: a script reads what
is in force from `norn status --json`.

## SD card

| Feature | `/etc/norn.conf` | What it does |
|---|---|---|
| `sd_readahead` | `SD_READAHEAD=on\|off`, `SD_READAHEAD_KB` (128 to 4096, default 1024) | the card's `queue/read_ahead_kb` |
| `sd_write_limit` | `SD_WRITE_LIMIT=on\|off`, `SD_WRITE_LIMIT_MB` (16 to 512, default 64) | at most about this much unwritten data for the card |
| `sd_preload` | `SD_PRELOAD=on\|off` | learns what games on the card load and reads it into spare memory (at most 1 GiB and a quarter of the available memory; stops under memory pressure); scopes layout only, experimental |

All are off unless switched on. `norn set` overrides the file. Only SD cards are touched (`device/type` is `SD`), never
eMMC or NVMe; the I/O scheduler and `vm.*` settings are not changed. `norn off` puts the original values back, on the
same card only.

The write limit uses the card's own backing device
([sysfs-class-bdi](https://www.kernel.org/doc/Documentation/ABI/testing/sysfs-class-bdi)): `max_bytes` together with
`strict_limit=1`, which makes the limit count "even before the global background dirty limit is reached". The kernel
keeps `max_bytes` as a share of its dirty threshold, which moves with free memory, so the limit is approximate.

The storage wait of `norn storage` is the share of a session in which at least one task of the game waited for any I/O
(`io.pressure` of the game's scope), recorded by the watcher for sessions of a minute or more.
