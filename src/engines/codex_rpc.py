"""One `codex app-server` process, spoken to over stdin and stdout.

JSON-RPC, one message per line, in both directions: we call it, it notifies us
of progress, and it may call us (to ask the user something, or for a new
token). https://developers.openai.com/codex/app-server

Login: the bot has a Codex folder of its own (`codex_home`) and never writes to
the user's `~/.codex`, which belongs to the ChatGPT app. Without a login in its
own folder it *reads* the app's access token and hands that over for this
process only. It never renews it: two programs renewing one login would sign
each other out. The app does that, whenever it is used.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
from collections import deque
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional

import structlog

logger = structlog.get_logger()

# Company code goes through here, so nothing is sent beyond the work itself.
# (Whether OpenAI may train on it is decided by the account: business plans are
# excluded by default.)
CONFIG = """\
# Written by the bot at every start; edits here are lost.
cli_auth_credentials_store = "file"
check_for_update_on_startup = false

[analytics]
enabled = false

[feedback]
enabled = false

[features]
apps = false
memories = false
plugins = false
remote_plugin = false
default_mode_request_user_input = true
"""

_CALL_TIMEOUT = 60.0
# A command's output can arrive as one line.
_LINE_LIMIT = 256 * 1024 * 1024
# Never handed to the program: keys of other services, which it would prefer
# over the login, and the marker of a surrounding Claude session.
_DROP_ENV = ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "CLAUDECODE")


class CodexError(Exception):
    """The program refused a request or went away."""


class CodexLoginError(CodexError):
    """There is no usable ChatGPT login."""


def shared_token(auth_file: Path) -> Dict[str, str]:
    """The ChatGPT app's access token, read and never written."""
    try:
        data = json.loads(Path(auth_file).read_text())
        tokens = data["tokens"]
        return {
            "accessToken": tokens["access_token"],
            "chatgptAccountId": tokens["account_id"],
        }
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CodexLoginError(
            "No ChatGPT login found. Sign in to the ChatGPT app on this computer."
        ) from exc


class AppServer:
    """`async with AppServer(...) as server:`: started, logged in, stopped."""

    def __init__(
        self,
        cli: Path,
        home: Path,
        shared_auth: Path,
        on_notify: Optional[Callable[[str, Dict[str, Any]], Awaitable[None]]] = None,
        on_request: Optional[Callable[[str, Dict[str, Any]], Awaitable[Any]]] = None,
    ) -> None:
        self.cli, self.home, self.shared_auth = Path(cli), Path(home), Path(shared_auth)
        self._on_notify, self._on_request = on_notify, on_request
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._waiting: Dict[int, "asyncio.Future[Any]"] = {}
        self._next = 0
        self._tasks: set = set()
        self._stderr: "deque[str]" = deque(maxlen=20)
        self.closed = asyncio.Event()

    async def __aenter__(self) -> "AppServer":
        self.home.mkdir(parents=True, exist_ok=True)
        os.chmod(self.home, 0o700)
        config = self.home / "config.toml"
        if not config.exists() or config.read_text() != CONFIG:
            config.write_text(CONFIG)
        env = {k: v for k, v in os.environ.items() if k not in _DROP_ENV}
        env["CODEX_HOME"] = str(self.home)
        await self._start(env)
        self._spawn(self._read())
        self._spawn(self._read_errors())
        try:
            await self.call(
                "initialize",
                {
                    "clientInfo": {
                        "name": "telegram_bot",
                        "title": "Telegram bot",
                        "version": "1",
                    },
                    "capabilities": {"experimentalApi": True},
                },
            )
            await self._write({"method": "initialized"})
            if not (self.home / "auth.json").exists():
                await self.call(
                    "account/login/start",
                    {"type": "chatgptAuthTokens", **shared_token(self.shared_auth)},
                )
        except BaseException:
            await self.close()
            raise
        return self

    async def _start(self, env: Dict[str, str]) -> None:
        try:
            self._proc = await asyncio.create_subprocess_exec(
                str(self.cli),
                "app-server",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                limit=_LINE_LIMIT,
                start_new_session=True,  # so that stopping it stops all it started
            )
        except OSError as exc:
            raise CodexError(f"Codex could not be started: {exc}") from exc

    async def __aexit__(self, *_: Any) -> None:
        await self.close()

    async def call(
        self, method: str, params: Dict[str, Any], timeout: float = _CALL_TIMEOUT
    ) -> Dict[str, Any]:
        if self.closed.is_set():
            raise CodexError(self._gone())
        self._next += 1
        number = self._next
        answer = asyncio.get_running_loop().create_future()
        self._waiting[number] = answer
        try:
            await self._write({"id": number, "method": method, "params": params})
            return await asyncio.wait_for(answer, timeout)
        except asyncio.TimeoutError as exc:
            raise CodexError(f"Codex did not answer {method} in {timeout:.0f}s") from exc
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise CodexError(self._gone()) from exc
        finally:
            self._waiting.pop(number, None)

    async def close(self) -> None:
        proc = self._proc
        if proc is not None and proc.returncode is None:
            for sig, wait in ((signal.SIGTERM, 5.0), (signal.SIGKILL, 5.0)):
                try:
                    os.killpg(proc.pid, sig)
                except ProcessLookupError:
                    break
                try:
                    await asyncio.wait_for(proc.wait(), wait)
                    break
                except asyncio.TimeoutError:
                    continue
        for task in list(self._tasks):
            task.cancel()
        self._end()

    # --- plumbing ---

    def _spawn(self, coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _gone(self) -> str:
        last = " ".join(list(self._stderr)[-3:])[:500]
        return f"Codex stopped unexpectedly. {last}".strip()

    def _end(self) -> None:
        self.closed.set()
        for answer in self._waiting.values():
            if not answer.done():
                answer.set_exception(CodexError(self._gone()))

    async def _write(self, message: Dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write((json.dumps(message) + "\n").encode())
        await self._proc.stdin.drain()

    async def _read_errors(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        while True:
            chunk = await self._proc.stderr.read(65536)
            if not chunk:
                return
            self._stderr.extend(chunk.decode("utf-8", "replace").splitlines())

    async def _read(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            async for line in self._proc.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                method = message.get("method")
                if method is None:
                    self._settle(message)
                elif "id" in message:  # may wait on the user: not in this loop
                    self._spawn(self._answer(message))
                elif self._on_notify is not None:
                    try:
                        await self._on_notify(method, message.get("params") or {})
                    except Exception as exc:
                        logger.warning(
                            "codex: notification failed", method=method, error=str(exc)
                        )
        finally:
            self._end()

    def _settle(self, message: Dict[str, Any]) -> None:
        answer = self._waiting.get(message.get("id", -1))
        if answer is None or answer.done():
            return
        if "error" in message:
            error = message["error"] or {}
            answer.set_exception(CodexError(str(error.get("message") or error)))
        else:
            answer.set_result(message.get("result") or {})

    async def _answer(self, message: Dict[str, Any]) -> None:
        method, params = message["method"], message.get("params") or {}
        try:
            if method == "account/chatgptAuthTokens/refresh":
                result: Any = shared_token(self.shared_auth)
            elif self._on_request is not None:
                result = await self._on_request(method, params)
            else:
                raise CodexError(f"{method} is not supported")
            reply: Dict[str, Any] = {"id": message["id"], "result": result}
        except Exception as exc:
            reply = {"id": message["id"], "error": {"code": -32000, "message": str(exc)}}
        try:
            await self._write(reply)
        except (BrokenPipeError, ConnectionResetError):
            pass
