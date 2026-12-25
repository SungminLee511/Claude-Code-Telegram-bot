"""Message orchestrator — single entry point for all Telegram updates.

Routes every message straight to Claude. There is one mode and it is
conversational; commands exist only for the things a conversation cannot do
— switching session, model, effort, or restarting the bot.
"""

import asyncio
import html
import re
import os
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import structlog
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from ..claude.sdk_integration import StreamUpdate
from ..claude.steering import Steering
from ..config.paths import start_directory
from ..config.settings import Settings
from .utils.draft_streamer import DraftStreamer, generate_draft_id
from .utils.durations import format_elapsed
from .utils.html_format import escape_html
from .utils import outbox, uploads, usage_limits
from .handlers import (
    aside_chat,
    effort_command,
    ignore_button,
    model_command,
    orchestrator_command,
)
from .utils.progress_registry import ProgressRegistry
from .utils import rich
from .utils.session_header import attach_header, running_name, working_line

logger = structlog.get_logger()

_MEDIA_TYPE_MAP = {
    "png": "image/png",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
}

# Patterns that look like secrets/credentials in CLI arguments
_SECRET_PATTERNS: List[re.Pattern[str]] = [
    # API keys / tokens (sk-ant-..., sk-..., ghp_..., gho_..., github_pat_..., xoxb-...)
    re.compile(
        r"(sk-ant-api\d*-[A-Za-z0-9_-]{10})[A-Za-z0-9_-]*"
        r"|(sk-[A-Za-z0-9_-]{20})[A-Za-z0-9_-]*"
        r"|(ghp_[A-Za-z0-9]{5})[A-Za-z0-9]*"
        r"|(gho_[A-Za-z0-9]{5})[A-Za-z0-9]*"
        r"|(github_pat_[A-Za-z0-9_]{5})[A-Za-z0-9_]*"
        r"|(xoxb-[A-Za-z0-9]{5})[A-Za-z0-9-]*"
    ),
    # AWS access keys
    re.compile(r"(AKIA[0-9A-Z]{4})[0-9A-Z]{12}"),
    # Generic long hex/base64 tokens after common flags/env patterns
    re.compile(
        r"((?:--token|--secret|--password|--api-key|--apikey|--auth)"
        r"[= ]+)['\"]?[A-Za-z0-9+/_.:-]{8,}['\"]?"
    ),
    # Inline env assignments like KEY=value
    re.compile(
        r"((?:TOKEN|SECRET|PASSWORD|API_KEY|APIKEY|AUTH_TOKEN|PRIVATE_KEY"
        r"|ACCESS_KEY|CLIENT_SECRET|WEBHOOK_SECRET)"
        r"=)['\"]?[^\s'\"]{8,}['\"]?"
    ),
    # Bearer / Basic auth headers
    re.compile(r"(Bearer )[A-Za-z0-9+/_.:-]{8,}" r"|(Basic )[A-Za-z0-9+/=]{8,}"),
    # Connection strings with credentials  user:pass@host
    re.compile(r"://([^:]+:)[^@]{4,}(@)"),
]


def _redact_secrets(text: str) -> str:
    """Replace likely secrets/credentials with redacted placeholders."""
    result = text
    for pattern in _SECRET_PATTERNS:
        result = pattern.sub(
            lambda m: next((g + "***" for g in m.groups() if g is not None), "***"),
            result,
        )
    return result


# Tool name -> friendly emoji mapping for verbose output
_TOOL_ICONS: Dict[str, str] = {
    "Read": "\U0001f4d6",
    "Write": "\u270f\ufe0f",
    "Edit": "\u270f\ufe0f",
    "MultiEdit": "\u270f\ufe0f",
    "Bash": "\U0001f4bb",
    "Glob": "\U0001f50d",
    "Grep": "\U0001f50d",
    "LS": "\U0001f4c2",
    "Task": "\U0001f9e0",
    "TaskOutput": "\U0001f9e0",
    "WebFetch": "\U0001f310",
    "WebSearch": "\U0001f310",
    "NotebookRead": "\U0001f4d3",
    "NotebookEdit": "\U0001f4d3",
    "TodoRead": "\u2611\ufe0f",
    "TodoWrite": "\u2611\ufe0f",
}


def _tool_icon(name: str) -> str:
    """Return emoji for a tool, with a default wrench."""
    return _TOOL_ICONS.get(name, "\U0001f527")




@dataclass
class ActiveRequest:
    """Tracks an in-flight Claude request so it can be interrupted."""

    user_id: int
    interrupt_event: asyncio.Event = field(default_factory=asyncio.Event)
    interrupted: bool = False
    progress_msg: Any = None  # telegram Message object
    steering: Steering = field(default_factory=Steering)  # takes /tell messages


# An empty reply from Claude is retried with a wake after this many seconds.
EMPTY_REPLY_WAKE_SECONDS = 5
# Consecutive empty replies that get retried before giving up (a model that
# keeps answering with nothing would otherwise be woken forever, at your cost).
MAX_EMPTY_REPLY_RETRIES = 3
EMPTY_REPLY_WAKE_TEXT = (
    "DO NOT REPLY WITH NO REPLY MOTHERFUCKER I TOLD YOU IN CLAUDE.MD. "
    "Answer my last message now."
)
_WAKE_SCRIPT = Path(__file__).resolve().parents[2] / "wake_after.sh"

# After a usage limit stops a run, resume this long after the window reopens.
LIMIT_RESUME_BUFFER_SECONDS = 60
# Consecutive limit-resumes before giving up (a misread reset time would
# otherwise retry forever).
MAX_LIMIT_RESUMES = 3
# Never schedule further out than this; a reset that far away is a misreading.
MAX_LIMIT_RESUME_DELAY_SECONDS = 8 * 24 * 3600
LIMIT_RESUME_TEXT = (
    "RESUME: the usage limit has reset. Carry on with the task you were doing; "
    "if my last message got no answer, answer it now."
)

# A turn killed by the SDK timeout (CLAUDE_TIMEOUT_SECONDS) is resumed with a
# wake after this many seconds. The session itself is preserved on timeout.
TIMEOUT_WAKE_SECONDS = 5
# Consecutive timeouts that get auto-continued before giving up (a turn that
# times out every time would otherwise be resumed forever, at your cost).
MAX_TIMEOUT_RETRIES = 3
TIMEOUT_WAKE_TEXT = (
    "CONTINUE: your last turn was killed by the bot's request timeout. "
    "Carry on with the task you were doing. Do not block a turn on long waits "
    "or foreground subagents: run them in the background and end the turn "
    "with a wake (wake_after.sh / wake_when.sh)."
)

# A run that lost its connection to Claude is continued after this many seconds:
# the n-th entry after the n-th failure in a row, then it gives up. The first
# is short because a wake waits for the internet by itself (PatientRequest); the
# later ones only matter when Telegram can be reached but Claude cannot.
RECONNECT_WAKE_SECONDS = (5, 60, 300, 900, 1800, 1800, 1800, 1800)
RECONNECT_WAKE_TEXT = (
    "CONTINUE: your last turn was cut off because the internet connection was "
    "lost. It is back. Carry on with the task you were doing; if my last message "
    "got no answer, answer it now. First check what the cut-off step already "
    "did, so that nothing is done twice."
)


# Seconds between two updates of the working message.
PROGRESS_SECONDS = 2.0


