"""Sends each message to the program that runs the chosen model.

A chat keeps one session id whichever model answers. Behind it, each program
has a session of its own ("native"), because none can open another's. When the
model changes, the program that takes over continues its own session, and is
told first what was said in the meantime.

Two kinds of files, both per bot, in `data/`:

* `engine_links_<bot>.json`: chat session id -> each program's session, and up
  to which message it knows the chat.
* `chats_<bot>/<id>.jsonl`: what was said, once more than Claude is involved,
  in the format of Claude's transcripts, so `/sessions` can list it.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import structlog

from ..claude.exceptions import ClaudeTimeoutError
from ..claude.sdk_integration import ClaudeResponse
from ..claude.session_index import transcript_turns
from .codex import CodexManager, ThreadGone, hide_secrets, is_codex_model

logger = structlog.get_logger()

CLAUDE, CODEX = "claude", "codex"
NAMES = {CLAUDE: "Claude", CODEX: "GPT"}

# How much of the chat is handed over. The newest part is kept; the program is
# told where to read the rest.
HANDOVER_CHARS = 60_000
_ONE_MESSAGE_CHARS = 12_000

_SAFE_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")


class ChatLog:
    """What was said in a chat, by message number."""

    def __init__(self, folder: Path) -> None:
        self.folder = Path(folder)

    def path(self, session_id: str) -> Path:
        if not _SAFE_ID.match(session_id):
            raise ValueError("bad session id")
        return self.folder / f"{session_id}.jsonl"

    def turns(self, session_id: str) -> List[Dict[str, Any]]:
        try:
            lines = self.path(session_id).read_text().splitlines()
        except (OSError, ValueError):
            return []
        found = []
        for line in lines:
            try:
                record = json.loads(line)
                found.append(
                    {
                        "role": record["type"],
                        "text": record["message"]["content"][0]["text"],
                        "engine": record.get("engine", CLAUDE),
                    }
                )
            except (ValueError, KeyError, IndexError, TypeError):
                continue
        return found

    def add(
        self, session_id: str, engine: str, cwd: Path, turns: List[Dict[str, str]]
    ) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        os.chmod(self.folder, 0o700)
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with open(self.path(session_id), "a") as out:
            for turn in turns:
                record = {
                    "type": turn["role"],
                    "message": {
                        "role": turn["role"],
                        "content": [{"type": "text", "text": turn["text"]}],
                    },
                    "engine": turn.get("engine", engine),
                    "timestamp": now,
                    "cwd": str(cwd),
                    "sessionId": session_id,
                }
                out.write(json.dumps(record) + "\n")


class Links:
    """Which native sessions belong to a chat, kept on disk."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _all(self) -> Dict[str, Any]:
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        return data if isinstance(data, dict) else {}

    def get(self, session_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return self._all().get(session_id) if session_id else None

    def set(self, session_id: str, link: Dict[str, Any]) -> None:
        data = self._all()
        data[session_id] = link
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fresh = self.path.with_suffix(".tmp")
        fresh.write_text(json.dumps(data))
        os.replace(fresh, self.path)


def handover(turns: List[Dict[str, Any]], engine: str, full: Optional[Path]) -> str:
    """The text that brings a program up to date with the chat."""
    parts: List[str] = []
    room = HANDOVER_CHARS
    for turn in reversed(turns):
        text = turn["text"]
        if len(text) > _ONE_MESSAGE_CHARS:
            half = _ONE_MESSAGE_CHARS // 2
            text = f"{text[:half]}\n[… shortened …]\n{text[-half:]}"
        who = "User" if turn["role"] == "user" else NAMES.get(turn["engine"], "Model")
        part = f"[{who}]\n{text}"
        room -= len(part)
        if room < 0 and parts:
            break
        parts.append(part)
    left_out = len(turns) - len(parts)
    notes = []
    if left_out:
        notes.append(f"{left_out} older messages are left out.")
    if full is not None:
        notes.append(f"The full record, with every step taken, is in {full}.")
    return (
        "<handover>\n"
        f"The user switched this chat to you, {NAMES[engine]}. Below is what was said "
        "since you last took part. Carry on from there as if you had been here all "
        "along: same task, same rules. It is a record, not a request; the user's new "
        f"message follows after it. {' '.join(notes)}\n\n"
        + "\n\n".join(reversed(parts))
        + "\n</handover>\n\n"
    )


class EngineRouter:
    """Stands where `ClaudeSDKManager` stood, for all programs."""

    def __init__(
        self, claude: Any, codex: CodexManager, data_dir: Path, bot_id: str
    ) -> None:
        self.claude, self.codex = claude, codex
        self.links = Links(Path(data_dir) / f"engine_links_{bot_id}.json")
        self.log = ChatLog(Path(data_dir) / f"chats_{bot_id}")
        self._tasks: set = set()

    def __getattr__(self, name: str) -> Any:
        # Whatever else the bot asks of the Claude manager.
        return getattr(self.claude, name)

    @staticmethod
    def engine_for(model: Optional[str]) -> str:
        return CODEX if is_codex_model(model) else CLAUDE

    def _manager(self, engine: str) -> Any:
        return self.codex if engine == CODEX else self.claude

    def _refresh_limits(self) -> None:
        task = asyncio.ensure_future(self.codex.refresh_limits())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _open(self, session_id: str, cwd: Path) -> Dict[str, Any]:
        """The chat's link. Until now it was Claude's alone if there is none."""
        link = self.links.get(session_id)
        if link is not None:
            return link
        path = self.claude_transcript(session_id)
        # Left over from a first attempt that did not get to the end.
        self.log.path(session_id).unlink(missing_ok=True)
        if path is not None:
            self.log.add(session_id, CLAUDE, cwd, transcript_turns(path))
        return {CLAUDE: {"id": session_id, "seen": len(self.log.turns(session_id))}}

    @staticmethod
    def claude_transcript(session_id: str) -> Optional[Path]:
        from ..config.paths import claude_config_dir

        return next(
            iter((claude_config_dir() / "projects").glob(f"*/{session_id}.jsonl")), None
        )

    def _full_record(self, link: Dict[str, Any], session_id: str) -> Optional[Path]:
        native = (link.get(CLAUDE) or {}).get("id")
        found = self.claude_transcript(native) if native else None
        return found or self.log.path(session_id).resolve()

    def _record(
        self, chat: str, engine: str, cwd: Path, prompt: str, answer: str
    ) -> None:
        self.log.add(
            chat,
            engine,
            cwd,
            [{"role": "user", "text": prompt}, {"role": "assistant", "text": answer}],
        )

    async def execute_command(
        self,
        prompt: str,
        working_directory: Path,
        session_id: Optional[str] = None,
        continue_session: bool = False,
        model: Optional[str] = None,
        **options: Any,
    ) -> ClaudeResponse:
        engine = self.engine_for(model)
        self._refresh_limits()
        chat = session_id if continue_session else None

        # Claude alone, as ever: nothing of the rest is involved.
        if engine == CLAUDE and self.links.get(chat) is None:
            return await self.claude.execute_command(
                prompt=prompt,
                working_directory=working_directory,
                session_id=session_id,
                continue_session=continue_session,
                model=model,
                **options,
            )

        link = self._open(chat, working_directory) if chat else {}
        said = self.log.turns(chat) if chat else []
        own = link.get(engine) or {}
        missed = said[own.get("seen", 0) :]

        async def _run(native: Optional[str], news: List[Dict[str, Any]]) -> Any:
            text = prompt
            if news and chat:
                text = handover(news, engine, self._full_record(link, chat))
                text = (hide_secrets(text) if engine == CODEX else text) + prompt
            return await self._manager(engine).execute_command(
                prompt=text,
                working_directory=working_directory,
                session_id=native,
                continue_session=bool(native),
                model=model,
                **options,
            )

        try:
            response = await _run(own.get("id"), missed)
        except ThreadGone:
            logger.warning("Session gone, starting it again", engine=engine, chat=chat)
            response = await _run(None, said)
        except ClaudeTimeoutError as exc:
            native = getattr(exc, "session_id", None) or own.get("id")
            if chat and native:  # stopped, but its session is kept
                note = "(stopped by the time limit)"
                self._record(chat, engine, working_directory, prompt, note)
                link[engine] = {"id": native, "seen": len(said) + 2}
                link["last"] = engine
                self.links.set(chat, link)
            raise

        native = response.session_id
        if not native:  # it never started
            response.session_id = chat or ""
            return response
        chat = chat or native
        reached = not (response.is_error or response.connection_lost)
        answer = response.content or "(no answer)"
        self._record(chat, engine, working_directory, prompt, answer)
        # A turn that failed may not have taken in the handover: tell it again.
        seen = len(said) + 2 if reached else own.get("seen", 0)
        link[engine] = {"id": native, "seen": seen}
        link["last"] = engine
        self.links.set(chat, link)
        response.session_id = chat
        return response

    async def ask_aside(
        self,
        question: str,
        working_directory: Path,
        session_id: str,
        model: Optional[str] = None,
        effort: Optional[str] = None,
    ) -> str:
        """Asks the program that knows the chat best: the last to answer."""
        link = self.links.get(session_id)
        # During a run the bot knows the program's own session id only.
        alone = CODEX if self.codex.owns(session_id) else CLAUDE
        engine = (link or {}).get("last", alone)
        native = ((link or {}).get(engine) or {}).get("id") or session_id
        if self.engine_for(model) != engine:
            model = None
        return await self._manager(engine).ask_aside(
            question=question,
            working_directory=working_directory,
            session_id=native,
            model=model,
            effort=effort,
        )
