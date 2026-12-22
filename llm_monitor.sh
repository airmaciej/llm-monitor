#!/usr/bin/env bash
# LLM Monitor — Linux bootstrap. Author: maciej@gmx.net
#
# Usage:
#   ./llm_monitor.sh            # web dashboard  (http://localhost:8765)
#   ./llm_monitor.sh --ascii    # ASCII terminal GUI
#   any app.py / ascii_app.py flag (--port, --host, --no-browser, ...) works
#
# First run creates ./.venv and installs psutil — the only dependency with
# a compiled part (rich + pynvml are bundled in lib/). Needs internet once.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

MODE="web"
if [ "${1:-}" = "--ascii" ]; then
    MODE="ascii"
    shift
fi

PY=""
for c in python3 python; do
    if command -v "$c" >/dev/null 2>&1 &&
       "$c" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
        PY="$c"
        break
    fi
done
if [ -z "$PY" ]; then
    echo "ERROR: Python 3.9+ required.  e.g.:  sudo apt install python3 python3-venv" >&2
    exit 1
fi

VENV=".venv"
if [ ! -x "$VENV/bin/python" ]; then
    echo "First run: creating local virtualenv (.venv)..."
    if ! "$PY" -m venv "$VENV" 2>/dev/null; then
        echo "ERROR: venv creation failed. On Debian/Ubuntu:" >&2
        echo "         sudo apt install python3-venv" >&2
        exit 1
    fi
fi

if ! "$VENV/bin/python" -c "import psutil" 2>/dev/null; then
    echo "First run: installing psutil (one-time)..."
    "$VENV/bin/pip" install --quiet --disable-pip-version-check psutil
fi

if [ "$MODE" = "ascii" ]; then
    exec "$VENV/bin/python" ascii_app.py "$@"
else
    exec "$VENV/bin/python" app.py "$@"
fi