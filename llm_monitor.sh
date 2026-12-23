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
RUNPY=""

# A venv is only reusable when it has BOTH a working python and pip. An
# interrupted `python3 -m venv` (e.g. missing ensurepip on a fresh Debian)
# can leave .venv/bin/python behind without pip — such a venv is removed
# and recreated instead of being reused.
venv_healthy() {
    [ -x "$VENV/bin/python" ] && "$VENV/bin/python" -m pip --version >/dev/null 2>&1
}

if venv_healthy; then
    RUNPY="$VENV/bin/python"                    # healthy venv — reuse it
else
    if [ -d "$VENV" ]; then
        echo "Removing incomplete/broken $VENV ..."
        rm -rf "$VENV"
    fi
    echo "First run: creating local virtualenv ($VENV)..."
    venv_made=0
    if "$PY" -m venv "$VENV" 2>/dev/null && venv_healthy; then
        venv_made=1
    fi
    if [ "$venv_made" = "1" ]; then
        RUNPY="$VENV/bin/python"
        if ! "$RUNPY" -c "import psutil" 2>/dev/null; then
            echo "First run: installing psutil (one-time)..."
            if ! "$RUNPY" -m pip install --quiet --disable-pip-version-check psutil; then
                echo "ERROR: could not install psutil into $VENV — check your internet connection." >&2
                exit 1
            fi
        fi
    elif "$PY" -c "import psutil" 2>/dev/null; then
        RUNPY="$PY"                             # system psutil — no venv needed
        echo "Using system $PY with psutil (no virtualenv)."
    else
        cat >&2 <<'EOF'
ERROR: could not create a working virtualenv (.venv).

Option 1 — venv support, then run this script again:
  Debian/Ubuntu:  sudo apt install python3-venv
  Fedora:         sudo dnf install python3-pip
  Arch:           sudo pacman -S python-pip

Option 2 — system-wide psutil (no venv needed), then run again:
  Debian/Ubuntu:  sudo apt install python3-psutil
  Fedora:         sudo dnf install python3-psutil
  Arch:           sudo pacman -S python-psutil

(Or create the venv yourself:  python3 -m venv .venv)
EOF
        exit 1
    fi
fi

if [ "$MODE" = "ascii" ]; then
    exec "$RUNPY" ascii_app.py "$@"
else
    exec "$RUNPY" app.py "$@"
fi