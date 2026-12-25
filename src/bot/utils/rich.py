"""Replies as Telegram rich messages: real headings, tables, fold-outs.

Telegram reads the model's Markdown itself (Bot API `sendRichMessage`), so this
module only irons out where its reading differs from what the model meant, and
puts the session's name and the banner around the reply. The message shown while
a reply is made is one too, with the tools folded.

A picture on this machine, written as `![caption](/abs/path.png)`, is uploaded
and shown at that spot; pictures on lines right below each other share a row.

The library has no method for it yet, hence the direct API call. Whatever goes
wrong, the caller still holds the reply in the old format and sends that.
"""

from __future__ import annotations

import html
import re
import warnings
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence
from urllib.parse import unquote

import structlog
from telegram import InputFile
from telegram.error import BadRequest
from telegram.warnings import PTBUserWarning

from .outbox import REPO_ROOT

logger = structlog.get_logger()

# The library's own method for it cannot edit into a rich message.
warnings.filterwarnings("ignore", ".*editMessageText.*", PTBUserWarning)

# Telegram allows 32768 characters and 500 blocks; the name and the banner
# need some of both.
_MAX_CHARS = 26000
_MAX_LINES = 380
_FOLD_CODE_OVER = 30
# The working message: folded tools, and what was said.
_MAX_TOOL_CHARS = 9000
_MAX_SAID_CHARS = 18000
_MAX_SAID_LINES = 300
_MAX_PICTURES = 50  # per message
_MAX_PHOTO_BYTES = 10 * 1024 * 1024
_PHOTOS = {".png", ".jpg", ".jpeg", ".webp"}
_OTHER_PICTURES = {".gif", ".bmp", ".svg", ".tif", ".tiff", ".heic"}
# Pictures made only for a reply; removed once they have been sent.
PICTURES = REPO_ROOT / "pictures"

_FENCE = re.compile(r"^(\s*)(`{3,}|~{3,})(.*)$")
_CODE_SPAN = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)+\|?\s*$")
_UNDERLINE = re.compile(r"^\s{0,3}(-{2,}|={2,})\s*$")
_BLOCK_START = re.compile(r"^\s*([-*+]\s|\d+[.)]\s|#{1,6}\s|>|\||```|~~~)")
_AUTOLINK = re.compile(r"<(https?://[^\s<>]+)>")
_IMAGE = re.compile(
    r"!\[([^\]\n]*)\]\(\s*(<[^>\n]+>|[^)\n\"]+?)(?:\s+\"[^\"\n]*\")?\s*\)"
)
_PICTURE_LINE = "![](tg://photo?id="
_PICTURE_ROW = re.compile(r"(?:^!\[\]\(tg://photo\?id=[^\n]*(?:\n|\Z)){2,}", re.M)
# $x^2$ is a formula; $4/$20 and $HOME are not.
_FORMULA = re.compile(r"\$\$?(?=\S)[^$\n]*[\\^_=][^$\n]*(?<=\S)\$\$?(?!\w)")


class Pictures:
    """The local pictures of one reply, read when the reply is put together."""

    def __init__(self) -> None:
        self.shown: Dict[str, Path] = {}
        self.files: List[Path] = []  # pictures Telegram cannot show as a photo
        self.data: Dict[Path, bytes] = {}
        self._waiting: List[str] = []

    def take(self, match: re.Match) -> str:
        """Set a picture aside; returns what stays in its place in the text."""
        caption, target = match[1].strip(), match[2].strip("<> ")
        if re.match(r"https?://", target):
            # A link: Telegram would fetch the address by itself.
            return f"[{caption or target}]({target})"
        path = Path(unquote(target.removeprefix("file://"))).expanduser()
        if not path.is_file():
            path = Path(target).expanduser()
        kind = path.suffix.lower()
        if not path.is_absolute() or kind not in _PHOTOS | _OTHER_PICTURES:
            return f"{caption} ({target})".strip()
        try:
            self.data[path] = path.read_bytes()
        except OSError:
            return f"{caption} (picture not found: {target})".strip()
        if (
            kind not in _PHOTOS
            or len(self.data[path]) > _MAX_PHOTO_BYTES
            or len(self.shown) >= _MAX_PICTURES
        ):
            self.files.append(path)
            return f"{caption or path.name} (sent as a file)"
        name = f"p{len(self.shown)}"
        self.shown[name] = path
        title = html.escape(caption.replace('"', "”"), quote=False)
        self._waiting.append(
            f'{_PICTURE_LINE}{name} "{title}")' if title else f"{_PICTURE_LINE}{name})"
        )
        alone = not _IMAGE.sub("", match.string).strip()
        return "" if alone else caption

    def place(self, out: List[str]) -> None:
        """Put the pictures set aside below what has been written so far."""
        if not self._waiting:
            return
        if out and out[-1].strip() and not out[-1].startswith(_PICTURE_LINE):
            out.append("")
        out += self._waiting
        self._waiting = []


