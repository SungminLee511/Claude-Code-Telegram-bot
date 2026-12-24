"""Delete a bot's current session and let it start a new one.

    python macos/fresh_session.py            from inside a bot's session

It returns at once and works in the background: it waits until the bot has
finished its reply, deletes that one session and sends the bot /new. No restart
and no message to Claude: the next message starts the new session. Other sessions stay on disk, but this bot no longer resumes them
by itself. If the bot stays busy for an hour, nothing is deleted.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import List

sys.path.insert(0, str(Path(__file__).resolve().parent))
from slack_watch import send_wake  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
QUIET_SECONDS = 20
GIVE_UP_SECONDS = 3600


def busy(bot: str) -> bool:
    """Whether Claude is running under this bot."""
    pids = subprocess.run(
        ["bash", "-c", '. ./bot_lib.sh; bot_pids "$1"', "_", bot],
        cwd=REPO, capture_output=True, text=True, check=True,
    ).stdout.split()
    listing = subprocess.run(
        ["ps", "-axww", "-o", "ppid=,args="], capture_output=True, text=True, check=True
    ).stdout
    for line in listing.splitlines():
        parent, _, command = line.strip().partition(" ")
        if parent in pids and "claude" in command.strip().split(" ")[0]:
            return True
    return False


def wait_until_quiet(bot: str) -> bool:
    end, quiet_since = time.time() + GIVE_UP_SECONDS, time.time()
    while time.time() < end:
        if busy(bot):
            quiet_since = time.time()
        elif time.time() - quiet_since >= QUIET_SECONDS:
            return True
        time.sleep(2)
    return False


def forget(database: Path, session: str) -> int:
    """Stop the bot from resuming; returns the chat to wake."""
    conn = sqlite3.connect(database, timeout=30)
    try:
        row = conn.execute(
            "SELECT user_id FROM sessions WHERE session_id = ?", (session,)
        ).fetchone()
        if not row:
            raise SystemExit(f"{session} is not a session of this bot")
        conn.execute("UPDATE sessions SET is_active = FALSE")
        conn.commit()
        return int(row[0])
    finally:
        conn.close()


def delete(projects: Path, session: str) -> List[Path]:
    gone = []
    for file in list(projects.glob(f"*/{session}.jsonl")):
        shutil.rmtree(file.with_suffix(""), ignore_errors=True)
        file.unlink()
        gone.append(file)
    return gone


def main() -> None:
    bot = os.environ.get("BOT_ID", "")
    session = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if not re.fullmatch(r"\w+", bot) or not re.fullmatch(r"[0-9a-f-]{36}", session):
        sys.exit("run this from inside a bot's session")
    database = REPO / "data" / f"bot_{bot}.db"
    if not database.is_file():
        sys.exit(f"{bot} does not run from {REPO}")
    if "--now" not in sys.argv:
        log = open(Path.home() / f"Library/Logs/fresh-session.{bot}.log", "a")
        subprocess.Popen(
            [sys.executable, "-u", __file__, "--now"], cwd=REPO, stdout=log,
            stderr=log, stdin=subprocess.DEVNULL, start_new_session=True,
        )
        print(f"{session} will be deleted when this reply is out")
        return
    print(time.strftime("%F %T"), bot, session, "waiting")
    if not wait_until_quiet(bot):
        sys.exit("still busy, nothing deleted")
    chat = forget(database, session)
    print("deleted", delete(REPO.parent / ".claude/projects", session))
    send_wake(bot, chat, "/new")
    print(time.strftime("%F %T"), "sent /new")


if __name__ == "__main__":
    main()
