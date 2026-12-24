"""Print the launchd agent that keeps one bot running on macOS.

    python macos/launch_agent.py <bot_id> [--path PATH]

Used by macos/install.sh. launchd runs Python directly, not through a shell
script, so that macOS privacy permissions (Full Disk Access) belong to Python.
"""

import argparse
import plistlib
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def agent(bot_id: str, python: str, repo: Path, path: str) -> dict:
    main = bot_id == "main"
    # launchd itself opens the log and enters the working directory, and it is
    # not allowed into ~/Documents, whatever Python is allowed. So both point
    # elsewhere, and the bot moves into the repo once it runs (src/main.py).
    home = Path.home()
    log = str(home / "Library/Logs" / f"claude-telegram-bot.{bot_id}.log")
    command = [python, "-u", "-m", "src.main"]
    if not main:
        command += ["--config-file", f"{bot_id}.env"]
    return {
        "Label": f"com.claude-telegram-bot.{bot_id}",
        "ProgramArguments": command,
        "WorkingDirectory": str(home),
        # launchd starts with almost no PATH; Claude needs yours to find tools.
        "EnvironmentVariables": {
            "PATH": path,
            "TGBOT_REPO": str(repo),
            # Find `src` through the installed package, never in ~/src.
            "PYTHONSAFEPATH": "1",
        },
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        # Without this, restarting the bot kills its pending wakes and any job
        # Claude left running in the background.
        "AbandonProcessGroup": True,
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("bot_id")
    parser.add_argument("--path", default="/usr/bin:/bin:/usr/sbin:/sbin")
    args = parser.parse_args()
    sys.stdout.buffer.write(
        plistlib.dumps(agent(args.bot_id, sys.executable, REPO, args.path))
    )


if __name__ == "__main__":
    main()
