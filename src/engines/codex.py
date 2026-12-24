"""GPT models, through OpenAI's own Codex program.

`CodexManager` offers what `ClaudeSDKManager` does (`execute_command` and
`ask_aside`) and answers with the same `ClaudeResponse`, so that the rest of
the bot does not care which of the two worked.
"""

from __future__ import annotations

import asyncio
import base64
import glob
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import structlog

from ..claude.exceptions import ClaudeProcessError, ClaudeTimeoutError
from ..claude.sdk_integration import ClaudeResponse, StreamUpdate
from ..claude.steering import Steering
from .codex_rpc import AppServer, CodexError

logger = structlog.get_logger()

FAMILIES = ("astra", "sol", "terra", "luna")
_VERSION = re.compile(r"^gpt-(\d+(?:\.\d+)*)-([a-z]+)$")
_MODELS_FRESH_SECONDS = 6 * 3600
_LIMITS_FRESH_SECONDS = 60
# When a limit stops a run and nothing says when it reopens.
_UNKNOWN_RESET_SECONDS = 1800
ASIDE_TIMEOUT_SECONDS = 300

# Reasons for a failed turn that mean "no connection" rather than "refused".
_CONNECTION_ERRORS = {
    "httpConnectionFailed",
    "responseStreamConnectionFailed",
    "responseStreamDisconnected",
}


# Live tokens stay on this computer; GPT is told where they are instead.
_SECRET = re.compile(r"\b(?:ghp_|github_pat_|hf_|sk-)[A-Za-z0-9_-]{16,}")
_SECRET_NOTE = "(in ~/Documents/TELEGRAM_HOME/keys/key.md)"


def hide_secrets(text: str) -> str:
    return _SECRET.sub(_SECRET_NOTE, text)


class ThreadGone(CodexError):
    """The Codex session to continue does not exist any more."""


def is_codex_model(model: Optional[str]) -> bool:
    name = (model or "").strip().lower()
    return name in FAMILIES or name.startswith("gpt-")


def _error_kind(error: Dict[str, Any]) -> tuple[str, Optional[int]]:
    """The reason's name, and the HTTP status that came with it."""
    info = error.get("codexErrorInfo")
    if isinstance(info, str):
        return info, None
    if isinstance(info, dict) and info:
        name, detail = next(iter(info.items()))
        status = detail.get("httpStatusCode") if isinstance(detail, dict) else None
        return name, status
    return "other", None


def _shown_command(command: str) -> str:
    """`/bin/zsh -lc 'echo hi'` -> `echo hi`."""
    match = re.match(r"^\S*/(?:ba|z)?sh -l?c (['\"]?)(.*)\1$", command, re.S)
    return match.group(2) if match else command


