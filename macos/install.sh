#!/bin/bash
# Set up one bot on macOS: Python environment, then start at login and keep
# running. Safe to run again, e.g. after `git pull`.
#
#   macos/install.sh [bot_id]              default: mac  (reads mac.env)
#   macos/install.sh --uninstall [bot_id]  stop it and stop starting it at login
set -eu
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"
. ./bot_lib.sh

fail() { echo "[install] $*" >&2; exit 1; }

UNINSTALL=""
if [ "${1:-}" = "--uninstall" ]; then UNINSTALL=1; shift; fi
BOT="${1:-mac}"
case "$BOT" in *[!A-Za-z0-9_-]*|"") fail "bad bot id '$BOT'" ;; esac
[ "$(uname -s)" = "Darwin" ] || fail "this is for macOS only"
PLIST="$(bot_plist "$BOT")"

if [ -n "$UNINSTALL" ]; then
    bot_agent_stop "$BOT" || true
    rm -f "$PLIST"
    echo "[install] '$BOT' stopped and removed from login. Files are untouched."
    exit 0
fi

ENV_FILE="$BOT.env"; [ "$BOT" = "main" ] && ENV_FILE=".env"
[ -f "$ENV_FILE" ] || fail "$ENV_FILE not found. Start from: cp macos/mac.env.example $ENV_FILE"
if grep -q "CHANGE_ME" "$ENV_FILE"; then fail "fill in the CHANGE_ME values in $ENV_FILE first"; fi
chmod 600 "$ENV_FILE"

if [ ! -x .venv/bin/python ]; then
    PY=""
    for c in python3.13 python3.12 python3.11 python3; do
        if command -v "$c" >/dev/null && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
            PY="$c"; break
        fi
    done
    [ -n "$PY" ] || fail "Python 3.11 or newer needed: brew install python@3.12"
    "$PY" -m venv .venv
fi
.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q -e .

mkdir -p "$(dirname "$PLIST")"
bot_agent_stop "$BOT" || true
.venv/bin/python macos/launch_agent.py "$BOT" \
    --path "$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" > "$PLIST"
chmod 600 "$PLIST"
# Unloading finishes in the background, and loading fails until it has.
for _ in 1 2 3 4 5 6 7 8 9 10; do
    if launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null; then break; fi
    sleep 1
done

sleep 5
[ -n "$(bot_pids "$BOT")" ] || fail "the bot did not stay up. See the end of its log: tail bot_$BOT.log"
echo "[install] '$BOT' is running and will start at login."
echo "[install] For Full Disk Access, add this program:"
.venv/bin/python -c 'import os, sys; print("  " + os.path.realpath(sys.executable))'
