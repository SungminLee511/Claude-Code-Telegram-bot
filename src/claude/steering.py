"""Pass user messages into a Claude run that is already going (``/tell``).

The CLI accepts new user messages on stdin at any time. One that arrives
mid-run is folded in before the next model call; one that arrives as the run
is finishing starts another turn, with its own result. Either way the CLI
echoes the message back (``--replay-user-messages``) at the moment the model
gets it, and that echo is what tells "sent" apart from "seen".
"""

import asyncio
import uuid
from typing import Any, AsyncIterator, Dict, Optional

import structlog

logger = structlog.get_logger()

# How long a message may wait for a run that is still starting up.
CONNECT_WAIT_SECONDS = 30.0
# After a result, how long to wait for signs of life from a message that was
# sent but not yet seen, before giving up on it.
LATE_MESSAGE_WAIT_SECONDS = 60.0


class Steering:
    """The link between `/tell` and one running request."""

    def __init__(self) -> None:
        self.session_id: Optional[str] = None
        self._client: Any = None
        self._open = asyncio.Event()
        self._unseen: Dict[str, "asyncio.Future[bool]"] = {}

    # --- the running request's side ---

    def attach(self, client: Any) -> None:
        """The run is connected and can take messages."""
        self._client = client
        self._open.set()

    def detach(self) -> None:
        """The run is over: whatever was not seen by now never will be."""
        self._client = None
        self._open.clear()
        for seen in self._unseen.values():
            if not seen.done():
                seen.set_result(False)
        self._unseen.clear()

    def observe(self, raw: Dict[str, Any]) -> bool:
        """Look at a raw CLI message. True if it is only an echo to skip."""
        if raw.get("session_id"):
            self.session_id = raw["session_id"]
        if raw.get("type") != "user" or not raw.get("isReplay"):
            return False
        seen = self._unseen.pop(str(raw.get("uuid")), None)
        if seen is not None and not seen.done():
            seen.set_result(True)
        return True

    @property
    def waiting(self) -> bool:
        """Whether a message was sent that the model has not seen yet."""
        return bool(self._unseen)

    # --- the user's side ---

    async def send(self, text: str) -> Optional["asyncio.Future[bool]"]:
        """Hand ``text`` to the run.

        Returns a future that resolves to whether the model saw it, or None
        when there was no run to take it.
        """
        try:
            await asyncio.wait_for(self._open.wait(), CONNECT_WAIT_SECONDS)
        except asyncio.TimeoutError:
            return None
        client = self._client
        if client is None:
            return None

        message_id = str(uuid.uuid4())
        seen: "asyncio.Future[bool]" = asyncio.get_running_loop().create_future()
        # Registered before writing, so a result arriving in between already
        # knows there is one more message to wait for.
        self._unseen[message_id] = seen

        async def _message() -> AsyncIterator[Dict[str, Any]]:
            yield {
                "type": "user",
                "message": {"role": "user", "content": text},
                "parent_tool_use_id": None,
                "uuid": message_id,
            }

        try:
            await client.query(_message())
        except Exception as exc:
            logger.warning("Could not pass a message to the run", error=str(exc))
            self._unseen.pop(message_id, None)
            return None
        return seen
