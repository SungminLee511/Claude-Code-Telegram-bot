# shellcheck shell=bash
# Shared by restart_bot.sh, start_bot.sh and supervise.sh. Source it, don't run it.
#
# Must work with macOS as shipped: bash 3.2 and BSD tools. No mapfile, no
# `pgrep -a` (on macOS that flag means something else and prints no command
# line, which would make "main only" match every bot).

# PIDs of one bot's process. Only a Python process running `-m src.main` with
# exactly this bot's config file counts, so a shell or editor that merely
# mentions those words is never matched, and neither is another bot.
bot_pids() {
    local want=""
    [ "$1" = "main" ] || want="$1.env"
    ps -axww -o pid=,args= 2>/dev/null | awk -v want="$want" '
        {
            exe = $2; sub(/.*\//, "", exe)
            if (exe ~ /^(ba|da|z|k)?sh$/ || exe == "nohup" || exe == "awk") next
            at = match($0, /[Pp]ython[0-9.]*( -[A-Za-z]+)* -m src\.main( |$)/)
            if (!at) next
            cfg = ""
            if (match($0, /--config-file[ =]+[^ ]+/)) {
                cfg = substr($0, RSTART, RLENGTH)
                sub(/^--config-file[ =]+/, "", cfg); sub(/.*\//, "", cfg)
            }
            if (cfg == want) print $1
        }'
}

# --- macOS: a bot installed with macos/install.sh belongs to launchd, which
# restarts it whenever it exits. Killing it and starting another by hand would
# leave two running, so those bots are controlled through launchctl instead.

bot_agent() { echo "gui/$(id -u)/com.claude-telegram-bot.$1"; }
bot_plist() { echo "$HOME/Library/LaunchAgents/com.claude-telegram-bot.$1.plist"; }

bot_is_agent() { [ "$(uname -s)" = "Darwin" ] && [ -f "$(bot_plist "$1")" ]; }

# bot_agent_start <bot_id> [-k]    -k also restarts it if it is running
bot_agent_start() {
    if launchctl print "$(bot_agent "$1")" >/dev/null 2>&1; then
        launchctl kickstart ${2:+"$2"} "$(bot_agent "$1")"
    else  # stopped earlier: loading it starts it
        launchctl bootstrap "gui/$(id -u)" "$(bot_plist "$1")"
    fi
}

bot_agent_stop() { launchctl bootout "$(bot_agent "$1")" 2>/dev/null; }
