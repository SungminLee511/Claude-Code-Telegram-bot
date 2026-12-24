"""Replies as Telegram rich messages: real headings, tables, fold-outs.

Telegram reads the model's Markdown itself (Bot API `sendRichMessage`), so this
module only irons out where its reading differs from what the model meant, and
puts the session's name, the steps taken and the banner around the reply.

The library has no method for it yet, hence the direct API call. Whatever goes
wrong, the caller still holds the reply in the old format and sends that.
"""

from __future__ import annotations

import html
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

import structlog

logger = structlog.get_logger()

# Telegram allows 32768 characters and 500 blocks; the name, steps and banner
# need some of both.
_MAX_CHARS = 26000
_MAX_LINES = 380
_FOLD_CODE_OVER = 30
_MAX_STEPS = 40

_FENCE = re.compile(r"^(\s*)(`{3,}|~{3,})(.*)$")
_CODE_SPAN = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)+\|?\s*$")
_UNDERLINE = re.compile(r"^\s{0,3}(-{2,}|={2,})\s*$")
_BLOCK_START = re.compile(r"^\s*([-*+]\s|\d+[.)]\s|#{1,6}\s|>|\||```|~~~)")
_AUTOLINK = re.compile(r"<(https?://[^\s<>]+)>")
_IMAGE = re.compile(r"!\[([^\]]*)\]\((\S+?)(?:\s+\"[^\"]*\")?\)")
# $x^2$ is a formula; $4/$20 and $HOME are not.
_FORMULA = re.compile(r"\$\$?(?=\S)[^$\n]*[\\^_=][^$\n]*(?<=\S)\$\$?(?!\w)")


def _plain(text: str) -> str:
    """One stretch of prose, outside code and formulas."""
    text = _IMAGE.sub(lambda m: f"[{m[1] or m[2]}]({m[2]})", text)
    text = _AUTOLINK.sub(r"\1", text)
    # Unescaped, `<path>` would be taken for a tag and vanish.
    text = text.replace("&", "&amp;").replace("<", "&lt;")
    return re.sub(r"(?<!\\)\$", r"\\$", text)


def _around(pattern: re.Pattern, text: str, outside: Callable[[str], str]) -> str:
    """Apply `outside` to everything the pattern does not match."""
    out, at = [], 0
    for match in pattern.finditer(text):
        out += [outside(text[at : match.start()]), match[0]]
        at = match.end()
    return "".join(out + [outside(text[at:])])


def _line(text: str) -> str:
    return _around(_CODE_SPAN, text, lambda t: _around(_FORMULA, t, _plain))


def _fold(summary: str, inside: str) -> str:
    return f"<details><summary>{summary}</summary>\n\n{inside}\n\n</details>"


def _code_block(lines: List[str]) -> str:
    """A finished code block; a long one is folded away."""
    block = "\n".join(lines)
    count = len(lines) - 2
    if count <= _FOLD_CODE_OVER or lines[0][:1].isspace():
        return block
    language = lines[0].strip("`~ ").split(" ")[0]
    name = f"{html.escape(language)} · " if language else ""
    return "\n" + _fold(f"{name}{count} lines", block) + "\n"


def prepare(markdown: str) -> str:
    """The model's Markdown, in the form Telegram reads the same way."""
    lines = markdown.replace("\r\n", "\n").strip("\n").split("\n")
    out: List[str] = []
    code: List[str] = []
    fence = ""
    formula = in_table = False

    for i, line in enumerate(lines):
        if fence:
            code.append(line)
            mark = line.strip()
            if mark.startswith(fence) and not mark.strip(fence[0]):
                out.append(_code_block(code))
                fence, code = "", []
            continue
        opening = _FENCE.match(line)
        if opening and not formula and "`" not in opening[3]:
            fence, code, in_table = opening[2], [line], False
            continue
        if line.strip() == "$$":
            formula = not formula
            out.append(line)
            continue
        if formula:
            out.append(line)
            continue

        following = lines[i + 1] if i + 1 < len(lines) else ""
        if in_table:
            if "|" in line:
                out.append(line if _TABLE_RULE.match(line) else _line(line))
                continue
            in_table = False
            if line.strip():
                out.append("")
        if "|" in line and _TABLE_RULE.match(following):
            # Right under a text line a table would be read as more text.
            if out and out[-1].strip():
                out.append("")
            in_table = True
            out.append(_line(line))
            continue
        if _UNDERLINE.match(line) and out and out[-1].strip():
            out.append("")  # a divider, not a heading made of the line above
        text = _line(line)
        if text.strip() and following.strip() and not _BLOCK_START.match(following):
            text = text.rstrip() + "  "  # keep the line break
        out.append(text)

    if fence:
        out.append(_code_block(code + [fence]))
    return "\n".join(out)


