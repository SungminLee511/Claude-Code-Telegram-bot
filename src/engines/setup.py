"""Puts the engines together. Without CODEX_CLI_PATH the bot is Claude only."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .codex import CodexManager, hide_secrets
from .router import EngineRouter

GPT_PREFACE = """\
You are GPT, answering in the user's Telegram chat through Codex. The user can \
switch this chat between you and Claude at any time, so the instructions below \
are shared by both. They were written for Claude Code; read them like this:
- They are the user's own rules and apply to you in full.
- "Claude", "Claude Code" or "you" means you. "Read, Edit, Bash" and other tool \
names mean your own tools for the same thing.
- AskUserQuestion is your request_user_input tool: call it, with options, when \
a choice needs buttons; otherwise ask in plain text.
- What they say about Claude's login, usage limits and session files is about \
Claude only.
- Only your final message reaches the user, so it must stand on its own.
- Never print a token or password, and never copy one into a file or a message.

"""


def for_gpt(instructions: str) -> str:
    return GPT_PREFACE + hide_secrets(instructions)


def build(config: Any, claude: Any, data_dir: Path = Path("data")) -> Any:
    if not config.codex_cli_path:
        return claude
    codex = CodexManager(
        cli=Path(config.codex_cli_path).expanduser().resolve(),
        home=Path(config.codex_home).expanduser().resolve(),
        shared_auth=Path(config.codex_shared_auth).expanduser(),
        timeout_seconds=config.claude_timeout_seconds,
        instructions=lambda cwd: for_gpt(claude.instructions(cwd)),
    )
    return EngineRouter(claude, codex, data_dir, config.bot_id)
