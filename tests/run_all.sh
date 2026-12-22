#!/bin/bash
# Runs every test module in parallel and reports the failures. Usage: tests/run_all.sh
case ${BASH##*/} in bash) ;; *) exec bash "$0" "$@" ;; esac      # started with sh: this needs bash
cd "$(dirname "$(readlink -f "$0")")" || exit 1
export QT_QPA_PLATFORM=${QT_QPA_PLATFORM:-offscreen}
out=$(mktemp -d)
for f in test_*.py; do python3 -W error::ResourceWarning -m unittest "${f%.py}" > "$out/$f.log" 2>&1 & done
if python3 -c 'import PyQt6.QtWidgets' 2>/dev/null; then       # the window, headless; never on the real home
    mkdir "$out/shots" "$out/home"
    HOME="$out/home" PYTHONUSERBASE="$(python3 -m site --user-base)" QT_QPA_PLATFORM=offscreen timeout 120 python3 gui_smoke.py "$out/shots" > "$out/gui_smoke.log" 2>&1 &
    smoke_log=$out/gui_smoke.log
fi
rc=0
for job in $(jobs -p); do wait "$job" || rc=1; done
for f in "$out"/*.log; do
    if grep -q '^FAILED\|^ERROR' "$f"; then rc=1; echo "== $(basename "$f")"; cat "$f"; fi
done
grep -h '^Ran ' "$out"/*.log | awk '{n+=$2} END {print n " tests"}'
[ -z "${smoke_log-}" ] || grep -q '^gui smoke ok' "$smoke_log" || { rc=1; echo "== gui_smoke"; tail -30 "$smoke_log"; }
rm -rf "${out:?}"
exit $rc