def _tool_call(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """A step of the run, named the way the chat already shows Claude's."""
    kind = item.get("type")
    if kind == "commandExecution":
        return {"name": "Bash", "input": {"command": _shown_command(item["command"])}}
    if kind == "fileChange":
        paths = [str(c.get("path", "")) for c in item.get("changes") or []]
        return {"name": "Edit", "input": {"file_path": ", ".join(paths)}}
    if kind == "webSearch":
        return {"name": "WebSearch", "input": {"query": item.get("query", "")}}
    if kind == "mcpToolCall":
        arguments = item.get("arguments")
        return {
            "name": f"{item.get('server')}:{item.get('tool')}",
            "input": arguments if isinstance(arguments, dict) else {},
        }
    if kind == "imageView":
        return {"name": "Read", "input": {"file_path": str(item.get("path", ""))}}
    if kind == "collabAgentToolCall":
        text = item.get("prompt") or str(item.get("tool"))
        return {"name": "Task", "input": {"description": text}}
    return None


class _Steer:
    """What `Steering` needs of a client, on top of a running Codex turn."""

    def __init__(self, server: AppServer, thread_id: str, turn_id: str) -> None:
        self.server, self.thread_id, self.turn_id = server, thread_id, turn_id

    async def query(self, messages: Any) -> None:
        async for message in messages:
            await self.server.call(
                "turn/steer",
                {
                    "threadId": self.thread_id,
                    "expectedTurnId": self.turn_id,
                    "clientUserMessageId": message["uuid"],
                    "input": [{"type": "text", "text": message["message"]["content"]}],
                },
            )


class _Turn:
    """Collects one turn's notifications."""

    def __init__(
        self,
        thread_id: str,
        stream: Optional[Callable[[StreamUpdate], Any]],
        steering: Optional[Steering],
    ) -> None:
        self.thread_id, self.stream, self.steering = thread_id, stream, steering
        self.done = asyncio.Event()
        self.status = "inProgress"
        self.error: Dict[str, Any] = {}
        self.answers: List[str] = []
        self.last_text = ""
        self.tools: List[Dict[str, Any]] = []
        self.steps = 0
        self.context_tokens: Optional[int] = None
        self.model: Optional[str] = None

    async def _show(self, **fields: Any) -> None:
        if self.stream is None:
            return
        try:
            shown = self.stream(StreamUpdate(**fields))
            if asyncio.iscoroutine(shown):
                await shown
        except Exception as exc:
            logger.warning("Stream callback failed", error=str(exc))

    async def notify(self, method: str, params: Dict[str, Any]) -> None:
        # A sub-agent is a thread of its own; its chatter is not the answer.
        if params.get("threadId") != self.thread_id:
            return
        if method == "item/agentMessage/delta":
            await self._show(type="stream_delta", content=params.get("delta"))
        elif method == "item/started":
            call = _tool_call(params["item"])
            if call:
                self.tools.append({**call, "timestamp": time.time()})
                await self._show(type="assistant", tool_calls=[call])
        elif method == "item/completed":
            item = params["item"]
            if item["type"] == "agentMessage" and (item.get("text") or "").strip():
                self.steps += 1
                self.last_text = item["text"].strip()
                if item.get("phase") == "final_answer":
                    self.answers.append(self.last_text)
                await self._show(type="assistant", content=self.last_text)
            elif item["type"] == "userMessage" and self.steering is not None:
                self.steering.observe(
                    {"type": "user", "isReplay": True, "uuid": item.get("clientId")}
                )
        elif method == "thread/tokenUsage/updated":
            last = params["tokenUsage"]["last"]
            self.context_tokens = last.get("totalTokens")
        elif method == "model/rerouted":
            self.model = params.get("toModel") or self.model
        elif method == "error" and not params.get("willRetry"):
            self.error = params.get("error") or {}
        elif method == "turn/completed":
            turn = params["turn"]
            self.status = turn["status"]
            self.error = turn.get("error") or self.error
            self.done.set()

    @property
    def text(self) -> str:
        return "\n\n".join(self.answers) or self.last_text


class CodexManager:
    def __init__(
        self,
        cli: Path,
        home: Path,
        shared_auth: Path,
        timeout_seconds: float,
        instructions: Callable[[Path], str],
    ) -> None:
        self.cli, self.home, self.shared_auth = Path(cli), Path(home), Path(shared_auth)
        self.timeout_seconds = timeout_seconds
        self.instructions = instructions
        self.limits: Optional[Dict[str, Any]] = None  # the last `rateLimits`
        self.limits_at = 0.0
        self._models: List[Dict[str, Any]] = []
        self._models_at = 0.0

    def _server(self, **handlers: Any) -> AppServer:
        return AppServer(self.cli, self.home, self.shared_auth, **handlers)

    def owns(self, session_id: str) -> bool:
        """Whether this is a session of Codex's."""
        name = f"rollout-*{glob.escape(session_id)}.jsonl*"
        return any((self.home / "sessions").rglob(name))

    # --- models and limits ---

    async def models(self, server: Optional[AppServer] = None) -> List[Dict[str, Any]]:
        """What this account may use, newest answer kept for some hours."""
        if self._models and time.time() - self._models_at < _MODELS_FRESH_SECONDS:
            return self._models
        if server is None:
            async with self._server() as own:
                return await self.models(own)
        found: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        while True:
            page = await server.call("model/list", {"cursor": cursor})
            found += page.get("data") or []
            cursor = page.get("nextCursor")
            if not cursor:
                break
        self._models, self._models_at = found, time.time()
        return found

    async def resolve(self, name: str, server: Optional[AppServer] = None) -> str:
        """`astra` -> the newest Astra this account has; a full name stays."""
        name = name.strip().lower()
        if name not in FAMILIES:
            return name
        newest: Optional[tuple] = None
        for model in await self.models(server):
            match = _VERSION.match(model["model"])
            if match and match.group(2) == name:
                version = tuple(int(n) for n in match.group(1).split("."))
                if newest is None or version > newest[0]:
                    newest = (version, model["model"])
        if newest is None:
            raise CodexError(f"This ChatGPT account has no {name} model")
        return newest[1]

    async def refresh_limits(self) -> None:
        """Ask how much of the plan is used, unless that is known already."""
        if time.time() - self.limits_at < _LIMITS_FRESH_SECONDS:
            return
        try:
            async with self._server() as server:
                self._keep_limits(await server.call("account/rateLimits/read", {}))
        except Exception as exc:
            logger.debug("codex: limits unavailable", error=str(exc))

    def _keep_limits(self, answer: Dict[str, Any]) -> None:
        limits = answer.get("rateLimits")
        # A run may also report the pool of one special model; the banner
        # shows the plan's own.
        if isinstance(limits, dict) and limits.get("limitId") in (None, "codex"):
            self.limits, self.limits_at = limits, time.time()

    def _limit_reset(self) -> float:
        """When the used-up window(s) reopen; all of them must."""
        windows = [(self.limits or {}).get(k) or {} for k in ("primary", "secondary")]
        full = [
            float(w["resetsAt"])
            for w in windows
            if w.get("usedPercent", 0) >= 100 and w.get("resetsAt")
        ]
        return max(full) if full else time.time() + _UNKNOWN_RESET_SECONDS

    # --- running ---

    def _thread_options(self, cwd: Path, model: str, sandbox: str) -> Dict[str, Any]:
        return {
            "cwd": str(cwd),
            "model": model,
            "approvalPolicy": "never",
            "sandbox": sandbox,
            "developerInstructions": self.instructions(cwd),
        }

    async def execute_command(
        self,
        prompt: str,
        working_directory: Path,
        session_id: Optional[str] = None,
        continue_session: bool = False,
        stream_callback: Optional[Callable[[StreamUpdate], Any]] = None,
        interrupt_event: Optional[asyncio.Event] = None,
        images: Optional[List[Dict[str, str]]] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        ask_user: Optional[Any] = None,
        steering: Optional[Steering] = None,
    ) -> ClaudeResponse:
        """Run one turn. A failed turn is an answer saying so, not an error:
        its session is intact, and the caller would throw it away otherwise.

        Raises `ThreadGone` when the session to continue does not exist.
        """
        started = time.monotonic()
        turn: Optional[_Turn] = None
        thread_id = session_id if continue_session else None
        interrupted = False

        async def on_notify(method: str, params: Dict[str, Any]) -> None:
            if method == "account/rateLimits/updated":
                self._keep_limits(params)
            elif turn is not None:
                await turn.notify(method, params)

        async def on_request(method: str, params: Dict[str, Any]) -> Any:
            if method == "item/tool/requestUserInput":
                return await _ask(ask_user, params)
            raise CodexError(f"{method} is not available in this chat")

        with tempfile.TemporaryDirectory(prefix="codex-images-") as folder:
            content = [{"type": "text", "text": prompt}] + _image_inputs(
                images, Path(folder)
            )
            try:
                async with self._server(
                    on_notify=on_notify, on_request=on_request
                ) as server:
                    name = await self.resolve(model or "astra", server)
                    options = self._thread_options(
                        working_directory, name, "danger-full-access"
                    )
                    if thread_id:
                        try:
                            await server.call(
                                "thread/resume",
                                {"threadId": thread_id, "excludeTurns": True, **options},
                            )
                        except CodexError as exc:
                            if "no rollout found" in str(exc) or "not found" in str(exc):
                                raise ThreadGone(str(exc)) from exc
                            raise
                    else:
                        opened = await server.call("thread/start", options)
                        thread_id = opened["thread"]["id"]
                    turn = _Turn(str(thread_id), stream_callback, steering)
                    turn.model = name
                    begun = await server.call(
                        "turn/start",
                        {"threadId": thread_id, "input": content, "effort": effort},
                    )
                    turn_id = begun["turn"]["id"]
                    if steering is not None:
                        steering.session_id = thread_id
                        steering.attach(_Steer(server, str(thread_id), turn_id))
                    interrupted = await self._wait(
                        server, turn, turn_id, interrupt_event, started
                    )
            except ThreadGone:
                raise
            except ClaudeTimeoutError as exc:
                exc.session_id = thread_id  # type: ignore[attr-defined]
                raise
            except (CodexError, ClaudeProcessError, OSError) as exc:
                logger.error("codex: run failed", error=str(exc))
                return self._failed(str(exc), thread_id, started, model)
            finally:
                if steering is not None:
                    steering.detach()

        assert turn is not None
        return self._response(turn, str(thread_id), started, interrupted)

    async def _wait(
        self,
        server: AppServer,
        turn: _Turn,
        turn_id: str,
        interrupt_event: Optional[asyncio.Event],
        started: float,
    ) -> bool:
        """Until the turn ends. True when the user stopped it."""
        waits = {
            "done": asyncio.ensure_future(turn.done.wait()),
            "closed": asyncio.ensure_future(server.closed.wait()),
        }
        if interrupt_event is not None:
            waits["stop"] = asyncio.ensure_future(interrupt_event.wait())
        try:
            left = self.timeout_seconds - (time.monotonic() - started)
            await asyncio.wait(
                waits.values(),
                timeout=max(0.0, left),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if turn.done.is_set():
                return False
            if server.closed.is_set():
                raise ClaudeProcessError("Codex stopped unexpectedly")
            stopped = interrupt_event is not None and interrupt_event.is_set()
            # Asked nicely first, so that the session records how it ended.
            try:
                await server.call(
                    "turn/interrupt",
                    {"threadId": turn.thread_id, "turnId": turn_id},
                    timeout=10,
                )
                await asyncio.wait_for(turn.done.wait(), 10)
            except (CodexError, asyncio.TimeoutError):
                logger.warning("codex: turn did not stop by itself")
            if stopped:
                return True
            raise ClaudeTimeoutError(
                f"Claude SDK timed out after {self.timeout_seconds}s"
            )
        finally:
            for wait in waits.values():
                wait.cancel()

    def _response(
        self, turn: _Turn, thread_id: str, started: float, interrupted: bool
    ) -> ClaudeResponse:
        text = turn.text
        response = ClaudeResponse(
            content=text,
            session_id=thread_id,
            cost=0.0,  # paid by the plan
            duration_ms=int((time.monotonic() - started) * 1000),
            num_turns=turn.steps,
            tools_used=turn.tools,
            interrupted=interrupted or turn.status == "interrupted",
            no_text=not text,
            context_tokens=turn.context_tokens,
            model_id=turn.model,
        )
        if turn.status != "failed":
            if not text:
                response.content = "(no answer)" if not turn.tools else "Done."
            return response

        kind, status = _error_kind(turn.error)
        message = turn.error.get("message") or kind
        logger.warning("codex: turn failed", kind=kind, status=status, error=message)
        response.is_error, response.error_type, response.no_text = True, kind, False
        if kind == "usageLimitExceeded":
            response.limit_hit = True
            response.limit_resets_at = self._limit_reset()
        elif kind in _CONNECTION_ERRORS and status is None:
            response.connection_lost = True
        elif kind == "unauthorized":
            message += (
                "\n\nThe ChatGPT login has expired. Open the ChatGPT app on the "
                "Mac once; it renews the login."
            )
        response.content = f"{text}\n\n⚠️ GPT stopped: {message}".strip()
        return response

    def _failed(
        self, message: str, thread_id: Optional[str], started: float, model: Any
    ) -> ClaudeResponse:
        return ClaudeResponse(
            content=f"⚠️ {message}",
            session_id=thread_id or "",
            cost=0.0,
            duration_ms=int((time.monotonic() - started) * 1000),
            num_turns=0,
            is_error=True,
            model_id=model,
        )

    async def ask_aside(
        self,
        question: str,
        working_directory: Path,
        session_id: str,
        model: Optional[str] = None,
        effort: Optional[str] = None,
    ) -> str:
        """Answer from a read-only copy of a session that is never saved."""
        turn: Optional[_Turn] = None

        async def on_notify(method: str, params: Dict[str, Any]) -> None:
            if turn is not None:
                await turn.notify(method, params)

        async def _run() -> str:
            nonlocal turn
            async with self._server(on_notify=on_notify) as server:
                name = await self.resolve(model or "astra", server)
                copy = await server.call(
                    "thread/fork",
                    {
                        "threadId": session_id,
                        "ephemeral": True,
                        "excludeTurns": True,
                        **self._thread_options(working_directory, name, "read-only"),
                    },
                )
                thread_id = copy["thread"]["id"]
                turn = _Turn(thread_id, None, None)
                await server.call(
                    "turn/start",
                    {
                        "threadId": thread_id,
                        "input": [{"type": "text", "text": question}],
                        "effort": effort,
                    },
                )
                closed = asyncio.ensure_future(server.closed.wait())
                done = asyncio.ensure_future(turn.done.wait())
                await asyncio.wait({closed, done}, return_when=asyncio.FIRST_COMPLETED)
                closed.cancel(), done.cancel()
                if turn.status != "completed":
                    raise ClaudeProcessError(turn.error.get("message") or "no answer")
                return turn.text

        try:
            return await asyncio.wait_for(_run(), ASIDE_TIMEOUT_SECONDS)
        except asyncio.TimeoutError as exc:
            raise ClaudeTimeoutError("The side question took too long") from exc


def _image_inputs(
    images: Optional[List[Dict[str, str]]], folder: Path
) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    for number, image in enumerate(images or []):
        suffix = (image.get("media_type") or "image/png").rsplit("/", 1)[-1]
        path = folder / f"{number}.{re.sub(r'[^a-z0-9]', '', suffix) or 'png'}"
        path.write_bytes(base64.b64decode(image["data"]))
        found.append({"type": "localImage", "path": str(path)})
    return found


async def _ask(ask_user: Optional[Any], params: Dict[str, Any]) -> Dict[str, Any]:
    """Put Codex's questions to the user, one at a time to keep them apart."""
    answers: Dict[str, Any] = {}
    for question in params.get("questions") or []:
        reply = None
        if ask_user is not None and question.get("options"):
            reply = await ask_user({"questions": [question]})
        if reply is None:
            reply = "No answer. Use your best judgement, or ask in your reply."
        else:
            reply = reply.rsplit(" → ", 1)[-1]
        answers[question["id"]] = {"answers": [reply]}
    return {"answers": answers}