class Parts(List[str]):
    """The messages of a reply, with the pictures they show."""

    pictures: Pictures


def _plain(text: str) -> str:
    """One stretch of prose, outside code and formulas."""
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


def prepare(markdown: str, pictures: Optional[Pictures] = None) -> str:
    """The model's Markdown, in the form Telegram reads the same way."""
    pictures = pictures or Pictures()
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
        written = _around(_CODE_SPAN, line, lambda t: _IMAGE.sub(pictures.take, t))
        if line.strip() and not written.strip():
            if not in_table:
                pictures.place(out)
                continue
        line = written
        if out and out[-1].startswith(_PICTURE_LINE) and line.strip():
            out.append("")
        if in_table:
            if "|" in line:
                out.append(line if _TABLE_RULE.match(line) else _line(line))
                continue
            in_table = False
            pictures.place(out)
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
        pictures.place(out)

    if fence:
        out.append(_code_block(code + [fence]))
    pictures.place(out)
    return _PICTURE_ROW.sub(
        lambda m: f"<tg-collage>\n{m[0].rstrip()}\n</tg-collage>\n", "\n".join(out)
    )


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
    lines = []
    for line in text.splitlines():
        if line.strip():
            indent = len(line) - len(line.lstrip())  # plain spaces would vanish
            lines.append("\u00a0" * indent + line.strip())
    return f"<p>{'<br>'.join(lines)}</p>"


def progress(
    first: str, log: Sequence[Dict[str, Any]], icon: Callable[[str], str]
) -> str:
    """The message shown while a reply is made: what was said, tools folded.

    Everything, up to Telegram's limits; past them the oldest is left out.
    """
    tools, said = [], []
    for entry in log:
        if entry.get("kind") == "text":
            said.append(_said(entry.get("detail") or ""))
            continue
        detail = html.escape(" ".join((entry.get("detail") or "").split()))
        code = f" <code>{detail}</code>" if detail else ""
        tools.append(f"{icon(entry['name'])} {html.escape(entry['name'])}{code}")
    blocks = [_html_lines(html.escape(first))]
    if tools:
        shown = _newest(tools, _MAX_TOOL_CHARS, len(tools))
        if len(shown) < len(tools):
            shown.insert(0, f"… {len(tools) - len(shown)} earlier")
        plural = "tool" if len(tools) == 1 else "tools"
        blocks.append(_fold(f"🔧 {len(tools)} {plural}", _html_lines("\n".join(shown))))
    shown = _newest(said, _MAX_SAID_CHARS, _MAX_SAID_LINES)
    if len(shown) < len(said):
        blocks.append(f"… {len(said) - len(shown)} earlier")
    return "\n\n".join(blocks + shown)


