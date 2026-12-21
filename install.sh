#!/bin/bash
# sudo ./install.sh              root part: helper service, sysctl file, gamemode GPU file, /etc/norn.conf (all off)
# sudo ./install.sh --game-mode  as above, and /etc/norn.conf with CORE_SPLIT and CACHE_SPLIT on (marked file only)
# ./install.sh --user            per-user part (no sudo): app, watcher service, slice drop-ins, desktop entry
# sudo ./install.sh uninstall    remove the root part
# ./install.sh --user uninstall  remove the per-user part
# Only files carrying MARK are ever replaced or removed; anything else is reported and left alone.
# Test hooks: ROOT_PREFIX (prepended to /usr/local and /etc; also lifts the root check), PROC_SWAPS, DRM_DIR.
set -uo pipefail
APP_NAME="Norn"            # display name, used in messages only
APP_ID=norn                # stem of installed file and unit names
MARK=norn-managed-file     # present in every file this installer writes
cd "$(dirname "$(readlink -f "$0")")" || exit 1
RP=${ROOT_PREFIX:-}
PROC_SWAPS=${PROC_SWAPS:-/proc/swaps}
DRM_DIR=${DRM_DIR:-/sys/class/drm}
GAME_MODE=     # set by --game-mode
FAILED=()      # steps that failed
SKIPPED=()     # files left alone because we did not write them
warn() { echo "warning: $*" >&2; }
note() { echo "$*"; }
die() { echo "error: $*" >&2; exit 1; }
fail() { FAILED+=("$1"); warn "failed: $1"; }

# run NAME CMD...: run a step; record it by name if it fails.
run() { local n=$1; shift; "$@" || { fail "$n"; return 1; }; }

# directives FILE: the file without comments and blank lines.
directives() { grep -vE '^[[:space:]]*([#;]|$)' "$1"; }