class MessageOrchestrator:
    """Routes messages based on mode. Single entry point for all Telegram updates."""

    def __init__(self, settings: Settings, deps: Dict[str, Any]):
        self.settings = settings
        self.deps = deps
        self._active_requests: Dict[int, ActiveRequest] = {}
        self._asides: set[int] = set()  # users with a /btw being answered
        self._known_commands: frozenset[str] = frozenset()
        self.progress_registry = ProgressRegistry(
            Path("data") / f"pending_progress_{settings.bot_id}.json"
        )

    async def _running_name(
        self, context: ContextTypes.DEFAULT_TYPE, user_id: int
    ) -> str:
        """The session name for the working banner."""
        directory = context.user_data.get(
            "current_directory", start_directory(self.settings)
        )
        return await running_name(context, user_id, directory)

    async def _open_progress(self, update: Update, text: str, **kwargs: Any):
        """Send a progress message and record it as in-flight."""
        msg = await update.message.reply_text(text, **kwargs)
        try:
            self.progress_registry.add(msg.chat_id, msg.message_id)
        except Exception:  # pragma: no cover - bookkeeping must never block
            logger.debug("Failed to record progress message")
        return msg

    def _forget_progress(self, msg: Any) -> None:
        """Stop tracking a progress message that reached a final state.

        Used when the message is *edited* into an error instead of deleted:
        it already says what happened, so a later restart must not overwrite
        it with "interrupted".
        """
        if msg is None:
            return
        try:
            self.progress_registry.discard(msg.chat_id, msg.message_id)
        except Exception:  # pragma: no cover
            logger.debug("Failed to clear progress record")

    async def _close_progress(self, msg: Any) -> None:
        """Delete a progress message and drop it from the in-flight record."""
        if msg is None:
            return
        self._forget_progress(msg)
        try:
            await msg.delete()
        except Exception:
            logger.debug("Failed to delete progress message, ignoring")

    async def _fail_progress(
        self, msg: Any, text: str, parse_mode: Optional[str] = None
    ) -> None:
        """Turn a progress message into its own error message, and stop tracking."""
        self._forget_progress(msg)
        try:
            await msg.edit_text(text, parse_mode=parse_mode, reply_markup=None)
        except Exception:
            logger.debug("Failed to edit progress message into an error")

    def _inject_deps(self, handler: Callable) -> Callable:  # type: ignore[type-arg]
        """Wrap handler to inject dependencies into context.bot_data."""

        async def wrapped(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            for key, value in self.deps.items():
                context.bot_data[key] = value
            context.bot_data["settings"] = self.settings
            await handler(update, context)

        return wrapped

    def register_handlers(self, app: Application) -> None:
        """Register the bot's handlers."""
        self._register_agentic_handlers(app)

    def _register_agentic_handlers(self, app: Application) -> None:
        """Register agentic handlers: commands + text/file/photo."""
        from .handlers import admin_command, login_command, session_picker

        # Commands
        handlers = [
            ("start", self.agentic_start),
            ("new", self.agentic_new),
            ("status", self.agentic_status),
            ("sessions", session_picker.sessions_command),
            ("verbose", self.agentic_verbose),
            ("repo", self.agentic_repo),
            ("model", model_command.model_command),
            ("effort", effort_command.effort_command),
            ("orchestrator", orchestrator_command.orchestrator_command),
            ("restart", admin_command.restart_command),
            ("btw", self.agentic_btw),
            ("tell", self.agentic_tell),
            ("login", login_command.login_command),
        ]

        # Derive known commands dynamically — avoids drift when new commands are added
        self._known_commands: frozenset[str] = frozenset(cmd for cmd, _ in handlers)

        for cmd, handler in handlers:
            app.add_handler(CommandHandler(cmd, self._inject_deps(handler)))

        # A typed answer to a waiting question, before anything treats it as
        # a new request. Group -1 so it runs after auth and before the text
        # handler in group 10.
        app.add_handler(
            MessageHandler(
                filters.TEXT & ~filters.COMMAND,
                self._inject_deps(self._handle_typed_answer),
            ),
            group=-1,
        )

        # Text messages -> Claude
        app.add_handler(
            MessageHandler(
                filters.TEXT & ~filters.COMMAND,
                self._inject_deps(self.agentic_text),
            ),
            group=10,
        )

        # Unknown slash commands -> Claude (passthrough in agentic mode).
        # Registered commands are handled by CommandHandlers in group 0
        # (higher priority). This catches any /command not matched there
        # and forwards it to Claude, while skipping known commands to
        # avoid double-firing.
        app.add_handler(
            MessageHandler(
                filters.COMMAND,
                self._inject_deps(self._handle_unknown_command),
            ),
            group=10,
        )

        # File uploads -> Claude
        app.add_handler(
            MessageHandler(
                filters.Document.ALL, self._inject_deps(self.agentic_document)
            ),
            group=10,
        )

        # Photo uploads -> Claude
        app.add_handler(
            MessageHandler(filters.PHOTO, self._inject_deps(self.agentic_photo)),
            group=10,
        )

        # Voice messages -> transcribe -> Claude
        app.add_handler(
            MessageHandler(filters.VOICE, self._inject_deps(self.agentic_voice)),
            group=10,
        )

        # Question buttons. Registered before the generic handlers so a tap
        # reaches the waiting turn as directly as possible.
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(self._handle_ask_callback),
                pattern=r"^ask:",
            )
        )

        # Setting pickers: /model and /effort draw tappable lists.
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(model_command.model_callback),
                pattern=r"^model:",
            )
        )
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(effort_command.effort_callback),
                pattern=r"^effort:",
            )
        )

        # 🗑 under a notification's report
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(ignore_button.ignore_callback),
                pattern=rf"^{ignore_button.PREFIX}",
            )
        )

        # 📥 and 💬 under a /btw answer
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(self._share_aside),
                pattern=rf"^{aside_chat.SHARE}$",
            )
        )
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(aside_chat.reply_callback),
                pattern=rf"^{aside_chat.PREFIX}",
            )
        )

        # Stop button callback (must be before cd: handler)
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(self._handle_stop_callback),
                pattern=r"^stop:",
            )
        )

        # Session picker callbacks (/sessions list -> detail -> resume)
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(session_picker.sessions_callback),
                pattern=r"^sess:",
            )
        )

        # Only cd: callbacks (for project selection), scoped by pattern
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(self._agentic_callback),
                pattern=r"^cd:",
            )
        )

        logger.info("Agentic handlers registered")

    async def get_bot_commands(self) -> list:  # type: ignore[type-arg]
        """Return bot commands appropriate for current mode."""
        commands = [
                # The menu is what you scroll before typing, so it holds the
                # commands worth choosing from. `status`, `verbose` and `repo`
                # still work when typed — they are hidden, not removed.
            BotCommand("start", "Start the bot"),
            BotCommand("new", "Start a fresh session"),
            BotCommand("sessions", "Browse and switch sessions"),
                # Claude's own command, forwarded through: not a bot handler.
            BotCommand("rename", "Rename this session"),
            BotCommand("btw", "Ask on the side, without stopping the work"),
            BotCommand("tell", "Pass a message into the running work"),
            BotCommand("model", "Choose the model for this session"),
            BotCommand("effort", "Set thinking effort for this session"),
            BotCommand("orchestrator", "Let this model lead others"),
            BotCommand("login", "Sign in to Claude again"),
            BotCommand("restart", "Restart the bot"),
        ]
        return commands
    # --- Agentic handlers ---

    async def agentic_start(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Brief welcome, no buttons."""
        user = update.effective_user
        current_dir = context.user_data.get(
            "current_directory", start_directory(self.settings)
        )
        dir_display = f"<code>{current_dir}/</code>"

        safe_name = escape_html(user.first_name)
        await update.message.reply_text(
            f"Hi {safe_name}! I'm your AI coding assistant.\n"
            f"Just tell me what you need — I can read, write, and run code.\n\n"
            f"Working in: {dir_display}\n"
            f"Commands: /new (reset) · /status",
            parse_mode="HTML",
        )

    async def agentic_new(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Reset session, one-line confirmation."""
        context.user_data["claude_session_id"] = None
        context.user_data["session_started"] = True
        context.user_data["force_new_session"] = True

        await update.message.reply_text("🏂 New session")

    async def agentic_status(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Compact one-line status, no buttons."""
        current_dir = context.user_data.get(
            "current_directory", start_directory(self.settings)
        )
        dir_display = str(current_dir)

        session_id = context.user_data.get("claude_session_id")
        session_status = "active" if session_id else "none"

        # Cost info
        cost_str = ""
        rate_limiter = context.bot_data.get("rate_limiter")
        if rate_limiter:
            try:
                user_status = rate_limiter.get_user_status(update.effective_user.id)
                cost_usage = user_status.get("cost_usage", {})
                current_cost = cost_usage.get("current", 0.0)
                cost_str = f" · Cost: ${current_cost:.2f}"
            except Exception:
                pass

        await update.message.reply_text(
            f"📂 {dir_display} · Session: {session_status}{cost_str}"
        )

    def _get_verbose_level(self, context: ContextTypes.DEFAULT_TYPE) -> int:
        """Return effective verbose level: per-user override or global default."""
        user_override = context.user_data.get("verbose_level")
        if user_override is not None:
            return int(user_override)
        return self.settings.verbose_level

    async def agentic_verbose(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Set output verbosity: /verbose [0|1|2]."""
        args = update.message.text.split()[1:] if update.message.text else []
        if not args:
            current = self._get_verbose_level(context)
            labels = {0: "quiet", 1: "normal", 2: "detailed"}
            await update.message.reply_text(
                f"Verbosity: <b>{current}</b> ({labels.get(current, '?')})\n\n"
                "Usage: <code>/verbose 0|1|2</code>\n"
                "  0 = quiet (final response only)\n"
                "  1 = normal (tools + reasoning)\n"
                "  2 = detailed (tools with inputs + reasoning)",
                parse_mode="HTML",
            )
            return

        try:
            level = int(args[0])
            if level not in (0, 1, 2):
                raise ValueError
        except ValueError:
            await update.message.reply_text(
                "Please use: /verbose 0, /verbose 1, or /verbose 2"
            )
            return

        context.user_data["verbose_level"] = level
        labels = {0: "quiet", 1: "normal", 2: "detailed"}
        await update.message.reply_text(
            f"Verbosity set to <b>{level}</b> ({labels[level]})",
            parse_mode="HTML",
        )

    def _format_verbose_progress(
        self,
        activity_log: List[Dict[str, Any]],
        verbose_level: int,
        start_time: float,
        name: str = "",
    ) -> str:
        """Build the progress message text based on activity so far."""
        first = working_line(name, time.time() - start_time)
        if not activity_log:
            return first

        lines: List[str] = [f"{first}\n"]

        for entry in activity_log[-15:]:  # Show last 15 entries max
            kind = entry.get("kind", "tool")
            if kind == "text":
                # Claude's intermediate reasoning/commentary
                snippet = entry.get("detail", "").split("\n", 1)[0].strip()[:120]
                if verbose_level >= 2:
                    lines.append(f"\U0001f4ac {snippet}")
                else:
                    # Level 1: one short line
                    lines.append(f"\U0001f4ac {snippet[:80]}")
            else:
                # Tool call
                icon = _tool_icon(entry["name"])
                if verbose_level >= 2 and entry.get("detail"):
                    lines.append(f"{icon} {entry['name']}: {entry['detail']}")
                else:
                    lines.append(f"{icon} {entry['name']}")

        if len(activity_log) > 15:
            lines.insert(1, f"... ({len(activity_log) - 15} earlier entries)\n")

        return "\n".join(lines)

    @staticmethod
    def _summarize_tool_input(tool_name: str, tool_input: Dict[str, Any]) -> str:
        """Return a short summary of tool input for verbose level 2."""
        if not tool_input:
            return ""
        if tool_name in ("Read", "Write", "Edit", "MultiEdit"):
            path = tool_input.get("file_path") or tool_input.get("path", "")
            if path:
                # Show just the filename, not the full path
                return path.rsplit("/", 1)[-1]
        if tool_name in ("Glob", "Grep"):
            pattern = tool_input.get("pattern", "")
            if pattern:
                return pattern[:60]
        if tool_name == "Bash":
            cmd = tool_input.get("command", "")
            if cmd:
                return _redact_secrets(cmd[:100])[:80]
        if tool_name in ("WebFetch", "WebSearch"):
            return (tool_input.get("url", "") or tool_input.get("query", ""))[:60]
        if tool_name == "Task":
            desc = tool_input.get("description", "")
            if desc:
                return desc[:60]
        # Generic: show first key's value
        for v in tool_input.values():
            if isinstance(v, str) and v:
                return v[:60]
        return ""

    @staticmethod
    def _start_typing_heartbeat(
        chat: Any,
        interval: float = 2.0,
    ) -> "asyncio.Task[None]":
        """Start a background typing indicator task.

        Sends typing every *interval* seconds, independently of
        stream events. Cancel the returned task in a ``finally``
        block.
        """

        async def _heartbeat() -> None:
            try:
                while True:
                    await asyncio.sleep(interval)
                    try:
                        await chat.send_action("typing")
                    except Exception:
                        pass
            except asyncio.CancelledError:
                pass

        return asyncio.create_task(_heartbeat())

    @staticmethod
    def _stop_keyboard(user_id: int) -> InlineKeyboardMarkup:
        """The Stop button shown on a running request's progress message."""
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton("Stop", callback_data=f"stop:{user_id}")]]
        )

    def _spawn_wake(self, update: Update, seconds: int, text: str) -> None:
        """Schedule a wake for this chat through `wake_after.sh`."""
        chat = update.effective_chat
        env = dict(os.environ)
        if chat is not None:
            env["WAKE_CHAT_ID"] = str(chat.id)
        env["INJECT_DIR"] = str(self.settings.inject_dir)
        subprocess.Popen(
            ["bash", str(_WAKE_SCRIPT), str(int(seconds)), text, str(self.settings.bot_id)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    @staticmethod
    def _reset_from_usage() -> Optional[float]:
        """When the exhausted window(s) reopen, read from the usage endpoint.

        Used when the CLI did not say. Only windows that are actually full
        count, and the latest of them wins, since all must clear to resume.
        """
        usage = usage_limits.current()
        now = time.time()
        windows = [
            (usage.five_hour, usage.five_hour_resets),
            (usage.weekly, usage.weekly_resets),
            *[(pct, resets) for _name, pct, resets in usage.scoped],
        ]
        full = [
            resets
            for pct, resets in windows
            if pct is not None and pct >= 100 and resets and resets > now
        ]
        return max(full) if full else None

    async def _schedule_limit_resume(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        claude_response: Any = None,
        error: Optional[BaseException] = None,
    ) -> None:
        """If a usage limit stopped the run, resume automatically after it resets.

        A wake is scheduled for the reset time plus a one-minute buffer, and
        you are told when. Reset time comes from the CLI's own limit event, else
        from the usage endpoint. Capped at MAX_LIMIT_RESUMES in a row; any run
        that finishes normally resets the count. Never raises.
        """
        try:
            if claude_response is not None:
                if not getattr(claude_response, "limit_hit", False):
                    context.user_data["limit_resume_attempts"] = 0
                    return
            elif error is None or "usage limit" not in str(error).lower():
                return

            tries = int(context.user_data.get("limit_resume_attempts", 0))
            if tries >= MAX_LIMIT_RESUMES:
                logger.warning("Usage limit keeps stopping runs; no more auto-resumes")
                context.user_data["limit_resume_attempts"] = 0
                return

            now = time.time()
            reset_at = getattr(claude_response, "limit_resets_at", None)
            if not reset_at or reset_at <= now:
                reset_at = await asyncio.to_thread(self._reset_from_usage)
            if not reset_at:
                logger.warning("Usage limit hit but the reset time is unknown")
                return

            delay = int(max(0.0, reset_at - now)) + LIMIT_RESUME_BUFFER_SECONDS
            if delay > MAX_LIMIT_RESUME_DELAY_SECONDS:
                logger.warning("Usage limit reset is implausibly far away", delay=delay)
                return

            context.user_data["limit_resume_attempts"] = tries + 1
            self._spawn_wake(update, delay, LIMIT_RESUME_TEXT)

            moment = datetime.fromtimestamp(now + delay, tz=timezone(timedelta(hours=9)))
            when = moment.strftime("%a %H:%M" if delay > 20 * 3600 else "%H:%M")
            await update.effective_message.reply_text(
                f"⏳ Usage limit reached. Resuming automatically at {when} KST "
                f"(in {format_elapsed(delay)}, includes a 1 min buffer)."
            )
            logger.info("Limit resume scheduled", delay=delay, attempt=tries + 1)
        except Exception as exc:
            logger.warning("Could not schedule the limit resume", error=str(exc))

    def _wake_if_empty(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, claude_response: Any
    ) -> None:
        """Schedule a nudge when Claude answered with nothing.

        The chat shows "(No content to display)" for an empty reply. Instead of
        leaving it there, a wake fires a few seconds later telling Claude not to
        do that. Skipped when you pressed Stop, and capped at
        MAX_EMPTY_REPLY_RETRIES in a row; any non-empty reply resets the count.
        Never raises: this is a convenience and must not cost the reply.
        """
        try:
            if getattr(claude_response, "limit_hit", False):
                return  # a usage limit is not Claude choosing to say nothing
            empty = bool(getattr(claude_response, "no_text", False)) or not (
                getattr(claude_response, "content", "") or ""
            ).strip()
            if not empty:
                context.user_data["empty_reply_retries"] = 0
                return
            if getattr(claude_response, "interrupted", False):
                return
            tries = int(context.user_data.get("empty_reply_retries", 0))
            if tries >= MAX_EMPTY_REPLY_RETRIES:
                logger.warning("Empty replies kept coming; no more auto-wakes")
                context.user_data["empty_reply_retries"] = 0
                return
            context.user_data["empty_reply_retries"] = tries + 1

            self._spawn_wake(update, EMPTY_REPLY_WAKE_SECONDS, EMPTY_REPLY_WAKE_TEXT)
            logger.info("Empty reply: wake scheduled", attempt=tries + 1)
        except Exception as exc:
            logger.warning("Could not schedule the empty-reply wake", error=str(exc))

    @staticmethod
    def _is_timeout_error(error: Optional[BaseException]) -> bool:
        """True when the error is the SDK request timeout."""
        if error is None:
            return False
        if type(error).__name__ == "ClaudeTimeoutError":
            return True
        text = str(error).lower()
        return "claude sdk timed out" in text

    def _wake_if_timeout(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        error: Optional[BaseException],
    ) -> bool:
        """Schedule a continue-wake when the SDK request timeout killed a turn.

        Call with the error on failure, or with None after a run that finished,
        which resets the count. Capped at MAX_TIMEOUT_RETRIES in a row.
        Returns True when a wake was scheduled. Never raises.
        """
        try:
            if error is None:
                context.user_data["timeout_retries"] = 0
                return False
            if not self._is_timeout_error(error):
                return False
            tries = int(context.user_data.get("timeout_retries", 0))
            if tries >= MAX_TIMEOUT_RETRIES:
                logger.warning("Turns keep timing out; no more auto-continues")
                context.user_data["timeout_retries"] = 0
                return False
            context.user_data["timeout_retries"] = tries + 1

            self._spawn_wake(update, TIMEOUT_WAKE_SECONDS, TIMEOUT_WAKE_TEXT)
            logger.info("Request timeout: continue wake scheduled", attempt=tries + 1)
            return True
        except Exception as exc:
            logger.warning("Could not schedule the timeout wake", error=str(exc))
            return False

    def _wake_if_disconnected(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, claude_response: Any
    ) -> None:
        """Schedule a continue-wake when a run lost its connection to Claude.

        Adds a line to the reply saying so. Any run that did reach Claude resets
        the count. Never raises.
        """
        try:
            if not getattr(claude_response, "connection_lost", False):
                context.user_data["reconnect_retries"] = 0
                return
            if getattr(claude_response, "interrupted", False):
                return
            tries = int(context.user_data.get("reconnect_retries", 0))
            if tries >= len(RECONNECT_WAKE_SECONDS):
                logger.warning("Claude stays unreachable; no more auto-continues")
                context.user_data["reconnect_retries"] = 0
                claude_response.content += (
                    "\n\nI stopped retrying. Send \"continue\" to go on."
                )
                return
            context.user_data["reconnect_retries"] = tries + 1

            delay = RECONNECT_WAKE_SECONDS[tries]
            self._spawn_wake(update, delay, RECONNECT_WAKE_TEXT)
            logger.info(
                "Connection lost: continue wake scheduled",
                delay=delay,
                attempt=tries + 1,
            )
            claude_response.content += (
                "\n\n🔁 Session kept. I continue by myself once the connection is back."
            )
        except Exception as exc:
            logger.warning("Could not schedule the reconnect wake", error=str(exc))

    def _make_stream_callback(
        self,
        verbose_level: int,
        progress_msg: Any,
        tool_log: List[Dict[str, Any]],
        start_time: float,
        reply_markup: Optional[InlineKeyboardMarkup] = None,
        draft_streamer: Optional[DraftStreamer] = None,
        interrupt_event: Optional[asyncio.Event] = None,
        session_name: str = "",
    ) -> Optional[Callable[[StreamUpdate], Any]]:
        """Create a stream callback for verbose progress updates.


        Returns None when verbose_level is 0 **and** no MCP image
        collection or draft streaming is requested.
        Typing indicators are handled by a separate heartbeat task.
        """
        if verbose_level == 0 and draft_streamer is None:
            return None

        last_edit_time = [0.0]  # mutable container for closure
        waiting: List[asyncio.Task] = []  # an update held back by the pace

        def over() -> bool:
            if interrupt_event is not None and interrupt_event.is_set():
                return True
            registry = getattr(self, "progress_registry", None)
            return registry is not None and not registry.has(
                progress_msg.chat_id, progress_msg.message_id
            )

        async def _show() -> None:
            last_edit_time[0] = time.time()
            try:
                if getattr(self.settings, "rich_replies", False) is True:
                    first = working_line(session_name, time.time() - start_time)
                    text = rich.progress(first, tool_log, _tool_icon)
                    if await rich.edit(progress_msg, text, reply_markup):
                        return
                await progress_msg.edit_text(
                    self._format_verbose_progress(
                        tool_log, verbose_level, start_time, session_name
                    ),
                    reply_markup=reply_markup,
                )
            except Exception as exc:
                logger.debug("Progress not updated", error=str(exc))

        async def _show_later(delay: float) -> None:
            await asyncio.sleep(delay)
            waiting.clear()
            if not over():  # the reply may be out by now
                await _show()

        async def _on_stream(update_obj: StreamUpdate) -> None:
            # Stop all streaming activity after interrupt
            if interrupt_event is not None and interrupt_event.is_set():
                return


            # Capture tool calls
            if update_obj.tool_calls:
                for tc in update_obj.tool_calls:
                    name = tc.get("name", "unknown")
                    detail = self._summarize_tool_input(name, tc.get("input", {}))
                    if verbose_level >= 1:
                        tool_log.append(
                            {"kind": "tool", "name": name, "detail": detail}
                        )
                    if draft_streamer:
                        icon = _tool_icon(name)
                        line = (
                            f"{icon} {name}: {detail}" if detail else f"{icon} {name}"
                        )
                        await draft_streamer.append_tool(line)

            # Capture assistant text (reasoning / commentary)
            if update_obj.type == "assistant" and update_obj.content:
                text = update_obj.content.strip()
                if text:
                    first_line = text.split("\n", 1)[0].strip()
                    if first_line:
                        if verbose_level >= 1:
                            tool_log.append(
                                {"kind": "text", "detail": text}
                            )
                        if draft_streamer:
                            await draft_streamer.append_tool(
                                f"\U0001f4ac {first_line[:120]}"
                            )

            # Stream text to user via draft (prefer token deltas;
            # skip full assistant messages to avoid double-appending)
            if draft_streamer and update_obj.content:
                if update_obj.type == "stream_delta":
                    await draft_streamer.append_text(update_obj.content)

            # Keep to a pace Telegram accepts. What comes too soon is shown a
            # little later, not dropped. A remark alone always waits: it may be
            # the answer itself, which is about to arrive as the reply.
            if not draft_streamer and verbose_level >= 1 and tool_log and not waiting:
                wait = PROGRESS_SECONDS - (time.time() - last_edit_time[0])
                if not update_obj.tool_calls:
                    wait = PROGRESS_SECONDS
                if wait > 0:
                    waiting.append(asyncio.create_task(_show_later(wait)))
                else:
                    await _show()

        return _on_stream

    async def _handle_typed_answer(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Feed a typed message to the question a turn is blocked on."""
        message = update.effective_message
        if message is None or not message.text:
            return
        if message.via_bot is not None:
            # An injected wake, not a person answering. Let it through to be
            # handled as the request it is.
            return
        from telegram.ext import ApplicationHandlerStop

        from .handlers import login_command
        from .utils.ask_user import answer_with_text

        # First: a reply to a /btw answer is never the answer to a question.
        if aside_chat.is_followup(message):
            aside = await aside_chat.take(message)
            if aside is None:
                await message.reply_text(aside_chat.FORGOTTEN)
            else:
                await self._answer_aside(update, context, message.text, aside)
            raise ApplicationHandlerStop

        user = update.effective_user
        if login_command.is_code(user.id if user else None, message.text):
            await login_command.finish(update, message.text)
            raise ApplicationHandlerStop

        if answer_with_text(message.text):
            logger.info(
                "Question answered by typing",
                user_id=update.effective_user.id if update.effective_user else None,
            )
            # Consumed: it was an answer, not a new request.
            raise ApplicationHandlerStop

    async def _handle_ask_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Settle a question a running turn is blocked on."""
        query = update.callback_query
        if query is None or not query.data:
            return
        from .utils.ask_user import tap

        result = tap(query.data)
        # Logged because without it a stray tap is invisible: the only trace
        # is an answerCallbackQuery in the HTTP noise, which says a button was
        # pressed but never which one.
        logger.info(
            "Question button tapped",
            data=query.data,
            kind=result.kind,
            label=result.label,
            user_id=update.effective_user.id if update.effective_user else None,
        )

        if result.kind == "closed":
            await query.answer("That question is closed.")
            return

        await query.answer((result.label or "")[:200])

        if result.kind == "confirm":
            try:
                await query.edit_message_text(
                    result.text,
                    parse_mode="HTML",
                    reply_markup=result.keyboard,
                )
            except Exception:
                logger.debug("ask: could not redraw the question")

    def _make_asker(self, update: Update):
        """A callable the tool gate can await to put a question to the user."""

        async def asker(tool_input):
            from .utils.ask_user import ask

            return await ask(update.message, tool_input)

        return asker

    def _rich_reply(
        self,
        content: str,
        context: ContextTypes.DEFAULT_TYPE,
        claude_response: Any = None,
    ) -> Optional[List[str]]:
        """The reply as a rich message, or None when this bot does not use them."""
        if getattr(self.settings, "rich_replies", False) is not True:
            return None
        return rich.build(content, context, claude_response)

    async def _send_rich(
        self,
        update: Update,
        parts: Optional[List[str]],
        markup: Optional[InlineKeyboardMarkup] = None,
        on_last: Optional[Callable[[int], None]] = None,
    ) -> bool:
        """Send a rich reply; False means the old format has to be sent."""
        from .utils.formatting import ResponseFormatter

        async def old_way(part: str) -> None:
            for message in ResponseFormatter(self.settings).format_claude_response(
                html.unescape(part)
            ):
                await update.message.reply_text(
                    message.text, parse_mode=message.parse_mode
                )

        return await rich.send(update.message, parts, old_way, markup, on_last)

    async def _flush_outbox(self, update: Update) -> None:
        """Send whatever Claude left in the outbox, right before its reply.

        The reply is then the last thing in the chat, below the files it talks
        about. Runs on every turn, including one that failed, so a file written
        before an error still gets out.
        """
        try:
            result = await outbox.deliver(update.message)
        except Exception as exc:  # the drop box must never break a reply
            logger.warning("Outbox sweep failed", error=str(exc))
            return
        note = result.note()
        if note:
            try:
                await update.message.reply_text(note)
            except Exception:
                logger.debug("Outbox note could not be sent")

    async def agentic_text(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Direct Claude passthrough. Simple progress. No suggestions."""
        user_id = update.effective_user.id
        message_text = update.message.text

        logger.info(
            "Agentic text message",
            user_id=user_id,
            message_length=len(message_text),
        )

        # Rate limit check
        rate_limiter = context.bot_data.get("rate_limiter")
        if rate_limiter:
            allowed, limit_message = await rate_limiter.check_rate_limit(user_id, 0.001)
            if not allowed:
                await update.message.reply_text(f"⏱️ {limit_message}")
                return

        await ignore_button.answered(update, context)
        ignore_button.on_message(update, context)

        chat = update.message.chat
        await chat.send_action("typing")

        verbose_level = self._get_verbose_level(context)

        # Create Stop button and interrupt event
        interrupt_event = asyncio.Event()
        stop_kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Stop", callback_data=f"stop:{user_id}")]]
        )
        progress_msg = await self._open_progress(
            update,
            working_line(await self._running_name(context, user_id)),
            reply_markup=stop_kb,
        )

        # Register active request for stop callback
        active_request = ActiveRequest(
            user_id=user_id,
            interrupt_event=interrupt_event,
            progress_msg=progress_msg,
        )
        self._active_requests[user_id] = active_request

        claude_integration = context.bot_data.get("claude_integration")
        if not claude_integration:
            self._active_requests.pop(user_id, None)
            await self._fail_progress(
                progress_msg, "Claude integration not available. Check configuration."
            )
            return

        current_dir = context.user_data.get(
            "current_directory", start_directory(self.settings)
        )
        session_id = context.user_data.get("claude_session_id")

        # Check if /new was used — skip auto-resume for this first message.
        # Flag is only cleared after a successful run so retries keep the intent.
        force_new = bool(context.user_data.get("force_new_session"))

        # --- Verbose progress tracking via stream callback ---
        tool_log: List[Dict[str, Any]] = []
        start_time = time.time()

        # Stream drafts (private chats only)
        draft_streamer: Optional[DraftStreamer] = None
        if self.settings.enable_stream_drafts and chat.type == "private":
            draft_streamer = DraftStreamer(
                bot=context.bot,
                chat_id=chat.id,
                draft_id=generate_draft_id(),
                message_thread_id=update.message.message_thread_id,
                throttle_interval=self.settings.stream_draft_interval,
            )

        on_stream = self._make_stream_callback(
            verbose_level,
            progress_msg,
            tool_log,
            start_time,
            reply_markup=stop_kb,
            draft_streamer=draft_streamer,
            interrupt_event=interrupt_event,
            session_name=await self._running_name(context, user_id),
        )

        # Independent typing heartbeat — stays alive even with no stream events
        heartbeat = self._start_typing_heartbeat(chat)

        success = True
        rich_parts: Optional[List[str]] = None
        ignore_kb: Optional[InlineKeyboardMarkup] = None
        try:
            claude_response = await claude_integration.run_command(
                prompt=message_text,
                working_directory=current_dir,
                user_id=user_id,
                session_id=session_id,
                on_stream=on_stream,
                force_new=force_new,
                interrupt_event=interrupt_event,
                model=model_command.current_model_id(context),
                effort=effort_command.current_effort(context),
                steering=self._steering_for(user_id),
                ask_user=self._make_asker(update),
            )

            ignore_kb = ignore_button.keyboard(
                context, claude_response.session_id, force_new and not session_id
            )

            # New session created successfully — clear the one-shot flag
            if force_new:
                context.user_data["force_new_session"] = False

            context.user_data["claude_session_id"] = claude_response.session_id
            # A model picked before the session existed now has an id to
            # attach to.
            model_command.bind_pending(context, claude_response.session_id)
            effort_command.bind_pending(context, claude_response.session_id)

            # Track directory changes
            from .handlers.common import _update_working_directory_from_claude_response

            _update_working_directory_from_claude_response(
                claude_response, context, self.settings, user_id
            )

            # Store interaction
            storage = context.bot_data.get("storage")
            if storage:
                try:
                    await storage.save_claude_interaction(
                        user_id=user_id,
                        session_id=claude_response.session_id,
                        prompt=message_text,
                        response=claude_response,
                        ip_address=None,
                    )
                except Exception as e:
                    logger.warning("Failed to log interaction", error=str(e))

            # Format response (no reply_markup — strip keyboards)
            from .utils.formatting import ResponseFormatter

            formatter = ResponseFormatter(self.settings)

            self._wake_if_disconnected(update, context, claude_response)
            response_content = claude_response.content
            if claude_response.interrupted:
                response_content = (
                    response_content or ""
                ) + "\n\n_(Interrupted by user)_"

            formatted_messages = formatter.format_claude_response(response_content)
            formatted_messages = attach_header(
                formatted_messages, context, claude_response
            )
            rich_parts = self._rich_reply(
                response_content, context, claude_response
            )
            self._wake_if_empty(update, context, claude_response)
            self._wake_if_timeout(update, context, None)
            await self._schedule_limit_resume(update, context, claude_response)

        except Exception as e:
            await self._schedule_limit_resume(update, context, None, e)
            timeout_wake = self._wake_if_timeout(update, context, e)
            success = False
            logger.error("Claude integration failed", error=str(e), user_id=user_id)
            from .handlers.common import _format_error_message
            from .utils.formatting import FormattedMessage

            error_text = _format_error_message(e)
            if timeout_wake:
                error_text += (
                    f"\n\n🔁 Auto-continuing in {TIMEOUT_WAKE_SECONDS}s "
                    "(session kept)."
                )
            formatted_messages = [FormattedMessage(error_text, parse_mode="HTML")]
        finally:
            heartbeat.cancel()
            self._active_requests.pop(user_id, None)
            if draft_streamer:
                try:
                    await draft_streamer.flush()
                except Exception:
                    logger.debug("Draft flush failed in finally block", user_id=user_id)

        await self._flush_outbox(update)
        await self._close_progress(progress_msg)

        button_on: List[int] = []
        if await self._send_rich(update, rich_parts, ignore_kb, button_on.append):
            formatted_messages = []
        for i, message in enumerate(formatted_messages):
            if not message.text or not message.text.strip():
                continue
            try:
                await update.message.reply_text(
                    message.text,
                    parse_mode=message.parse_mode,
                    reply_markup=None,  # No keyboards in agentic mode
                    reply_to_message_id=(
                        update.message.message_id if i == 0 else None
                    ),
                )
                if i < len(formatted_messages) - 1:
                    await asyncio.sleep(0.5)
            except Exception as send_err:
                logger.warning(
                    "Failed to send HTML response, retrying as plain text",
                    error=str(send_err),
                    message_index=i,
                )
                try:
                    await update.message.reply_text(
                        message.text,
                        reply_markup=None,
                        reply_to_message_id=(
                            update.message.message_id if i == 0 else None
                        ),
                    )
                except Exception as plain_err:
                    await update.message.reply_text(
                        f"Failed to deliver response "
                        f"(Telegram error: {str(plain_err)[:150]}). "
                        f"Please try again.",
                        reply_to_message_id=(
                            update.message.message_id if i == 0 else None
                        ),
                    )

        if ignore_kb:
            try:
                if not button_on:  # the reply went out in the old format
                    sent = await update.message.reply_text(
                        "Not needed?", reply_markup=ignore_kb
                    )
                    button_on.append(sent.message_id)
                await ignore_button.shown(
                    context, chat.id, claude_response.session_id, button_on[0]
                )
            except Exception as exc:
                logger.warning("Ignore button could not be sent", error=str(exc))

        # Audit log
        audit_logger = context.bot_data.get("audit_logger")
        if audit_logger:
            await audit_logger.log_command(
                user_id=user_id,
                command="text_message",
                args=[message_text[:100]],
                success=success,
            )

    async def agentic_document(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Process file upload -> Claude, minimal chrome."""
        user_id = update.effective_user.id
        await ignore_button.answered(update, context)
        ignore_button.on_message(update, context)
        document = update.message.document

        logger.info(
            "Agentic document upload",
            user_id=user_id,
            filename=document.file_name,
        )

        # Security validation
        security_validator = context.bot_data.get("security_validator")
        if security_validator:
            valid, error = security_validator.validate_filename(document.file_name)
            if not valid:
                await update.message.reply_text(f"File rejected: {error}")
                return

        # Size check — Telegram's bot API caps downloads at 20 MB.
        max_size = 20 * 1024 * 1024
        if document.file_size > max_size:
            await update.message.reply_text(
                f"File too large ({document.file_size / 1024 / 1024:.1f}MB). Max: 20MB."
            )
            return

        chat = update.message.chat
        await chat.send_action("typing")
        interrupt_event = asyncio.Event()
        stop_kb = self._stop_keyboard(user_id)
        progress_msg = await self._open_progress(
            update,
            working_line(await self._running_name(context, user_id)),
            reply_markup=stop_kb,
        )
        self._active_requests[user_id] = ActiveRequest(
            user_id=user_id,
            interrupt_event=interrupt_event,
            progress_msg=progress_msg,
        )

        # Save the upload to the inbox and hand Claude the *path*. Inlining the
        # bytes would cap us at text files small enough to fit in a prompt;
        # a path works for PDFs, archives and multi-MB data alike.
        prompt: Optional[str] = None
        try:
            tg_file = await document.get_file()
            saved_path = await uploads.save_telegram_file(
                tg_file, document.file_name, update.message.message_id
            )
            prompt = uploads.build_prompt(
                saved_path, update.message.caption, kind="file"
            )
            uploads.cleanup()
        except Exception as exc:
            logger.error("Upload save failed", error=str(exc), user_id=user_id)
            self._active_requests.pop(user_id, None)
            await self._fail_progress(
                progress_msg, f"Could not save the file: {exc}"
            )
            return

        # Process with Claude
        claude_integration = context.bot_data.get("claude_integration")
        if not claude_integration:
            self._active_requests.pop(user_id, None)
            await self._fail_progress(
                progress_msg, "Claude integration not available. Check configuration."
            )
            return

        current_dir = context.user_data.get(
            "current_directory", start_directory(self.settings)
        )
        session_id = context.user_data.get("claude_session_id")

        # Check if /new was used — skip auto-resume for this first message.
        # Flag is only cleared after a successful run so retries keep the intent.
        force_new = bool(context.user_data.get("force_new_session"))

        verbose_level = self._get_verbose_level(context)
        tool_log: List[Dict[str, Any]] = []
        start_time = time.time()
        on_stream = self._make_stream_callback(
            verbose_level,
            progress_msg,
            tool_log,
            start_time,
            reply_markup=stop_kb,
            interrupt_event=interrupt_event,
            session_name=await self._running_name(context, user_id),
        )

        heartbeat = self._start_typing_heartbeat(chat)
        try:
            claude_response = await claude_integration.run_command(
                prompt=prompt,
                working_directory=current_dir,
                user_id=user_id,
                session_id=session_id,
                on_stream=on_stream,
                force_new=force_new,
                interrupt_event=interrupt_event,
                model=model_command.current_model_id(context),
                effort=effort_command.current_effort(context),
                steering=self._steering_for(user_id),
            )

            if force_new:
                context.user_data["force_new_session"] = False

            context.user_data["claude_session_id"] = claude_response.session_id
            model_command.bind_pending(context, claude_response.session_id)
            effort_command.bind_pending(context, claude_response.session_id)

            from .handlers.common import _update_working_directory_from_claude_response

            _update_working_directory_from_claude_response(
                claude_response, context, self.settings, user_id
            )

            from .utils.formatting import ResponseFormatter

            formatter = ResponseFormatter(self.settings)
            self._wake_if_disconnected(update, context, claude_response)
            response_content = claude_response.content
            if claude_response.interrupted:
                response_content = (
                    response_content or ""
                ) + "\n\n_(Interrupted by user)_"
            formatted_messages = formatter.format_claude_response(response_content)
            formatted_messages = attach_header(
                formatted_messages, context, claude_response
            )
            rich_parts = self._rich_reply(
                response_content, context, claude_response
            )
            self._wake_if_empty(update, context, claude_response)
            await self._schedule_limit_resume(update, context, claude_response)
            self._wake_if_timeout(update, context, None)

            await self._flush_outbox(update)
            await self._close_progress(progress_msg)

            if await self._send_rich(update, rich_parts):
                formatted_messages = []
            for i, message in enumerate(formatted_messages):
                if not message.text or not message.text.strip():
                    continue
                await update.message.reply_text(
                    message.text,
                    parse_mode=message.parse_mode,
                    reply_markup=None,
                    reply_to_message_id=(
                        update.message.message_id if i == 0 else None
                    ),
                )
                if i < len(formatted_messages) - 1:
                    await asyncio.sleep(0.5)


        except Exception as e:
            await self._schedule_limit_resume(update, context, None, e)
            self._wake_if_timeout(update, context, e)
            from .handlers.common import _format_error_message

            await self._fail_progress(
                progress_msg, _format_error_message(e), parse_mode="HTML"
            )
            logger.error("Claude file processing failed", error=str(e), user_id=user_id)
        finally:
            heartbeat.cancel()
            self._active_requests.pop(user_id, None)
            await self._flush_outbox(update)

    async def agentic_photo(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Process photo -> Claude, minimal chrome."""
        user_id = update.effective_user.id
        await ignore_button.answered(update, context)
        ignore_button.on_message(update, context)

        features = context.bot_data.get("features")
        image_handler = features.get_image_handler() if features else None

        if not image_handler:
            await update.message.reply_text("Photo processing is not available.")
            return

        chat = update.message.chat
        await chat.send_action("typing")
        interrupt_event = asyncio.Event()
        stop_kb = self._stop_keyboard(user_id)
        progress_msg = await self._open_progress(
            update,
            working_line(await self._running_name(context, user_id)),
            reply_markup=stop_kb,
        )
        self._active_requests[user_id] = ActiveRequest(
            user_id=user_id,
            interrupt_event=interrupt_event,
            progress_msg=progress_msg,
        )

        try:
            photo = update.message.photo[-1]
            processed_image = await image_handler.process_image(
                photo, update.message.caption
            )
            fmt = processed_image.metadata.get("format", "png")
            images = [
                {
                    "data": processed_image.base64_data,
                    "media_type": _MEDIA_TYPE_MAP.get(fmt, "image/png"),
                }
            ]

            # Claude sees the pixels inline (base64 block), but also keep a
            # copy on disk so it can be re-opened, cropped or referenced by
            # path later in the conversation.
            prompt = processed_image.prompt
            try:
                tg_file = await photo.get_file()
                saved_path = await uploads.save_telegram_file(
                    tg_file,
                    f"photo_{photo.file_unique_id}.{fmt}",
                    update.message.message_id,
                )
                prompt = f"{prompt}\n\n[uploaded image] `{saved_path}`"
                uploads.cleanup()
            except Exception as exc:
                logger.warning("Photo copy to inbox failed", error=str(exc))

            await self._handle_agentic_media_message(
                update=update,
                context=context,
                prompt=prompt,
                progress_msg=progress_msg,
                user_id=user_id,
                chat=chat,
                images=images,
                interrupt_event=interrupt_event,
                stop_kb=stop_kb,
            )

        except Exception as e:
            await self._schedule_limit_resume(update, context, None, e)
            self._wake_if_timeout(update, context, e)
            from .handlers.common import _format_error_message

            self._active_requests.pop(user_id, None)
            await self._fail_progress(
                progress_msg, _format_error_message(e), parse_mode="HTML"
            )
            logger.error(
                "Claude photo processing failed", error=str(e), user_id=user_id
            )

    async def agentic_voice(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Transcribe voice message -> Claude, minimal chrome."""
        user_id = update.effective_user.id
        await ignore_button.answered(update, context)
        ignore_button.on_message(update, context)

        features = context.bot_data.get("features")
        voice_handler = features.get_voice_handler() if features else None

        if not voice_handler:
            await update.message.reply_text(self._voice_unavailable_message())
            return

        chat = update.message.chat
        await chat.send_action("typing")
        interrupt_event = asyncio.Event()
        stop_kb = self._stop_keyboard(user_id)
        progress_msg = await self._open_progress(
            update, "Transcribing...", reply_markup=stop_kb
        )
        self._active_requests[user_id] = ActiveRequest(
            user_id=user_id,
            interrupt_event=interrupt_event,
            progress_msg=progress_msg,
        )

        try:
            voice = update.message.voice
            processed_voice = await voice_handler.process_voice_message(
                voice, update.message.caption
            )

            if not interrupt_event.is_set():
                await progress_msg.edit_text(
                    working_line(await self._running_name(context, user_id)), reply_markup=stop_kb
                )
            await self._handle_agentic_media_message(
                update=update,
                context=context,
                prompt=processed_voice.prompt,
                progress_msg=progress_msg,
                user_id=user_id,
                chat=chat,
                interrupt_event=interrupt_event,
                stop_kb=stop_kb,
            )

        except Exception as e:
            await self._schedule_limit_resume(update, context, None, e)
            self._wake_if_timeout(update, context, e)
            from .handlers.common import _format_error_message

            self._active_requests.pop(user_id, None)
            await self._fail_progress(
                progress_msg, _format_error_message(e), parse_mode="HTML"
            )
            logger.error(
                "Claude voice processing failed", error=str(e), user_id=user_id
            )

    async def _handle_agentic_media_message(
        self,
        *,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        prompt: str,
        progress_msg: Any,
        user_id: int,
        chat: Any,
        images: Optional[List[Dict[str, str]]] = None,
        interrupt_event: Optional[asyncio.Event] = None,
        stop_kb: Optional[InlineKeyboardMarkup] = None,
    ) -> None:
        """Run a media-derived prompt through Claude and send responses."""
        claude_integration = context.bot_data.get("claude_integration")
        if not claude_integration:
            self._active_requests.pop(user_id, None)
            await self._fail_progress(
                progress_msg, "Claude integration not available. Check configuration."
            )
            return

        # Stop pressed while the photo/voice was still being prepared.
        if interrupt_event is not None and interrupt_event.is_set():
            self._active_requests.pop(user_id, None)
            await self._fail_progress(progress_msg, "Stopped.")
            return

        current_dir = context.user_data.get(
            "current_directory", start_directory(self.settings)
        )
        session_id = context.user_data.get("claude_session_id")
        force_new = bool(context.user_data.get("force_new_session"))

        verbose_level = self._get_verbose_level(context)
        tool_log: List[Dict[str, Any]] = []
        start_time = time.time()
        on_stream = self._make_stream_callback(
            verbose_level,
            progress_msg,
            tool_log,
            start_time,
            reply_markup=stop_kb,
            interrupt_event=interrupt_event,
            session_name=await self._running_name(context, user_id),
        )

        heartbeat = self._start_typing_heartbeat(chat)
        try:
            claude_response = await claude_integration.run_command(
                prompt=prompt,
                working_directory=current_dir,
                user_id=user_id,
                session_id=session_id,
                on_stream=on_stream,
                force_new=force_new,
                images=images,
                interrupt_event=interrupt_event,
                model=model_command.current_model_id(context),
                effort=effort_command.current_effort(context),
                steering=self._steering_for(user_id),
            )
        finally:
            heartbeat.cancel()
            self._active_requests.pop(user_id, None)

        if force_new:
            context.user_data["force_new_session"] = False

        context.user_data["claude_session_id"] = claude_response.session_id
        model_command.bind_pending(context, claude_response.session_id)
        effort_command.bind_pending(context, claude_response.session_id)

        from .handlers.common import _update_working_directory_from_claude_response

        _update_working_directory_from_claude_response(
            claude_response, context, self.settings, user_id
        )

        from .utils.formatting import ResponseFormatter

        formatter = ResponseFormatter(self.settings)
        self._wake_if_disconnected(update, context, claude_response)
        response_content = claude_response.content
        if claude_response.interrupted:
            response_content = (response_content or "") + "\n\n_(Interrupted by user)_"
        formatted_messages = formatter.format_claude_response(response_content)
        formatted_messages = attach_header(formatted_messages, context, claude_response)
        rich_parts = self._rich_reply(
            response_content, context, claude_response
        )
        self._wake_if_empty(update, context, claude_response)
        await self._schedule_limit_resume(update, context, claude_response)
        self._wake_if_timeout(update, context, None)

        await self._flush_outbox(update)
        await self._close_progress(progress_msg)

        if await self._send_rich(update, rich_parts):
            formatted_messages = []
        # Use MCP-collected images (from send_image_to_user tool calls).
        for i, message in enumerate(formatted_messages):
            if not message.text or not message.text.strip():
                continue
            await update.message.reply_text(
                message.text,
                parse_mode=message.parse_mode,
                reply_markup=None,
                reply_to_message_id=(update.message.message_id if i == 0 else None),
            )
            if i < len(formatted_messages) - 1:
                await asyncio.sleep(0.5)

    async def _handle_unknown_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Forward unknown slash commands to Claude in agentic mode.

        Known commands are handled by their own CommandHandlers (group 0);
        this handler fires for *every* COMMAND message in group 10 but
        returns immediately when the command is registered, preventing
        double execution.
        """
        msg = update.effective_message
        if not msg or not msg.text:
            return
        cmd = msg.text.split()[0].lstrip("/").split("@")[0].lower()
        if cmd in self._known_commands:
            return  # let the registered CommandHandler take care of it
        # Forward unrecognised /commands to Claude as natural language
        await self.agentic_text(update, context)

    def _voice_unavailable_message(self) -> str:
        """Return provider-aware guidance when voice feature is unavailable."""
        if self.settings.voice_provider == "local":
            return (
                "Voice processing is not available. "
                "Ensure whisper.cpp is installed and the model file exists. "
                "Check WHISPER_CPP_BINARY_PATH and WHISPER_CPP_MODEL_PATH settings."
            )
        return (
            "Voice processing is not available. "
            f"Set {self.settings.voice_provider_api_key_env} "
            f"for {self.settings.voice_provider_display_name} and install "
            'voice extras with: pip install "claude-code-telegram[voice]"'
        )

    async def agentic_repo(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """List repos in workspace or switch to one.

        /repo          — list subdirectories with git indicators
        /repo <name>   — switch to that directory, resume session if available
        """
        args = update.message.text.split()[1:] if update.message.text else []
        base = start_directory(self.settings)
        current_dir = context.user_data.get("current_directory", base)

        if args:
            # Switch to named repo
            target_name = args[0]
            target_path = base / target_name
            if not target_path.is_dir():
                await update.message.reply_text(
                    f"Directory not found: <code>{escape_html(target_name)}</code>",
                    parse_mode="HTML",
                )
                return

            context.user_data["current_directory"] = target_path

            # Try to find a resumable session
            claude_integration = context.bot_data.get("claude_integration")
            session_id = None
            if claude_integration:
                existing = await claude_integration._find_resumable_session(
                    update.effective_user.id, target_path
                )
                if existing:
                    session_id = existing.session_id
            context.user_data["claude_session_id"] = session_id

            is_git = (target_path / ".git").is_dir()
            git_badge = " (git)" if is_git else ""
            session_badge = " · session resumed" if session_id else ""

            await update.message.reply_text(
                f"Switched to <code>{escape_html(target_name)}/</code>"
                f"{git_badge}{session_badge}",
                parse_mode="HTML",
            )
            return

        # No args — list repos
        try:
            entries = sorted(
                [
                    d
                    for d in base.iterdir()
                    if d.is_dir() and not d.name.startswith(".")
                ],
                key=lambda d: d.name,
            )
        except OSError as e:
            await update.message.reply_text(f"Error reading workspace: {e}")
            return

        if not entries:
            await update.message.reply_text(
                f"No repos in <code>{escape_html(str(base))}</code>.\n"
                'Clone one by telling me, e.g. <i>"clone org/repo"</i>.',
                parse_mode="HTML",
            )
            return

        lines: List[str] = []
        keyboard_rows: List[list] = []  # type: ignore[type-arg]
        current_name = current_dir.name if current_dir != base else None

        for d in entries:
            is_git = (d / ".git").is_dir()
            icon = "\U0001f4e6" if is_git else "\U0001f4c1"
            marker = " \u25c0" if d.name == current_name else ""
            lines.append(f"{icon} <code>{escape_html(d.name)}/</code>{marker}")

        # Build inline keyboard (2 per row)
        for i in range(0, len(entries), 2):
            row = []
            for j in range(2):
                if i + j < len(entries):
                    name = entries[i + j].name
                    row.append(InlineKeyboardButton(name, callback_data=f"cd:{name}"))
            keyboard_rows.append(row)

        reply_markup = InlineKeyboardMarkup(keyboard_rows)

        await update.message.reply_text(
            "<b>Repos</b>\n\n" + "\n".join(lines),
            parse_mode="HTML",
            reply_markup=reply_markup,
        )

    def _steering_for(self, user_id: int) -> Optional[Steering]:
        """The running request's /tell inbox."""
        active = self._active_requests.get(user_id)
        return active.steering if active else None

    @staticmethod
    def _command_text(update: Update) -> str:
        """Everything after the command, line breaks included."""
        parts = (update.message.text or "").split(maxsplit=1)
        return parts[1].strip() if len(parts) > 1 else ""

    async def agentic_tell(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Pass a message into the running work; it joins at the next pause.

        Runs beside the request it is aimed at (see update_processor). With
        nothing running it becomes an ordinary message.
        """
        text = self._command_text(update)
        if not text:
            await update.message.reply_text(
                "Usage: /tell <message>\nPasses it into the running work."
            )
            return

        await self._pass_on(update, text)

    async def _share_aside(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """📥 under a /btw answer: give the side chat to the main one."""
        text = await aside_chat.share(update.callback_query)
        if text:
            await self._pass_on(update, text, again=True)

    async def _pass_on(self, update: Update, text: str, again: bool = False) -> None:
        """Hand text to the running work, or send it as a normal message.

        `again`: also send it as one when the work ended before reading it.
        """
        message = update.effective_message
        steering = self._steering_for(update.effective_user.id)
        seen = await steering.send(text) if steering else None
        if seen is None:
            self._spawn_wake(update, 0, text)
            await message.reply_text(
                "Nothing is running to pass this to, so I'm sending it as a "
                "normal message."
            )
            return

        note = await message.reply_text(
            "📨 Passed on. It will be read at the next pause between steps."
        )
        if await seen:
            result = "👀 Read by the running work."
        elif again:
            self._spawn_wake(update, 0, text)
            result = "The work ended before reading this, so I'm sending it now."
        else:
            result = (
                "⚠️ The work ended before reading this. Send it again as a "
                "normal message if you still want it."
            )
        try:
            await note.edit_text(result)
        except Exception as exc:
            logger.debug("Could not update the /tell note", error=str(exc))

    async def agentic_btw(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Answer a side question from a throwaway copy of the session.

        Runs beside the main request and never writes to its session.
        """
        user_id = update.effective_user.id
        question = self._command_text(update)
        if not question:
            await update.message.reply_text(
                "Usage: /btw <question>\n"
                "Answers on the side without stopping the running work."
            )
            return
        # A running request knows its own session, which may be newer than
        # the one on record (first message after /new).
        steering = self._steering_for(user_id)
        session_id = (steering.session_id if steering else None) or (
            context.user_data.get("claude_session_id")
        )
        await self._answer_aside(
            update, context, question, aside_chat.Aside(session_id)
        )

    async def _answer_aside(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        question: str,
        aside: aside_chat.Aside,
    ) -> None:
        """Answer a /btw or a follow-up to one, with a button to go on."""
        user_id = update.effective_user.id
        if user_id in self._asides:
            await update.message.reply_text(
                "Still answering your last /btw. Try again when it's done."
            )
            return
        claude_integration = context.bot_data.get("claude_integration")
        if not claude_integration:
            await update.message.reply_text("Claude integration not available.")
            return

        from .utils.formatting import FormattedMessage, ResponseFormatter

        def answered(message_id: int) -> None:
            aside_chat.remember(update.message.chat.id, message_id, aside)

        markup: Optional[InlineKeyboardMarkup] = None
        self._asides.add(user_id)
        heartbeat = self._start_typing_heartbeat(update.message.chat)
        try:
            answer = await claude_integration.ask_aside(
                question=aside.ask(question),
                working_directory=context.user_data.get(
                    "current_directory", start_directory(self.settings)
                ),
                user_id=user_id,
                session_id=aside.session_id,
                model=model_command.current_model_id(context),
                effort=effort_command.current_effort(context),
            )
            if answer is None:
                messages = [FormattedMessage("There is no session to ask about yet.")]
            else:
                aside = aside.then(question, answer or "(no answer)")
                markup = aside_chat.keyboard()
                answer = f"💬 {answer or '(no answer)'}"
                messages = ResponseFormatter(self.settings).format_claude_response(
                    answer
                )
                if await self._send_rich(
                    update, self._rich_reply(answer, None), markup, answered
                ):
                    messages = []
        except Exception as exc:
            logger.error("Side question failed", error=str(exc), user_id=user_id)
            messages = [
                FormattedMessage(
                    f"Side question failed: {str(exc)[:300]}\n"
                    "The main work is not affected.",
                    parse_mode=None,
                )
            ]
        finally:
            heartbeat.cancel()
            self._asides.discard(user_id)

        messages = [m for m in messages if (m.text or "").strip()]
        for i, message in enumerate(messages):
            last = markup if i == len(messages) - 1 else None
            try:
                sent = await update.message.reply_text(
                    message.text,
                    parse_mode=message.parse_mode,
                    reply_to_message_id=update.message.message_id,
                    reply_markup=last,
                )
            except Exception:
                sent = await update.message.reply_text(message.text, reply_markup=last)
            if last:
                answered(sent.message_id)

    async def _handle_stop_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle stop: callbacks — interrupt a running Claude request."""
        query = update.callback_query
        target_user_id = int(query.data.split(":", 1)[1])

        # Only the requesting user can stop their own request
        if query.from_user.id != target_user_id:
            await query.answer(
                "Only the requesting user can stop this.", show_alert=True
            )
            return

        active = self._active_requests.get(target_user_id)
        if not active:
            await query.answer("Already completed.", show_alert=False)
            return
        if active.interrupted:
            await query.answer("Already stopping...", show_alert=False)
            return

        active.interrupt_event.set()
        active.interrupted = True
        await query.answer("Stopping...", show_alert=False)

        try:
            await active.progress_msg.edit_text("Stopping...", reply_markup=None)
        except Exception:
            pass

    async def _agentic_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle cd: callbacks — switch directory and resume session if available."""
        query = update.callback_query
        await query.answer()

        data = query.data
        _, project_name = data.split(":", 1)

        base = start_directory(self.settings)
        new_path = base / project_name

        if not new_path.is_dir():
            await query.edit_message_text(
                f"Directory not found: <code>{escape_html(project_name)}</code>",
                parse_mode="HTML",
            )
            return

        context.user_data["current_directory"] = new_path

        # Look for a resumable session instead of always clearing
        claude_integration = context.bot_data.get("claude_integration")
        session_id = None
        if claude_integration:
            existing = await claude_integration._find_resumable_session(
                query.from_user.id, new_path
            )
            if existing:
                session_id = existing.session_id
        context.user_data["claude_session_id"] = session_id

        is_git = (new_path / ".git").is_dir()
        git_badge = " (git)" if is_git else ""
        session_badge = " · session resumed" if session_id else ""

        await query.edit_message_text(
            f"Switched to <code>{escape_html(project_name)}/</code>"
            f"{git_badge}{session_badge}",
            parse_mode="HTML",
        )

        # Audit log
        audit_logger = context.bot_data.get("audit_logger")
        if audit_logger:
            await audit_logger.log_command(
                user_id=query.from_user.id,
                command="cd",
                args=[project_name],
                success=True,
            )
