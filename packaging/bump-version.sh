#!/bin/bash
# packaging/bump-version.sh X.Y.Z: sets the version in every place; src/norn_version.py is the source of truth.
set -euo pipefail
v=${1:?usage: bump-version.sh X.Y.Z}
[[ $v =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "not a version: $v" >&2; exit 1; }
cd "$(dirname "$(readlink -f "$0")")/.."
sed -i "s/^VERSION = \".*\"/VERSION = \"$v\"/" src/norn_version.py
sed -i "1s/^norn ([^)]*)/norn ($v-1)/" packaging/debian/changelog
sed -i "0,/<release version=\"[^\"]*\"/s//<release version=\"$v\"/" packaging/io.github.marthofdoom.norn.metainfo.xml
sed -i "s/^\(      #     tag: v\).*/\1$v/" packaging/flatpak/io.github.marthofdoom.norn.yml
sed -i "1s/\"norn [0-9][0-9.]*\"/\"norn $v\"/" packaging/debian/*.1
sed -i "s/norn_[0-9][0-9.]*-1_all\.deb/norn_$v-1_all.deb/g" README.md
sed -i "s/^NORN_VERSION=\".*\"/NORN_VERSION=\"$v\"/" deck/deck-install.sh
sed -i "s|releases/download/v[0-9][0-9.]*/deck-install\.sh|releases/download/v$v/deck-install.sh|g" README.md docs/DECK-INSTALL.md
echo "version $v set; add a CHANGELOG.md entry, a debian/changelog entry text and the release date by hand"
