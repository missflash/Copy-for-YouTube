#!/bin/bash
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_PATH="$SCRIPT_DIR/copy_for_youtube.py"
PYTHON_BIN="/bin/python3"

# DSM starts both the hourly copy and the daily report at 09:00.
# Lock the shared script directory for the lifetime of the Python process.
if ! command -v flock >/dev/null 2>&1; then
    printf '%s\n' 'Copy for YouTube requires flock to serialize runs.' >&2
    exit 1
fi
if flock --exclusive --timeout 1800 --conflict-exit-code 75 "$SCRIPT_DIR" "$PYTHON_BIN" "$SCRIPT_PATH" "$@"; then
    exit 0
else
    status=$?
    if [ "$status" -eq 75 ]; then
        printf '%s\n' 'Copy for YouTube waited 30 minutes for an earlier run.' >&2
    fi
    exit "$status"
fi