# put_file SRC DEST MODE [dropin]: install, unless DEST exists, differs and was not written by us.
# With "dropin", an unmarked DEST with the same directives as SRC is replaced by the marked one.
# Returns 0 only if DEST now holds our file.
put_file() {
    local src=$1 dest=$2 mode=$3 kind=${4:-}
    if [ -e "$dest" ] && ! cmp -s "$src" "$dest" && ! grep -qs "$MARK" "$dest"; then
        if [ "$kind" = dropin ] && [ "$(directives "$src")" = "$(directives "$dest")" ]; then
            note "$dest has the same settings as ours; replacing it with the marked copy"
        else
            warn "$dest exists and was not written by this installer; skipped"; SKIPPED+=("$dest"); return 1
        fi
    fi
    if install -D -m "$mode" "$src" "$dest"; then note "installed $dest"; return 0; fi
    fail "install $dest"; return 1
}
remove_file() {   # delete only if we wrote it
    [ -e "$1" ] || [ -L "$1" ] || return 0
    if grep -qs "$MARK" "$1"; then
        if rm -f "$1"; then note "removed $1"; else fail "remove $1"; fi
    else warn "$1 was not written by this installer; left in place"; SKIPPED+=("$1"); fi
}
check_deps() {   # check_deps "cmd|debian|arch|fedora" ...
    local e cmd deb arch fed missing=0
    for e in "$@"; do
        IFS='|' read -r cmd deb arch fed <<< "$e"
        if ! eval "$cmd" >/dev/null 2>&1; then
            warn "missing: $deb (Debian/Ubuntu), $arch (Arch), $fed (Fedora)"; missing=1
        fi
    done
    return $missing
}
amdgpu_card() {   # prints the number of the amdgpu card with the most VRAM; card numbers can change between boots
    local c n v best=-1 bestn=
    for c in "$DRM_DIR"/card[0-9]*; do
        [[ $c =~ card[0-9]+$ ]] || continue
        [ "$(basename "$(readlink -f "$c/device/driver" 2>/dev/null)")" = amdgpu ] || continue
        n=${c##*card}; v=$(cat "$c/device/mem_info_vram_total" 2>/dev/null); v=${v:-0}
        if (( v > best )); then best=$v; bestn=$n; fi
    done
    [ -n "$bestn" ] && echo "$bestn"
}
need_sudo_uid() {
    [ -n "$RP" ] || [ "$EUID" = 0 ] || die "run with sudo"
    [[ ${SUDO_UID:-} =~ ^[0-9]+$ ]] && [ "$SUDO_UID" != 0 ] || die "run it with sudo from your own account (SUDO_UID is missing or 0)"
}
finish() {   # finish MESSAGE-ON-SUCCESS
    if [ ${#FAILED[@]} -gt 0 ]; then
        echo "$APP_NAME: finished WITH PROBLEMS. Failed: $(IFS=,; echo "${FAILED[*]}")" >&2
    fi
    if [ ${#SKIPPED[@]} -gt 0 ]; then
        echo "$APP_NAME: left alone (not written by this installer): $(IFS=,; echo "${SKIPPED[*]}")" >&2
    fi
    if [ ${#FAILED[@]} -gt 0 ] || [ ${#SKIPPED[@]} -gt 0 ]; then exit 1; fi
    note "$1"; exit 0
}

# install_conf DEST: /etc/norn.conf. A plain install writes the all-off file only when none exists and never changes
# an existing one. --game-mode writes the CORE_SPLIT/CACHE_SPLIT on version, and replaces only a marked file.
install_conf() {
    local dest=$1 tmp
    if [ -n "$GAME_MODE" ]; then
        if [ -e "$dest" ] && ! grep -qs "$MARK" "$dest"; then
            warn "$dest exists and was not written by this installer; game mode settings not written"
            SKIPPED+=("$dest"); return 1
        fi
        tmp=$(mktemp) || { fail "mktemp"; return 1; }
        local src=root/norn.conf k
        [ -e "$dest" ] && src=$dest      # a marked file: change only these two keys, keep every other line
        cp "$src" "$tmp" || { fail "install $dest"; rm -f "$tmp"; return 1; }
        [ -n "$(tail -c1 "$tmp")" ] && echo >> "$tmp"      # a last line without a newline
        for k in CORE_SPLIT CACHE_SPLIT; do
            if grep -q "^$k=" "$tmp"; then sed -i "s/^$k=.*/$k=on/" "$tmp"; else echo "$k=on" >> "$tmp"; fi
        done
        install -D -m 644 "$tmp" "$dest" && note "installed $dest with game mode on" || fail "install $dest"
        rm -f "$tmp"
    elif [ -e "$dest" ] || [ -L "$dest" ]; then
        note "kept existing $dest"
    else
        put_file root/norn.conf "$dest" 644
    fi
}

root_install() {
    need_sudo_uid
    local sbin=$RP/usr/local/sbin etc=$RP/etc card tmp helper_ok=0 unit_ok=0
    check_deps "command -v python3|python3|python|python3" "command -v gamemoded|gamemode|gamemode|gamemode" \
        || warn "continuing; install the packages above"
    put_file root/norn "$sbin/$APP_ID" 755 && helper_ok=1
    put_file "root/$APP_ID@.service" "$etc/systemd/system/$APP_ID@.service" 644 && unit_ok=1
    tmp=$(mktemp) || { fail "mktemp"; tmp=; }
    if [ -n "$tmp" ]; then
        if grep -qs zram "$PROC_SWAPS"; then cp root/90-norn.conf "$tmp"
        else sed '/zram/d;/^vm\.\(swappiness\|page-cluster\)/d' root/90-norn.conf > "$tmp"; fi
        put_file "$tmp" "$etc/sysctl.d/90-$APP_ID.conf" 644 && { [ -n "$RP" ] || run "sysctl" sysctl -q -p "$etc/sysctl.d/90-$APP_ID.conf"; }
        if card=$(amdgpu_card); then
            if [ -e "$etc/gamemode.ini" ] && ! grep -qs "$MARK" "$etc/gamemode.ini"; then
                warn "$etc/gamemode.ini exists and was not written by this installer; GPU settings skipped"
                SKIPPED+=("$etc/gamemode.ini")
            elif sed "s/@GPU@/$card/" root/gamemode-etc.ini.in > "$tmp"; then
                put_file "$tmp" "$etc/gamemode.ini" 644
            else fail "gamemode.ini"; fi
        else
            note "no amdgpu card found; $etc/gamemode.ini not written"
        fi
        rm -f "$tmp"
    fi
    install_conf "$etc/norn.conf"
    if [ $helper_ok = 1 ] && [ $unit_ok = 1 ]; then
        run "daemon-reload" systemctl daemon-reload \
            && run "enable $APP_ID@$SUDO_UID" systemctl enable "$APP_ID@$SUDO_UID.service" \
            && run "restart $APP_ID@$SUDO_UID" systemctl restart "$APP_ID@$SUDO_UID.service"
    else
        warn "helper or unit was not written by this installer; service not enabled or started"
    fi
    finish "$APP_NAME: root part installed for user id $SUDO_UID. Now run ./install.sh --user as that user."
}

root_uninstall() {
    need_sudo_uid
    local sbin=$RP/usr/local/sbin etc=$RP/etc u units
    units=$( { systemctl list-units --all --plain --no-legend "$APP_ID@*.service"
               systemctl list-unit-files --plain --no-legend "$APP_ID@*.service"; } 2>/dev/null \
             | grep -oE "$APP_ID@[0-9]+\.service"; echo "$APP_ID@$SUDO_UID.service" )
    for u in $(echo "$units" | sort -u); do
        systemctl disable --now "$u" 2>/dev/null
    done
    remove_file "$sbin/$APP_ID"
    remove_file "$etc/systemd/system/$APP_ID@.service"
    remove_file "$etc/sysctl.d/90-$APP_ID.conf"
    remove_file "$etc/gamemode.ini"
    remove_file "$etc/norn.conf"
    run "daemon-reload" systemctl daemon-reload
    finish "$APP_NAME: removed. Swap and reclaim settings revert at the next boot."
}

user_install() {
    [ "$EUID" != 0 ] || die "run --user as your normal user, without sudo"
    local lib=$HOME/.local/lib/$APP_ID bin=$HOME/.local/bin cfg=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
    local apps=${XDG_DATA_HOME:-$HOME/.local/share}/applications f d tmp
    check_deps "python3 -c 'import PyQt6.QtWidgets'|python3-pyqt6|python-pyqt6|python3-pyqt6" \
        "python3 -c 'import dbus'|python3-dbus|python-dbus|python3-dbus" \
        "command -v gamemoded|gamemode|gamemode|gamemode" || warn "continuing; install the packages above"
    for f in src/*.py; do put_file "$f" "$lib/$(basename "$f")" 755; done
    for f in norn-watch norn-gui; do
        if tmp=$(mktemp); then
            printf '#!/bin/sh\n# %s\nexec python3 "%s/%s.py" "$@"\n' "$MARK" "$lib" "$f" > "$tmp"
            put_file "$tmp" "$bin/$f" 755; rm -f "$tmp"
        else fail "mktemp"; fi
    done
    if tmp=$(mktemp); then
        sed "s|@BINDIR@|$bin|" user/norn-gui.desktop > "$tmp"
        put_file "$tmp" "$apps/norn-gui.desktop" 644; rm -f "$tmp"
    else fail "mktemp"; fi
    put_file user/norn-watch.service "$cfg/norn-watch.service" 644
    for d in gaming.slice.d session.slice.d app-steam@.service.d app-.service.d; do
        for f in user/$d/*.conf; do put_file "$f" "$cfg/$d/$(basename "$f")" 644 dropin; done
    done
    run "daemon-reload" systemctl --user daemon-reload \
        && run "enable watcher" systemctl --user enable norn-watch.service \
        && run "restart watcher" systemctl --user restart norn-watch.service
    finish "$APP_NAME: per-user part installed. Memory protection also needs the root part (sudo ./install.sh)."
}

user_uninstall() {
    [ "$EUID" != 0 ] || die "run --user as your normal user, without sudo"
    local lib=${HOME:?}/.local/lib/$APP_ID bin=${HOME:?}/.local/bin cfg=${XDG_CONFIG_HOME:-${HOME:?}/.config}/systemd/user
    local apps=${XDG_DATA_HOME:-${HOME:?}/.local/share}/applications f d
    systemctl --user disable --now norn-watch.service 2>/dev/null
    remove_file "$cfg/norn-watch.service"
    for d in gaming.slice.d session.slice.d app-steam@.service.d app-.service.d; do
        for f in user/$d/*.conf; do remove_file "$cfg/$d/$(basename "$f")"; done
        rmdir "${cfg:?}/${d:?}" 2>/dev/null
    done
    remove_file "$apps/norn-gui.desktop"
    remove_file "$bin/norn-watch"; remove_file "$bin/norn-gui"
    for f in src/*.py; do remove_file "$lib/$(basename "$f")"; done
    rmdir "${lib:?}" 2>/dev/null
    run "daemon-reload" systemctl --user daemon-reload
    finish "$APP_NAME: removed. Your companion list in ${XDG_CONFIG_HOME:-$HOME/.config}/$APP_ID was kept."
}

if [ "${1:-}" = --user ]; then
    case "${2:-}" in "") user_install;; uninstall) user_uninstall;; *) die "unknown argument: $2";; esac
else
    case "${1:-}" in "") root_install;; --game-mode) GAME_MODE=1; root_install;; uninstall) root_uninstall;; *) die "unknown argument: $1";; esac
fi