def _said(text: str) -> str:
    """One remark, whole, as Telegram Markdown. Pictures wait for the reply."""
    text = _IMAGE.sub(lambda m: m[1] or "picture", text.strip())
    if len(text) > _MAX_SAID_CHARS // 2:  # an answer rather than a remark
        cut = html.escape(text[: _MAX_SAID_CHARS // 2])
        return _html_lines(f"💬 {cut} …")
    lines = text.split("\n")
    block = _BLOCK_START.match(text) or (len(lines) > 1 and _TABLE_RULE.match(lines[1]))
    return prepare(f"💬\n\n{text}" if block else f"💬 {text}")


def _newest(items: List[str], chars: int, lines: int) -> List[str]:
    """The last items that fit."""
    kept: List[str] = []
    for item in reversed(items):
        chars -= len(item) + 5
        lines -= item.count("\n") + 1
        if kept and (chars < 0 or lines < 0):
            break
        kept.insert(0, item)
    return kept


async def edit(message: Any, markdown: str, markup: Any = None) -> bool:
    """Replace a message by a rich one. False when Telegram refuses it."""
    request: Dict[str, Any] = {
        "chat_id": message.chat_id,
        "message_id": message.message_id,
        "rich_message": {"markdown": markdown},
    }
    if markup:
        request["reply_markup"] = markup
    try:
        await message.get_bot().do_api_request("editMessageText", request)
    except BadRequest as exc:
        if "not modified" in str(exc).lower():
            return True
        logger.debug("Rich progress refused", error=str(exc))
        return False
    return True


def build(
    markdown: str,
    context: Any = None,
    claude_response: Any = None,
) -> Optional[Parts]:
    """The whole reply as rich Markdown parts, or None to use the old format."""
    try:
        if not markdown or not markdown.strip():
            return None
        pictures = Pictures()
        parts = Parts(split(prepare(markdown, pictures)) or [])
        parts.pictures = pictures
        if not parts or not parts[0]:
            return None
        title, banner = None, None
        if context is not None:
            title, banner = _around_reply(context, claude_response)
        top = [_html_lines(title), "<hr/>"] if title else []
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
    top = "\n".join(text for text in (detail, usage) if text)
    banner = [_html_lines(text) for text in (top, workers, wakes) if text]
    return title, "\n\n".join(banner)


async def _send_apart(message: Any, pictures: Pictures, paths: List[Path]) -> None:
    """Pictures as messages of their own, as photos where that works."""
    for path in paths:
        try:
            if path in pictures.files:
                raise ValueError("not a photo")
            await message.reply_photo(pictures.data[path], filename=path.name)
        except Exception:
            try:
                await message.reply_document(pictures.data[path], filename=path.name)
            except Exception as exc:
                logger.warning("Picture not sent", path=str(path), error=str(exc))


def _clean_up(pictures: Pictures) -> None:
    for path in pictures.data:
        if path.resolve().parent == PICTURES.resolve():
            path.unlink(missing_ok=True)


async def send(
    message: Any,
    parts: Optional[List[str]],
    old_way: Callable[[str], Awaitable[None]],
    markup: Any = None,
    on_last: Optional[Callable[[int], None]] = None,
) -> bool:
    """Reply with the parts. False when none was sent, not even the first.

    A later part that Telegram refuses goes through `old_way` on its own.
    Pictures of a refused part are sent apart, so they arrive either way.
    Buttons (`markup`) go under the last part; `on_last` gets its message id.
    """
    if not parts:
        return False
    pictures = getattr(parts, "pictures", None) or Pictures()
    try:
        await _send_apart(message, pictures, pictures.files)
        for i, part in enumerate(parts):
            shown = {
                name: path
                for name, path in pictures.shown.items()
                if re.search(rf"{re.escape(_PICTURE_LINE)}{name}\b", part)
            }
            try:
                last = markup if i == len(parts) - 1 else None
                sent = await _send_part(message, part, i == 0, shown, pictures, last)
                if last and on_last:
                    on_last(int(sent["message_id"]))
            except Exception as exc:
                logger.warning("Rich reply refused", error=str(exc), part=i)
                if i == 0:
                    await _send_apart(message, pictures, list(pictures.shown.values()))
                    return False
                await _send_apart(message, pictures, list(shown.values()))
                await old_way(part)
        return True
    finally:
        _clean_up(pictures)


async def _send_part(
    message: Any,
    part: str,
    first: bool,
    shown: Dict[str, Path],
    pictures: Pictures,
    markup: Any = None,
) -> Any:
    rich_message: Dict[str, Any] = {"markdown": part}
    request: Dict[str, Any] = {"chat_id": message.chat_id, "rich_message": rich_message}
    if message.message_thread_id and message.is_topic_message:
        request["message_thread_id"] = message.message_thread_id
    if first:
        request["reply_parameters"] = {
            "message_id": message.message_id,
            "allow_sending_without_reply": True,
        }
    if markup:
        request["reply_markup"] = markup
    timeouts: Dict[str, float] = {}
    if shown:
        rich_message["media"] = media = []
        for name, path in shown.items():
            # Sent along as a field of its own, which the media entry points to.
            upload = InputFile(pictures.data[path], filename=path.name, attach=True)
            request[name] = upload
            media.append(
                {"id": name, "media": {"type": "photo", "media": upload.attach_uri}}
            )
        timeouts = {"read_timeout": 120, "write_timeout": 120}
    return await message.get_bot().do_api_request(
        "sendRichMessage", request, **timeouts
    )
