"""The 🗑 Ignore button under the report of a notification (Slack tag, storage).

Such a wake is marked `"fresh": true` in its file. It starts a session of its
own, and its report gets the button. A press deletes that session, and nothing
else, without asking a model. Once a person has written in the session, the
button is gone, and a press on a leftover one is refused.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

import structlog
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from . import session_picker

logger = structlog.get_logger()

PREFIX = "ignore:"
LABEL = "🗑 Ignore"
# Set by the inject watcher. A real bot's name always ends in "bot".
FRESH_WAKE = "autowake_fresh"

# {"id": session or None while it has none yet}, until a person writes.
_WAKE = "notification_session"
# session -> message that carries its button
_BUTTONS = "ignore_buttons"


def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Look at a message before it runs. True: it starts a notification."""
    via = update.message.via_bot
    if via is None:
        context.user_data.pop(_WAKE, None)
        return False
    if via.username != FRESH_WAKE:
        return False
    # What /new does.
    context.user_data["claude_session_id"] = None
    context.user_data["session_started"] = True
    context.user_data["force_new_session"] = True
    context.user_data[_WAKE] = {"id": None}
    return True


async def answered(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A person wrote: the session they write in can no longer be ignored."""
    if update.message.via_bot is not None:
        return
    session_id = context.user_data.get("claude_session_id")
    message_id = context.user_data.get(_BUTTONS, {}).pop(session_id, None)
    if message_id:
        await _take_off(context, update.message.chat_id, message_id)


def keyboard(
    context: ContextTypes.DEFAULT_TYPE, session_id: Optional[str], started_new: bool
) -> Optional[InlineKeyboardMarkup]:
    """The button for this reply, or None when it is not a notification's."""
    wake = context.user_data.get(_WAKE)
    if not wake or not session_id:
        return None
    if wake["id"] is None and started_new:
        wake["id"] = session_id
    if wake["id"] != session_id:
        return None
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(LABEL, callback_data=f"{PREFIX}{session_id}")]]
    )


async def shown(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, session_id: str, message_id: int
) -> None:
    """Remember where the button is; only the newest reply keeps one."""
    buttons: Dict[str, int] = context.user_data.setdefault(_BUTTONS, {})
    before = buttons.get(session_id)
    buttons[session_id] = message_id
    if before:
        await _take_off(context, chat_id, before)


async def _take_off(context: Any, chat_id: int, message_id: int) -> None:
    try:
        await context.bot.edit_message_reply_markup(
            chat_id=chat_id, message_id=message_id, reply_markup=None
        )
    except Exception as exc:
        logger.debug("Ignore button could not be removed", error=str(exc))


def delete_files(index: Any, session_id: str) -> List[Path]:
    """Delete the session's transcripts, with what belongs to them."""
    found = list(index.projects_dir.glob(f"*/{session_id}.jsonl"))
    if index.chats_dir is not None:
        found += index.chats_dir.glob(f"{session_id}.jsonl")
    for file in found:
        shutil.rmtree(file.with_suffix(""), ignore_errors=True)
        file.unlink(missing_ok=True)
    return found


async def ignore_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Delete the session. Queued like a message, so never during a turn."""
    query = update.callback_query
    session_id = query.data[len(PREFIX) :]
    user_id = query.from_user.id
    chat_id = query.message.chat.id

    async def toast(text: str) -> None:
        try:  # too late when the press waited for a long turn
            await query.answer(text)
        except Exception as exc:
            logger.debug("Ignore press could not be answered", error=str(exc))

    integration = context.bot_data["claude_integration"]
    info = await integration.get_session_info(session_id, user_id)
    buttons = context.user_data.get(_BUTTONS, {})
    known = buttons.pop(session_id, None) is not None
    await _take_off(context, chat_id, query.message.message_id)
    if info is None:
        await toast("Not a session of this bot.")
        return
    # After a restart nothing is remembered; then only the report itself may
    # have been said in it.
    if not known and info["messages"] > 1:
        await toast("Already in use, kept.")
        await context.bot.send_message(
            chat_id, "This session was already used, so I kept it. /new starts another."
        )
        return

    current = context.user_data.get("claude_session_id")
    if not current and not context.user_data.get("force_new_session"):
        current = session_id  # after a restart: do not resume an older one
    await integration.session_manager.remove_session(session_id)
    gone = delete_files(session_picker.get_index(context), session_id)
    logger.info("Notification ignored", session_id=session_id, files=len(gone))
    await toast("Deleted")
    if current == session_id:
        context.user_data.pop(_WAKE, None)
        context.user_data["claude_session_id"] = None
        context.user_data["session_started"] = True
        context.user_data["force_new_session"] = True
        text = "🗑 Ignored\n🏂 New session"
    else:
        text = "🗑 Ignored. The open session stays."
    await context.bot.send_message(chat_id, text)