def split(markdown: str) -> Optional[List[str]]:
    """Cut into parts within Telegram's limits, at blank lines outside code.

    None when a single piece is too big to be cut that way.
    """
    pieces: List[str] = []
    current: List[str] = []
    fence = ""
    folded = False
    for line in markdown.split("\n"):
        opening = _FENCE.match(line)
        if fence:
            mark = line.strip()
            if mark.startswith(fence) and not mark.strip(fence[0]):
                fence = ""
        elif opening and "`" not in opening[3]:
            fence = opening[2]
        elif line.startswith("<details>"):
            folded = True
        elif line.startswith("</details>"):
            folded = False
        elif not line.strip() and not folded:
            pieces.append("\n".join(current))
            current = []
            continue
        current.append(line)
    pieces.append("\n".join(current))

    parts = [""]
    for piece in filter(None, pieces):
        if len(piece) > _MAX_CHARS or (
            piece.count("\n") > _MAX_LINES and "```" not in piece
        ):
            return None
        joined = f"{parts[-1]}\n\n{piece}" if parts[-1] else piece
        if len(joined) > _MAX_CHARS or joined.count("\n") > _MAX_LINES:
            if parts[-1]:
                parts.append(piece)
                continue
        parts[-1] = joined
    return parts


def _html_lines(text: str) -> str:
    """Ready-made HTML lines as one paragraph, which Markdown leaves alone."""
    return f"<p>{'<br>'.join(s.strip() for s in text.splitlines() if s.strip())}</p>"


def steps(log: Sequence[Dict[str, Any]], icon: Callable[[str], str], took: str) -> str:
    """What was done on the way to the reply, folded; empty when nothing was."""
    entries = list(log)
    # The last remark is the start of the reply itself.
    if entries and entries[-1].get("kind") == "text":
        entries.pop()
    count = sum(1 for e in entries if e.get("kind") != "text")
    if not count:
        return ""
    shown = []
    for entry in entries[-_MAX_STEPS:]:
        detail = html.escape(" ".join((entry.get("detail") or "").split()))
        if entry.get("kind") == "text":
            shown.append(f"💬 <i>{detail}</i>")
        else:
            name = html.escape(entry["name"])
            code = f" <code>{detail}</code>" if detail else ""
            shown.append(f"{icon(entry['name'])} {name}{code}")
    hidden = len(entries) - len(shown)
    if hidden:
        shown.insert(0, f"… {hidden} earlier")
    plural = "step" if count == 1 else "steps"
    return _fold(f"{count} {plural} · {took}", _html_lines("\n".join(shown)))


def build(
    markdown: str,
    context: Any = None,
    claude_response: Any = None,
    steps_block: str = "",
) -> Optional[List[str]]:
    """The whole reply as rich Markdown parts, or None to use the old format."""
    try:
        parts = split(prepare(markdown)) if markdown and markdown.strip() else None
        if not parts or not parts[0]:
            return None
        title, banner = None, None
        if context is not None:
            title, banner = _around_reply(context, claude_response)
        top = [_html_lines(title), "<hr/>"] if title else []
        if steps_block:
            top.append(steps_block)
        parts[0] = "\n\n".join(top + [parts[0]])
        if banner:
            parts[-1] = f"{parts[-1]}\n\n<hr/>\n\n{banner}"
        return parts
    except Exception as exc:
        logger.warning("Rich reply not built", error=str(exc))
        return None


def _around_reply(context: Any, claude_response: Any):
    from . import session_header

    settings = context.bot_data.get("settings")
    if not getattr(settings, "session_header", True):
        return None, None
    title = session_header.build_title(context, claude_response)
    found = session_header.header_parts(context, claude_response)
    if found is None:
        return title, None
    detail, usage, workers, wakes = found
    banner = [
        _fold(detail, _html_lines(usage)) if usage else _html_lines(detail),
        # What is still going to happen stays in sight.
        *(_html_lines(text) for text in (workers, wakes) if text),
    ]
    return title, "\n\n".join(banner)


async def send(
    message: Any,
    parts: Optional[List[str]],
    old_way: Callable[[str], Awaitable[None]],
) -> bool:
    """Reply with the parts. False when nothing was sent, not even the first.

    A later part that Telegram refuses goes through `old_way` on its own.
    """
    if not parts:
        return False
    for i, part in enumerate(parts):
        request: Dict[str, Any] = {
            "chat_id": message.chat_id,
            "rich_message": {"markdown": part},
        }
        if message.message_thread_id and message.is_topic_message:
            request["message_thread_id"] = message.message_thread_id
        if i == 0:
            request["reply_parameters"] = {
                "message_id": message.message_id,
                "allow_sending_without_reply": True,
            }
        try:
            await message.get_bot().do_api_request("sendRichMessage", request)
        except Exception as exc:
            logger.warning("Rich reply refused", error=str(exc), part=i)
            if i == 0:
                return False
            await old_way(part)
    return True
