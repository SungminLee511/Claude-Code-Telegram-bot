#!/bin/bash
# Set up one bot on macOS: Python environment, then start at login and keep
# running. Safe to run again, e.g. after `git pull`.
#
#   macos/install.sh [bot_id]              default: mac  (reads mac.env)
#   macos/install.sh --prepare             only build .venv and print the program
#                                          that needs Full Disk Access
#   macos/install.sh --uninstall [bot_id]  stop it and stop starting it at login
set -eu
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"
. ./bot_lib.sh

fail() { echo "[install] $*" >&2; exit 1; }

UNINSTALL=""; PREPARE=""
case "${1:-}" in
    --uninstall) UNINSTALL=1; shift ;;
    --prepare) PREPARE=1; shift ;;
esac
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

PROGRAM="$(.venv/bin/python -c 'import os, sys; print(os.path.realpath(sys.executable))')"
if [ -n "$PREPARE" ]; then
    echo "[install] Ready. Give this program Full Disk Access, then run macos/install.sh $BOT"
    echo "$PROGRAM"
    exit 0
fi

ENV_FILE="$BOT.env"; [ "$BOT" = "main" ] && ENV_FILE=".env"
[ -f "$ENV_FILE" ] || fail "$ENV_FILE not found. Start from: cp macos/mac.env.example $ENV_FILE"
if grep -q "CHANGE_ME" "$ENV_FILE"; then fail "fill in the CHANGE_ME values in $ENV_FILE first"; fi
chmod 600 "$ENV_FILE"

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
LOG="$HOME/Library/Logs/claude-telegram-bot.$BOT.log"
if [ -z "$(bot_pids "$BOT")" ]; then
    tail -n 15 "$LOG" 2>/dev/null || true
    fail "the bot did not stay up. If the log above is empty or says 'Operation not permitted', this program still needs Full Disk Access: $PROGRAM"
fi
echo "[install] '$BOT' is running and will start at login. Log: $LOG"
