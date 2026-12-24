"""Telegram requests that wait out a lost internet connection.

A laptop loses its network now and then. Without this, whatever the bot was
sending at that moment is gone: the answer to a long run, or the notice that
starts a wake, and with it the relay behind it.

Only requests that must arrive are held. Edits and drafts are left to fail:
they are sent while Claude streams, are soon out of date, and holding one would
hold up the run itself.
"""

import asyncio
from typing import Any, Tuple

import httpx
import structlog
from telegram.error import NetworkError
from telegram.request import HTTPXRequest

logger = structlog.get_logger()

HELD_METHODS = frozenset(
    {
        "sendMessage",
        "sendPhoto",
        "sendDocument",
        "deleteMessage",  # else "Working..." stays in the chat for good
        "sendChatAction",  # comes first in every turn; failing ends the turn
    }
)

# Never reached Telegram, so it can be sent again for as long as it takes.
NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)

# Cut off half way, it may have arrived. Repeating risks a duplicate, which is
# better than a lost answer, but not without end: a file too big for the line
# would fail like this every time.
MAX_UNSURE = 5

FIRST_DELAY = 1.0
MAX_DELAY = 10.0


class PatientRequest(HTTPXRequest):
    """HTTPXRequest that keeps trying while there is no connection."""

    async def do_request(  # type: ignore[override]
        self, url: str, method: str, *args: Any, **kwargs: Any
    ) -> Tuple[int, bytes]:
        name = url.rsplit("/", 1)[-1]
        if name not in HELD_METHODS:
            return await super().do_request(url, method, *args, **kwargs)

        delay, tries, unsure = FIRST_DELAY, 0, 0
        while True:
            try:
                result = await super().do_request(url, method, *args, **kwargs)
            except NetworkError as exc:  # TimedOut is one too
                cause = exc.__cause__
                if not isinstance(cause, httpx.TransportError):
                    raise
                if not isinstance(cause, NOT_SENT):
                    unsure += 1
                    if unsure >= MAX_UNSURE:
                        raise
                if tries == 0:
                    logger.warning(
                        "No connection to Telegram, holding the request",
                        request=name,
                        error=type(cause).__name__,
                    )
                tries += 1
                await asyncio.sleep(delay)
                delay = min(delay * 2, MAX_DELAY)
            else:
                if tries:
                    logger.info("Held request sent", request=name, retries=tries)
                return result
