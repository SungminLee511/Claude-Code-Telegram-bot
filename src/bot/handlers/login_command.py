"""/login: sign Claude Code in again from the chat.

Needs no working Claude, which is the point: once the login has expired, the
bot is the only part still able to answer.
"""

import asyncio
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

import structlog
from telegram import Update
from telegram.ext import Application, ContextTypes

from ...claude.login import LoginAttempt, LoginError, auth_status, expiry
from ...config.paths import claude_config_dir
from ..utils.models import _cli_binary

logger = structlog.get_logger()

ATTEMPT_SECONDS = 15 * 60
WARN_BEFORE = timedelta(days=3)
CHECK_EVERY = 6 * 60 * 60
WARN_AGAIN = timedelta(hours=20)
_KST = timezone(timedelta(hours=9))

# What the sign-in page hands out: <code>#<state>, no spaces.
_CODE = re.compile(r"[\w.~+/=-]{8,}#[\w.~+/=-]{8,}")

# user id -> (attempt, the task that gives up on it)
_open: Dict[int, Tuple[LoginAttempt, "asyncio.Task[None]"]] = {}


def is_code(user_id: Optional[int], text: str) -> bool:
    """Whether a plain message is the code an open sign-in waits for."""
    return user_id in _open and bool(_CODE.fullmatch(text.strip()))


def _when(moment: datetime) -> str:
    return moment.astimezone(_KST).strftime("%d %b %Y, %H:%M KST")


async def _drop(user_id: int) -> bool:
    entry = _open.pop(user_id, None)
    if entry is None:
        return False
    entry[1].cancel()
    await entry[0].close()
    return True


async def _give_up(user_id: int, message: Any) -> None:
    await asyncio.sleep(ATTEMPT_SECONDS)
    entry = _open.pop(user_id, None)
    if entry is None:
        return
    await entry[0].close()
    await message.reply_text(
        "The sign-in link has expired. Your login was not changed. "
        "Send /login for a new link."
    )


async def login_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """`/login` sends a link, `/login <code>` finishes, `/login cancel` stops."""
    message = update.effective_message
    user_id = update.effective_user.id
    parts = (message.text or "").split(maxsplit=1)
    argument = parts[1].strip() if len(parts) > 1 else ""

    if argument.lower() == "cancel":
        stopped = await _drop(user_id)
        await message.reply_text(
            "Sign-in cancelled. Your login was not changed."
            if stopped
            else "No sign-in is open."
        )
        return
    if argument:
        await finish(update, argument)
        return

    await _drop(user_id)
    binary = _cli_binary(getattr(context.bot_data.get("settings"), "claude_cli_path", None))
    if not binary:
        await message.reply_text("Claude Code was not found on this machine.")
        return
    attempt = LoginAttempt(binary)
    try:
        link = await attempt.start()
    except LoginError as exc:
        await message.reply_text(f"❌ {exc}")
        return
    _open[user_id] = (attempt, asyncio.create_task(_give_up(user_id, message)))
    logger.info("Sign-in link sent", user_id=user_id)
    await message.reply_text(
        "🔑 Sign in to Claude\n\n"
        "1. Open this link and approve, with the account the bot should use:\n"
        f"{link}\n\n"
        "2. Copy the code it shows and send it here.\n\n"
        "The link works for 15 minutes. Your current login stays until the new "
        "one succeeds. To stop: /login cancel",
        disable_web_page_preview=True,
    )


async def finish(update: Update, code: str) -> None:
    """Hand the code to the open sign-in and report how it went."""
    message = update.effective_message
    user_id = update.effective_user.id
    entry = _open.pop(user_id, None)
    if entry is None:
        await message.reply_text("No sign-in is open. Send /login first.")
        return
    attempt, timer = entry
    timer.cancel()
    try:
        status = await attempt.submit(code.strip())
    except LoginError as exc:
        logger.warning("Sign-in failed", user_id=user_id)
        await message.reply_text(
            f"❌ {exc}\n\nSend /login to try again.", parse_mode=None
        )
        return
    except Exception as exc:
        logger.error("Sign-in failed", user_id=user_id, error=type(exc).__name__)
        await message.reply_text("❌ The sign-in failed. Send /login to try again.")
        return
    logger.info("Signed in", user_id=user_id)
    lines = ["✅ Signed in. New messages use the new login."]
    if status.get("email"):
        lines.append(f"Account: {status['email']}")
    until = expiry(status)
    if until:
        lines.append(f"Valid until: {_when(until)}")
    await message.reply_text("\n".join(lines), parse_mode=None)


def warning(status: Dict[str, Any], now: datetime) -> Optional[str]:
    """What to tell the user about this login, if anything."""
    if not status:
        return None  # could not ask; says nothing about the login
    if not status.get("loggedIn"):
        return "🔑 Claude is signed out on this machine. Send /login to sign in."
    until = expiry(status)
    if until is None or until - now > WARN_BEFORE:
        return None
    if until <= now:
        return "🔑 The Claude login has expired. Send /login to sign in again."
    return f"🔑 The Claude login ends {_when(until)}. Send /login to renew it."


async def login_watch_loop(app: Application, settings: Any) -> None:
    """Warn about an ending login, at most about once a day.

    Bots that share a login share this note too, so only one of them warns.
    """
    note = claude_config_dir() / ".login-warned"
    await asyncio.sleep(60)
    while True:
        try:
            now = datetime.now(timezone.utc)
            binary = _cli_binary(settings.claude_cli_path)
            text = warning(await auth_status(binary), now) if binary else None
            last = note.stat().st_mtime if note.exists() else 0.0
            if text and now.timestamp() - last >= WARN_AGAIN.total_seconds():
                note.touch()
                for user_id in settings.allowed_users or []:
                    await app.bot.send_message(chat_id=user_id, text=text)
        except Exception as exc:
            logger.warning("Login check failed", error=str(exc))
        await asyncio.sleep(CHECK_EVERY)
