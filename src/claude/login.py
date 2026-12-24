"""Signing Claude Code in again without a terminal.

`claude auth login` prints a link and waits for a code, which suits a chat. It
also clears the stored login the moment it starts, before any code arrives. So
the sign-in runs in a throwaway config folder, and its result replaces the real
login only once it has succeeded.
"""

import asyncio
import getpass
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

import structlog

from ..config.paths import claude_config_dir

logger = structlog.get_logger()

LINK_TIMEOUT = 30.0
CODE_TIMEOUT = 60.0
_KEYCHAIN_SERVICE = "Claude Code-credentials"
_LINK = re.compile(r"(https://\S+)\s")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


class LoginError(Exception):
    """Sign-in failed; the text is meant for the user."""


# --- where the CLI keeps its login ---


def _service(config_dir: Optional[str]) -> str:
    """Keychain entry name: a custom config folder gets one of its own."""
    if not config_dir:
        return _KEYCHAIN_SERVICE
    digest = hashlib.sha256(config_dir.encode()).hexdigest()[:8]
    return f"{_KEYCHAIN_SERVICE}-{digest}"


def _file(config_dir: Optional[str]) -> Path:
    folder = Path(config_dir).expanduser() if config_dir else Path.home() / ".claude"
    return folder / ".credentials.json"


def _security(*args: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        ["security", *args], capture_output=True, text=True, timeout=15
    )


def read_credentials(config_dir: Optional[str]) -> str:
    """The stored credentials JSON, or an empty string."""
    path = _file(config_dir)
    if path.exists():
        return path.read_text()
    if sys.platform != "darwin":
        return ""
    found = _security("find-generic-password", "-w", "-s", _service(config_dir))
    return found.stdout.strip() if found.returncode == 0 else ""


def write_credentials(config_dir: Optional[str], raw: str) -> None:
    """Store credentials JSON where the CLI will look for it."""
    path = _file(config_dir)
    if sys.platform == "darwin" and not path.exists():
        done = _security(
            "add-generic-password", "-U",
            "-a", getpass.getuser(), "-s", _service(config_dir), "-w", raw,
        )
        if done.returncode != 0:
            # Not the output: it could repeat the arguments.
            raise LoginError("macOS refused to save the login in the Keychain.")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".new")
    temp.unlink(missing_ok=True)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(raw)
    os.replace(temp, path)


def _discard(config_dir: str) -> None:
    """Remove a throwaway config folder and its Keychain entry."""
    shutil.rmtree(config_dir, ignore_errors=True)
    if sys.platform == "darwin":
        try:
            _security("delete-generic-password", "-s", _service(config_dir))
        except (OSError, subprocess.SubprocessError):
            pass


def _oauth(raw: str) -> Dict[str, Any]:
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
    return oauth if isinstance(oauth, dict) else {}


def _merged(old: str, new: str) -> str:
    """The new login, keeping anything else the entry held (MCP logins)."""
    try:
        data = json.loads(old)
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    data["claudeAiOauth"] = _oauth(new)
    return json.dumps(data)


def _copy_account(source: Path, target: Path) -> None:
    """Carry over who is signed in, which the CLI keeps outside the login."""
    try:
        account = json.loads(source.read_text()).get("oauthAccount")
        config = json.loads(target.read_text()) if target.exists() else {}
        old = config.get("oauthAccount") or {}
        same = all(
            old.get(key) == account.get(key)
            for key in ("accountUuid", "organizationUuid")
        )
        if same:
            return
        config["oauthAccount"] = account
        temp = target.with_name(target.name + ".new")
        temp.write_text(json.dumps(config, indent=2))
        temp.chmod(0o600)
        os.replace(temp, target)
    except (OSError, ValueError, AttributeError) as exc:
        logger.warning("Could not update the account details", error=str(exc))


# --- the CLI ---


def _environment(config_dir: Optional[str]) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    env["BROWSER"] = "true"  # the link goes to the chat, not to this screen
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = config_dir
    return env


async def auth_status(binary: str) -> Dict[str, Any]:
    """What `claude auth status` reports; empty when it cannot be asked."""
    try:
        proc = await asyncio.create_subprocess_exec(
            binary, "auth", "status",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=_environment(None),
        )
    except OSError:
        return {}
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 30)
        data = json.loads(out)
    except (asyncio.TimeoutError, ValueError):
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        return {}
    return data if isinstance(data, dict) else {}


def expiry(status: Dict[str, Any]) -> Optional[datetime]:
    """When the login ends, if the CLI says."""
    raw = status.get("loginExpiresAt")
    if not isinstance(raw, str):
        return None
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


class LoginAttempt:
    """One sign-in: `start` gives the link, `submit` takes the code."""

    def __init__(self, binary: str) -> None:
        self._binary = binary
        self._folder: Optional[str] = None
        self._proc: Optional[asyncio.subprocess.Process] = None

    async def start(self) -> str:
        self._folder = tempfile.mkdtemp(prefix="claude-login-")
        try:
            self._proc = await asyncio.create_subprocess_exec(
                self._binary, "auth", "login", "--claudeai",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=_environment(self._folder),
                cwd=self._folder,
            )
            return await asyncio.wait_for(self._link(), LINK_TIMEOUT)
        except (asyncio.TimeoutError, OSError) as exc:
            await self.close()
            raise LoginError("Claude Code did not give a sign-in link.") from exc
        except BaseException:
            await self.close()
            raise

    async def _link(self) -> str:
        seen = ""
        while True:
            chunk = await self._proc.stdout.read(4096)
            if not chunk:
                raise LoginError("Claude Code stopped before giving a link.")
            seen += chunk.decode("utf-8", "replace")
            found = _LINK.search(_ANSI.sub("", seen))
            if found:
                return found.group(1)

    async def submit(self, code: str) -> Dict[str, Any]:
        """Finish with the code. Returns the new status, or raises LoginError."""
        try:
            try:
                out, _ = await asyncio.wait_for(
                    self._proc.communicate(code.encode() + b"\n"), CODE_TIMEOUT
                )
            except (asyncio.TimeoutError, OSError) as exc:
                raise LoginError("Claude Code did not answer in time.") from exc
            if self._proc.returncode != 0:
                text = _ANSI.sub("", out.decode("utf-8", "replace"))
                lines = [line.strip() for line in text.splitlines() if line.strip()]
                last = lines[-1] if lines else "Claude Code gave no reason."
                raise LoginError(last.split("prompted > ")[-1][:300])
            return await self._install()
        finally:
            await self.close()

    async def _install(self) -> Dict[str, Any]:
        """Make the finished sign-in the real one, or put the old one back."""
        real = os.environ.get("CLAUDE_CONFIG_DIR") or None
        new = await asyncio.to_thread(read_credentials, self._folder)
        if not _oauth(new).get("accessToken"):
            raise LoginError("Signed in, but the new login could not be read.")
        old = await asyncio.to_thread(read_credentials, real)
        await asyncio.to_thread(write_credentials, real, _merged(old, new))
        status = await auth_status(self._binary)
        if not status.get("loggedIn"):
            if old:
                await asyncio.to_thread(write_credentials, real, old)
            raise LoginError("The new login did not work, so the old one is back.")
        target = claude_config_dir() if real else Path.home()
        _copy_account(
            Path(self._folder) / ".claude.json", target / ".claude.json"
        )
        return status

    async def close(self) -> None:
        """Stop the CLI and remove everything the attempt left behind."""
        proc, self._proc = self._proc, None
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
        folder, self._folder = self._folder, None
        if folder:
            await asyncio.to_thread(_discard, folder)
