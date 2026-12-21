#!/bin/bash
# Runs every test module in parallel and reports the failures. Usage: tests/run_all.sh
cd "$(dirname "$(readlink -f "$0")")" || exit 1
export QT_QPA_PLATFORM=${QT_QPA_PLATFORM:-offscreen}
out=$(mktemp -d)
for f in test_*.py; do python3 -W error::ResourceWarning -m unittest "${f%.py}" > "$out/$f.log" 2>&1 & done
rc=0
for job in $(jobs -p); do wait "$job" || rc=1; done
for f in "$out"/*.log; do
    if grep -q '^FAILED\|^ERROR' "$f"; then rc=1; echo "== $(basename "$f")"; cat "$f"; fi
done
grep -h '^Ran ' "$out"/*.log | awk '{n+=$2} END {print n " tests"}'
rm -rf "${out:?}"
exit $rc
