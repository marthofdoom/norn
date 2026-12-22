#!/bin/bash
# Builds the Steam Deck release files from a git commit: norn-deck-VERSION.tar.gz, deck-install.sh and SHA256SUMS. The same
# commit gives the same bytes. Usage: packaging/build-deck.sh OUTDIR [COMMIT]   (COMMIT defaults to HEAD)
# The tarball holds deck/MANIFEST, every file it lists and the installer's own files; a missing one, or one without the
# norn-managed-file line (the installer replaces and removes only such files), is an error. A SHA256SUMS already in OUTDIR
# keeps its lines for other files: a release has one SHA256SUMS.
set -euo pipefail
src=$(dirname "$(dirname "$(readlink -f "$0")")")
out=${1:?usage: build-deck.sh OUTDIR [COMMIT]}
rev=${2:-HEAD}
[ -d "$out" ] || { echo "no such directory: $out" >&2; exit 1; }
die() { echo "error: $*" >&2; exit 1; }
commit=$(git -C "$src" rev-parse --verify "$rev^{commit}")
epoch=$(git -C "$src" log -1 --format=%ct "$commit")
show() { git -C "$src" show "$commit:$1"; }
ver=$(show src/norn_version.py | sed -n 's/^VERSION = "\(.*\)"/\1/p')
[ -n "$ver" ] || die "no version in src/norn_version.py"
[ "$(show deck/deck-install.sh | sed -n 's/^NORN_VERSION="\(.*\)"/\1/p')" = "$ver" ] \
    || die "NORN_VERSION in deck/deck-install.sh is not $ver"
work=$(mktemp -d)
trap 'rm -rf "${work:?}"' EXIT

# add PATH MODE: the file as committed
add() {
    mkdir -p "$work/tree/$(dirname "$1")"
    show "$1" > "$work/tree/$1" 2>/dev/null || die "$1 is listed but not in the commit"
    chmod "$2" "$work/tree/$1"
}
add deck/MANIFEST 644
add deck/deck-install.sh 755
for f in norn_proton.py norn_steamopts.py norn_common.py; do add "src/$f" 644; done
while IFS=$'\t' read -r source dest mode owner; do
    case $source in ""|"#"*) continue ;; /*|*..*) die "bad source in deck/MANIFEST: $source" ;; esac
    [ -n "$owner" ] || die "bad line in deck/MANIFEST: $source"
    add "$source" "$mode"
    grep -q norn-managed-file "$work/tree/$source" || die "$source has no norn-managed-file line"
done < "$work/tree/deck/MANIFEST"

name=norn-deck-$ver.tar.gz
(cd "$work/tree" && find . -type f | sed 's|^\./||' | LC_ALL=C sort \
    | tar --no-recursion --format=ustar --owner=0 --group=0 --numeric-owner --mtime="@$epoch" -cf - -T -) | gzip -n -9 > "$out/$name"
show deck/deck-install.sh > "$out/deck-install.sh"
chmod 755 "$out/deck-install.sh"
touch "$out/SHA256SUMS"
{ awk -v a="$name" '$2 != a && $2 != "deck-install.sh"' "$out/SHA256SUMS"
  (cd "$out" && sha256sum "$name" deck-install.sh); } > "$work/SHA256SUMS"
cp "$work/SHA256SUMS" "$out/SHA256SUMS"
echo "built $out/$name ($ver from $commit)"
