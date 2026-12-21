#!/bin/bash
# Builds the .deb from a copy of the tree in a temporary directory: packaging/debian is copied to debian/ there (upstream ships
# no debian/), the orig tarball is made from the tree, then dpkg-buildpackage -us -uc runs. Usage: packaging/build-deb.sh OUTDIR
# (OUTDIR must exist; the .deb, .changes and source files are copied there; the temporary work directory is left in place).
set -euo pipefail
here=$(dirname "$(readlink -f "$0")")
src=$(dirname "$here")
out=${1:?usage: build-deb.sh OUTDIR}
[ -d "$out" ] || { echo "no such directory: $out" >&2; exit 1; }
ver=$(sed -n 's/^VERSION = "\(.*\)"/\1/p' "$src/src/norn_version.py")
work=$(mktemp -d)
mkdir "$work/norn-$ver"
# an allow-list of what upstream ships (no .git, caches, build directories), owned by root and with a fixed time, so the tarball
# does not depend on who builds it; SOURCE_DATE_EPOCH overrides the time (default: the date of the changelog entry)
epoch=${SOURCE_DATE_EPOCH:-$(date -u -d "$(sed -n 's/^ -- .*>  //p' "$here/debian/changelog" | head -1)" +%s)}
(cd "$src" && tar --exclude=__pycache__ --exclude='*.pyc' --exclude=packaging/debian \
    --owner=0 --group=0 --numeric-owner --sort=name --mtime="@$epoch" -cf - \
    assets docs root src tests user packaging install.sh LICENSE README.md CHANGELOG.md) | tar -C "$work/norn-$ver" -xf -
(cd "$work" && tar --owner=0 --group=0 --numeric-owner --sort=name --mtime="@$epoch" -cJf "norn_$ver.orig.tar.xz" "norn-$ver")
cp -r "$here/debian" "$work/norn-$ver/debian"
(cd "$work/norn-$ver" && dpkg-buildpackage -us -uc)
cp "$work"/norn_* "$out"/
# the built package must also pass the content checks (shebangs of the root programs, no file outside the layout)
(cd "$src/tests" && NORN_DEB="$out/norn_${ver}-1_all.deb" python3 -m unittest test_packaging.BuiltDeb)
echo "built in $out (work directory $work left in place)"
