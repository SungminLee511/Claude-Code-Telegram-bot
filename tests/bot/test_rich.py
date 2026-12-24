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


@pytest.fixture()
def plots(tmp_path):
    for name in ("a.png", "b c.jpg", "d.svg"):
        (tmp_path / name).write_bytes(b"x")
    return tmp_path


def test_a_local_picture_gets_its_place(plots):
    pictures = rich.Pictures()
    out = rich.prepare(f"before\n![Loss <1>]({plots}/a.png)\nafter", pictures)
    assert out.split("\n") == [
        "before  ", "", '![](tg://photo?id=p0 "Loss &lt;1>")', "", "after",
    ] or '\n\n![](tg://photo?id=p0 "Loss &lt;1&gt;")\n\nafter' in out
    assert pictures.shown == {"p0": plots / "a.png"}


def test_pictures_below_each_other_share_a_row(plots):
    out = rich.prepare(f"![]({plots}/a.png)\n![x]({plots}/b c.jpg)\n\nend")
    assert out.startswith(
        '<tg-collage>\n![](tg://photo?id=p0)\n![](tg://photo?id=p1 "x")\n</tg-collage>\n'
    )


def test_pictures_in_text_and_tables_go_below(plots):
    pic = f"![cap]({plots}/a.png)"
    assert rich.prepare(f"see {pic} here") == (
        'see cap here\n\n![](tg://photo?id=p0 "cap")'
    )
    out = rich.prepare(f"| a |b|\n|---|---|\n| {pic} |2|\n| 3 |4|")
    assert out.endswith('| cap |2|\n| 3 |4|\n\n![](tg://photo?id=p0 "cap")')


def test_what_cannot_be_shown_is_said(plots):
    pictures = rich.Pictures()
    assert "not found" in rich.prepare("![x](/no/such.png)", pictures)
    assert "/etc/passwd" in rich.prepare("![x](/etc/passwd)", pictures)
    assert not pictures.data
    assert "sent as a file" in rich.prepare(f"![x]({plots}/d.svg)", pictures)
    assert pictures.files == [plots / "d.svg"]


def test_a_picture_in_code_is_code(plots):
    for text in (f"`![x]({plots}/a.png)`", f"```\n![x]({plots}/a.png)\n```"):
        assert rich.prepare(text) == text


@pytest.mark.asyncio
async def test_pictures_are_uploaded_then_cleaned_up(plots, monkeypatch):
    monkeypatch.setattr(rich, "PICTURES", plots)
    parts = rich.build(f"hi\n\n![x]({plots}/a.png)")
    message, api = make_message()
    assert await rich.send(message, parts, AsyncMock())
    request = api.await_args.args[1]
    (entry,) = request["rich_message"]["media"]
    assert entry["id"] == "p0"
    assert entry["media"]["media"] == request["p0"].attach_uri
    assert not (plots / "a.png").exists() and (plots / "d.svg").exists()


@pytest.mark.asyncio
async def test_a_refused_reply_still_delivers_its_pictures(plots):
    parts = rich.build(f"![x]({plots}/a.png)")
    message, _ = make_message(side_effect=RuntimeError("no"))
    message.reply_photo = AsyncMock()
    assert not await rich.send(message, parts, AsyncMock())
    message.reply_photo.assert_awaited_once()
    assert (plots / "a.png").exists()  # not ours to delete
