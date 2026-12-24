"""Replies as Telegram rich messages."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.utils import rich


def test_angle_brackets_and_dollars_survive():
    out = rich.prepare("put <path> & pay $4/$20, `a<b>$x`")
    assert out == r"put &lt;path> &amp; pay \$4/\$20, `a<b>$x`"


def test_formulas_are_left_alone():
    assert rich.prepare(r"so $x^2$ and $$a_b < c$$") == r"so $x^2$ and $$a_b < c$$"
    assert rich.prepare("$$\nE = mc^2 < 3\n$$") == "$$\nE = mc^2 < 3\n$$"


def test_line_breaks_are_kept_in_prose_only():
    assert rich.prepare("one\ntwo\n- a\n- b\n\nthree") == "one  \ntwo\n- a\n- b\n\nthree"


def test_a_table_gets_room_around_it():
    out = rich.prepare("text\n| a | b |\n|---|---|\n| 1 | <2> |\nafter")
    assert out.split("\n") == [
        "text  ", "", "| a | b |", "|---|---|", "| 1 | &lt;2> |", "", "after",
    ] or out.split("\n") == [
        "text", "", "| a | b |", "|---|---|", "| 1 | &lt;2> |", "", "after",
    ]


def test_a_divider_does_not_turn_text_into_a_heading():
    assert rich.prepare("text\n---").split("\n")[-2:] == ["", "---"]


def test_images_become_links():
    """Telegram would fetch the address by itself."""
    assert rich.prepare("![x](https://a.io/b.png)") == "[x](https://a.io/b.png)"


def test_code_is_untouched_and_long_code_is_folded():
    short = "```py\nif a < b: $x\n\n# c\n```"
    assert rich.prepare(short) == short
    out = rich.prepare("```py\n" + "x\n" * 50 + "```")
    assert "<summary>py · 50 lines</summary>" in out
    assert out.count("```") == 2


def test_an_unclosed_block_is_closed():
    assert rich.prepare("```\nx").endswith("```")


def test_long_replies_are_cut_outside_code_and_folds():
    code = rich.prepare("```\n" + ("y" * 50 + "\n\n") * 200 + "```")
    parts = rich.split("\n\n".join(["word " * 1000] * 4 + [code]))
    assert len(parts) == 2
    for part in parts:
        assert part.count("```") % 2 == 0
        assert part.count("<details>") == part.count("</details>")
    assert rich.split("z" * 40000) is None


def test_steps_are_counted_escaped_and_folded():
    log = [
        {"kind": "text", "detail": "Look <first>"},
        {"kind": "tool", "name": "Bash", "detail": "ls *_a* > b"},
        {"kind": "tool", "name": "Read", "detail": ""},
        {"kind": "text", "detail": "The answer"},
    ]
    out = rich.steps(log, lambda name: "🔧", "12s")
    assert "2 steps · 12s" in out
    assert "&lt;first&gt;" in out and "ls *_a* &gt; b" in out
    assert "The answer" not in out
    assert rich.steps(log[:1], lambda name: "", "1s") == ""


def test_banner_folds_the_limits_and_keeps_wakes_in_sight(monkeypatch):
    from src.bot.utils import session_header as sh

    monkeypatch.setattr(sh, "build_title", lambda *a: "✅ <b>T</b>")
    monkeypatch.setattr(
        sh, "header_parts", lambda *a: ("opus · mac", "5h 8%\nweek 2%", "", "⏰ 1 wake")
    )
    context = SimpleNamespace(bot_data={"settings": None})
    (out,) = rich.build("hello", context)
    assert out.startswith("<p>✅ <b>T</b></p>\n\n<hr/>\n\nhello")
    assert "<summary>opus · mac</summary>\n\n<p>5h 8%<br>week 2%</p>" in out
    assert out.endswith("</details>\n\n<p>⏰ 1 wake</p>")


def make_message(**kwargs):
    bot = MagicMock()
    bot.do_api_request = AsyncMock(**kwargs)
    message = SimpleNamespace(
        chat_id=1, message_id=7, message_thread_id=None, is_topic_message=False,
        get_bot=lambda: bot,
    )
    return message, bot.do_api_request


@pytest.mark.asyncio
async def test_only_the_first_part_answers_the_question():
    message, api = make_message()
    assert await rich.send(message, ["a", "b"], AsyncMock())
    first, second = (call.args[1] for call in api.await_args_list)
    assert first["reply_parameters"]["message_id"] == 7
    assert "reply_parameters" not in second


@pytest.mark.asyncio
async def test_refusal_leaves_the_old_format_to_the_caller():
    message, _ = make_message(side_effect=RuntimeError("no"))
    old_way = AsyncMock()
    assert not await rich.send(message, ["a", "b"], old_way)
    old_way.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_refused_later_part_is_sent_the_old_way():
    message, _ = make_message(side_effect=[None, RuntimeError("no")])
    old_way = AsyncMock()
    assert await rich.send(message, ["a", "b"], old_way)
    old_way.assert_awaited_once_with("b")
