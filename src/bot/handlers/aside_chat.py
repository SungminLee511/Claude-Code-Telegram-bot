"""Keep talking under a /btw answer.

Each answer has a 💬 Reply button; replying to the answer itself does the same.
A follow-up is asked of a fresh throwaway copy of the same session, with what
was said on the side so far put in front, so it also knows the work's latest
steps and still leaves no trace in the session.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Optional, Tuple

import structlog
from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

logger = structlog.get_logger()

PREFIX = "btw:"
LABEL = "💬 Reply"
PROMPT = "💬 Your side message:"
FORGOTTEN = (
    "I restarted since then and forgot this side chat. Ask again with /btw <question>."
)
_KEPT = 200  # answers that can still be continued
_MAX_HISTORY_CHARS = 30_000


@dataclass(frozen=True)
class Aside:
    """What was said on the side up to one answer."""

    session_id: Optional[str]
    said: Tuple[Tuple[str, str], ...] = ()  # (question, answer), oldest first

    def then(self, question: str, answer: str) -> "Aside":
        return Aside(self.session_id, self.said + ((question, answer),))

    def ask(self, question: str) -> str:
        """The question as the copy gets it."""
        if not self.said:
            return question
        history = "\n\n".join(f"User: {q}\nYou: {a}" for q, a in self.said)
        return (
            "[This side chat so far. The session itself does not contain it.]\n"
            f"{history[-_MAX_HISTORY_CHARS:]}\n\n[The user now says:]\n{question}"
        )


# (chat, message) -> the side chat up to that answer. In memory only.
_asides: "OrderedDict[Tuple[int, int], Aside]" = OrderedDict()


def remember(chat_id: int, message_id: int, aside: Aside) -> None:
    _asides[(chat_id, message_id)] = aside
    while len(_asides) > _KEPT:
        _asides.popitem(last=False)


def keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(LABEL, callback_data=PREFIX)]])


def _is_prompt(message: Any) -> bool:
    user = message.from_user
    return bool(user and user.is_bot and message.text == PROMPT)


def is_followup(message: Any) -> bool:
    """Whether a text message continues a side chat."""
    to = getattr(message, "reply_to_message", None)
    if to is None or not message.text or message.text.startswith("/"):
        return False
    return (message.chat.id, to.message_id) in _asides or _is_prompt(to)


async def take(message: Any) -> Optional[Aside]:
    """The side chat a follow-up belongs to; None when it was forgotten."""
    to = message.reply_to_message
    aside = _asides.get((message.chat.id, to.message_id))
    if _is_prompt(to):
        _asides.pop((message.chat.id, to.message_id), None)
        try:
            await to.delete()
        except Exception as exc:
            logger.debug("Side prompt could not be removed", error=str(exc))
    return aside


async def reply_callback(update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
    """💬 pressed: open the reply box."""
    query = update.callback_query
    chat_id, message_id = query.message.chat.id, query.message.message_id
    aside = _asides.get((chat_id, message_id))
    if aside is None:
        await query.answer(FORGOTTEN, show_alert=True)
        return
    await query.answer()
    prompt = await query.message.reply_text(
        PROMPT,
        reply_markup=ForceReply(input_field_placeholder="Side message"),
    )
    remember(chat_id, prompt.message_id, aside)
