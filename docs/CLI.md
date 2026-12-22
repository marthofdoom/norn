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
| `set FEATURE on\|off` | `core_split`, `cache_split`, `pause`, `ram_cache`, `frame_times` |
| `games [--json]` | installed games and non-Steam shortcuts with their core setting |
| `game ID [--cores all\|physical\|N] [--json]` | show or set one game's cores; works only with `norn-run` in its launch options |
| `options ID [--apply\|--undo] [--json]` | the game's Steam launch options; changes need Steam closed, are backed up and can be undone |
| `companion add MATCH [--name N]`, `companion remove NAME`, `companion list [--json]` | apps treated like games |
| `proton status [--json]\|install\|default\|undo` | passed to the Deck installer (`deck-install.sh proton ...`) |
| `doctor [--json]` | read-only check; no user name, host name or home path in the output |
| `logs [-n LINES] [--json]` | recent messages of Norn's services |
| `update`, `uninstall` | passed to the Deck installer (`update`, `--uninstall`) |
| `--version`, `--help` | |

Switches of the root part (`on`, `off`, `core_split`, `cache_split`, `pause`) go through `norn-control` and polkit. On the
machine itself no password is asked. Over SSH an administrator password is needed: with a terminal, `norn` runs
`pkttyagent` for the call so that it can be typed there. An account without a password has to set one first (`passwd`).

On the Steam Deck `core_split`, `cache_split`, `pause` and `ram_cache` are not available yet and cannot be switched on.

## JSON

`status`: `version`, `layout` (`slice`, `scopes`, `unknown`), `helper` (`ok`, `not running`, `stale`, `not installed`,
`not set up`, `unavailable`), `error`, `watcher` (`running`, `not running`, `unknown`), `protection` (`on`, `off`,
`unknown`), `game_active`, `games` (`[{appid, name}]`), `features` (name to `{on, supported, applied, reason}` for
`core_split`, `cache_split`, `pause`, `ram_cache`, `frame_times`), `protected_mib` (number or null), `game_scopes`,
`companion_scopes`. Exit 3 when `helper` is not `ok`; the object is still printed.

`games`: `games` (`[{appid, name, shortcut, cores, running}]`, `cores` is `default`, `all`, `physical` or a number),
`default_cores`.

`game`: `appid`, `name`, `cores`, `default_cores`, `norn_run`.

`options`: `appid`, `entries` (`[{name, shortcut, current, proposed, reason, applied}]`).

`companion list`: `companions` (`[{name, match, enabled}]`), `file` (`ok`, `missing`, `corrupt`).

`doctor`: `version`, `rows` (`[{id, item, status, found, todo}]`, plus `marked` on the rows of the health check).

`logs`: `helper`, `watcher` (lists of lines).
