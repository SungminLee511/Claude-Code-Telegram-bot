#!/bin/bash
# remote_wake.sh — wake a bot here when a flag file on another machine turns true.
#
# Usage:
#     ./remote_wake.sh --host SSH_NAME --flag REMOTE_PATH --timeout DURATION \
#         --message "TEXT" [--log REMOTE_PATH] [--bot BOT_ID]
#     ./remote_wake.sh --cancel --host SSH_NAME --flag REMOTE_PATH [--bot BOT_ID]
#
# Like wake_when.sh, but the flag (and the log, whose last 20 lines are added to
# the wake) live on the SSH host. The job there writes "true" into the flag and
# needs to know nothing about bots. One SSH connection stays open and the host
# checks the flag every second, so the wake comes within a few seconds.
#
# One watch per bot, host and flag: setting it again replaces the earlier one.
# Paths must be absolute: "~" would mean this machine's home, not the host's.
#
# REMOTE_WAKE_HOLD (seconds per connection, default 300) exists for tests only.
set -euo pipefail

usage() { sed -n '2,/^set /p' "$0" | sed '$d; s/^# \{0,1\}//'; }

HOST=""; FLAG=""; TIMEOUT=""; MESSAGE=""; LOG=""; CANCEL=""; BOT="${BOT_ID:-main}"
while [ $# -gt 0 ]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --cancel) CANCEL=1; shift ;;
        --host|--flag|--timeout|--message|--log|--bot)
            [ $# -ge 2 ] || { echo "remote_wake: $1 needs a value" >&2; exit 2; }
            case "$1" in
                --host) HOST="$2" ;; --flag) FLAG="$2" ;; --timeout) TIMEOUT="$2" ;;
                --message) MESSAGE="$2" ;; --log) LOG="$2" ;; --bot) BOT="$2" ;;
            esac
            shift 2 ;;
        *) echo "remote_wake: unknown argument: $1" >&2; exit 2 ;;
    esac
done
[[ "$HOST" =~ ^[A-Za-z0-9][A-Za-z0-9._@-]*$ ]] || { echo "remote_wake: bad or missing --host" >&2; exit 2; }
[[ "$BOT" =~ ^[A-Za-z0-9_-]+$ ]] || { echo "remote_wake: bad --bot '$BOT'" >&2; exit 2; }
for p in "$FLAG" "${LOG:-/}"; do
    case "$p" in
        "$HOME"/*) echo "remote_wake: '$p' is a path on this machine; give the one on $HOST" >&2; exit 2 ;;
        /*) ;;
        *) echo "remote_wake: paths must be absolute on $HOST: '$p'" >&2; exit 2 ;;
    esac
done

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIR="${INJECT_DIR:-/tmp/claude_inject}/.remote/$BOT.$HOST.$(printf %s "$FLAG" | tr -c 'A-Za-z0-9._-' _)"

# The reader and the wake it feeds, from the last time this was set. A recorded
# pid may since belong to something else, so check what it runs.
if [ -f "$DIR/pids" ]; then
    for pid in $(cat "$DIR/pids"); do
        case "$(ps -ww -o args= -p "$pid" 2>/dev/null || true)" in
            # The reader leads a process group, which includes its ssh.
            *"remote wake ("*) kill -- "-$pid" 2>/dev/null || true ;;
            *"conditional wake ("*) kill "$pid" 2>/dev/null || true ;;
        esac
    done
    rm -rf "$DIR"
    [ -z "$CANCEL" ] || { echo "remote wake cancelled"; exit 0; }
fi
[ -z "$CANCEL" ] || { echo "no such remote wake"; exit 0; }

( umask 077; mkdir -p "$DIR" )
SET="$(WAKE_WHEN_POLL=1 "$HERE/wake_when.sh" --flag "$DIR/flag" --timeout "$TIMEOUT" \
    --message "$MESSAGE" --log "$DIR/log" --bot "$BOT")" || { rm -rf "$DIR"; exit 2; }
WAKE_PID="$(printf %s "$SET" | sed -n 's/.*(pid=\([0-9]*\).*/\1/p')"

export RW_HOST="$HOST" RW_DIR="$DIR" RW_WAKE="$WAKE_PID" RW_HOLD="${REMOTE_WAKE_HOLD:-300}"
RW_FLAG="$(printf %q "$FLAG")"; RW_LOG="${LOG:+$(printf %q "$LOG")}"; export RW_FLAG RW_LOG
IFS= read -r -d '' WORKER <<'EOF' || true
# A connection of its own: a shared one can hang after the machine slept.
far() {
    ssh -n -o BatchMode=yes -o ConnectTimeout=20 -o ControlPath=none -o LogLevel=ERROR \
        -o ServerAliveInterval=10 -o ServerAliveCountMax=3 "$RW_HOST" "$1" 2>"$RW_DIR/err"
}
# Runs on the host: answers as soon as the flag is true, else after a while, so
# that nothing stays behind there for long when this side goes away.
check="for ((i = 0; i < $RW_HOLD; i++)); do
    v=; [ -f $RW_FLAG ] && read -r -n 64 v < $RW_FLAG
    case \"\$v\" in [Tt][Rr][Uu][Ee]*|1) echo true; ${RW_LOG:+tail -n 20 $RW_LOG}; exit 0 ;; esac
    sleep 1
done; echo waiting"
check="bash -c $(printf %q "$check")"
while kill -0 "$RW_WAKE" 2>/dev/null; do   # until the wake fired or timed out
    if value="$(far "$check")"; then
        rm -f "$RW_DIR/log"
        if [ "${value%%$'\n'*}" = true ]; then  # then the log, in the same answer
            case "$value" in *$'\n'*) printf '%s\n' "${value#*$'\n'}" > "$RW_DIR/log" ;; esac
            echo true > "$RW_DIR/flag"
            exit 0
        fi
    else  # shown if the wake times out like this
        { echo "Last try at $(date): could not read the flag on $RW_HOST"; tail -n 3 "$RW_DIR/err"; } > "$RW_DIR/log"
        sleep 10
    fi
done
EOF
set -m  # a process group of its own, so that all of it can be stopped
nohup bash -c "$WORKER" "remote wake (bot=$BOT host=$HOST)" > /dev/null 2>&1 &
echo "$! $WAKE_PID" > "$DIR/pids"
disown
echo "remote wake set: $HOST:$FLAG timeout=$TIMEOUT (bot=$BOT)"
