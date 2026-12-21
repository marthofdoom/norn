#!/bin/sh
# norn-managed-file
# Development tool: records the kernel events of a running Steam game for offline analysis with frame-analyze.py.
# Usage: sudo tools/frame-capture.sh [--seconds 60] [--wine-log FILE] [--out FILE]
# Start a single-player game first. It changes nothing permanently: see frame_capture.py for what it does.
exec python3 -I "$(dirname "$(readlink -f "$0")")/frame_capture.py" "$@"
