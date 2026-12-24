# Running a bot on a Mac

The bot runs as you, so Claude can use your files, terminal, SSH keys and
command-line tools. **Anyone who controls your Telegram account then controls
your Mac**, and text Claude reads (web pages, Slack messages, files) may try to
trick it. There is no approval step before risky actions yet.

## Before you start

- Turn on Telegram two-step verification.
- Create a **new** bot with @BotFather. A token already in use on a server
  cannot be used here as well.
- Do not copy the server's `.env` files or `keys` repo. Give the Mac its own.

## Install

Everything can live in one folder. This uses `~/Documents/TELEGRAM_HOME`.

If iCloud syncs your Documents folder (System Settings → your name → iCloud →
Drive → Desktop & Documents), do not put it there: your secrets would be
uploaded, and iCloud may remove files the bot is using. Use `~/TELEGRAM_HOME`.

```bash
brew install python@3.12 git
curl -fsSL https://claude.ai/install.sh | bash

H=~/Documents/TELEGRAM_HOME; mkdir -p "$H"
git clone -b mac https://github.com/SungminLee511/Claude-Code-Telegram-bot.git "$H/tgbot"
CLAUDE_CONFIG_DIR="$H/.claude" ~/.local/bin/claude     # log in once, then quit

cd "$H/tgbot"
cp macos/mac.env.example mac.env                       # replace every CHANGE_ME
cp CLAUDE_EXAMPLE.md "$H/CLAUDE_TELEGRAM.md"           # replace the <placeholders>
macos/install.sh --prepare     # prints a program: give it Full Disk Access, see below
macos/install.sh
```

Then message the bot. If nothing comes back:
`tail -50 ~/Library/Logs/claude-telegram-bot.mac.log`

`CLAUDE_TELEGRAM.md` tells Claude to ask before risky actions. Claude follows
that as a rule, but nothing enforces it.

## Permissions

macOS blocks Documents, Desktop, Downloads and other apps' data until you allow
it. **A bot inside Documents cannot even start without this.** In System
Settings → Privacy & Security → Full Disk Access, add the program printed by
`macos/install.sh --prepare` (in the file picker, Cmd+Shift+G lets you paste a
path). Upgrading Python can mean doing this again.

To let Claude control apps, add the same program under Accessibility and Screen
Recording. For Automation, macOS asks per app the first time.

If the bot still will not start from Documents, move the folder out and leave a
link: `mv ~/Documents/TELEGRAM_HOME ~/ && ln -s ~/TELEGRAM_HOME ~/Documents/`,
change the paths in `mac.env`, delete `tgbot/.venv` and install again.

If macOS asks whether `security` may read "Claude Code-credentials", that is
the usage line in the bot's header. Denying it only hides that line.

## Staying awake

When the Mac sleeps, the bot stops answering, and wakes fire late. Turn on
System Settings → Battery → Options → "Prevent automatic sleeping on power
adapter when the display is off", and keep it plugged in. A MacBook still
sleeps with the lid closed unless a display is connected.

The bot starts when you **log in**, not at power-on.

## SSH and Slack

- **SSH:** if `ssh myserver` works in Terminal without asking anything, it works
  for Claude. For keys with a passphrase, add `UseKeychain yes` and
  `AddKeysToAgent yes` to `~/.ssh/config` and run
  `ssh-add --apple-use-keychain <key>` once.
- **Slack:** connect it in your claude.ai connector settings, with the account
  the bot's `claude` is logged in to. This does not depend on the Mac.

## Daily use

| | |
|---|---|
| Restart | `./restart_bot.sh mac`, or `/restart` in the chat |
| Claude login ending | `/login` in the chat, from any device; the bot warns 3 days before |
| Update | `git pull && macos/install.sh` |
| Log | `tail -f ~/Library/Logs/claude-telegram-bot.mac.log` |
| Turn off | `macos/install.sh --uninstall` |
