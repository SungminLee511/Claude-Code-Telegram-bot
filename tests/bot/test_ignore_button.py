"""The Ignore button under a notification's report."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Update

from src.bot.handlers import ignore_button as ib
from src.bot.inject_watcher import _build_synthetic_update_payload
from src.bot.utils import rich


def wake(fresh):
    data = _build_synthetic_update_payload(1, "Slack tag", message_id=5, fresh=fresh)
    return Update.de_json(data, None)


def person():
    return SimpleNamespace(message=SimpleNamespace(via_bot=None, chat_id=1))


@pytest.fixture
def context(tmp_path):
    for name in ("s1", "s2"):
        (tmp_path / "p" / name).mkdir(parents=True)
        (tmp_path / f"p/{name}.jsonl").write_text("{}")
    index = SimpleNamespace(
        projects_dir=tmp_path, chats_dir=None, refresh=lambda: []
    )
    integration = SimpleNamespace(
        get_session_info=AsyncMock(return_value={"messages": 1}),
        session_manager=SimpleNamespace(erase_session=AsyncMock()),
    )
    return SimpleNamespace(
        user_data={"claude_session_id": "old"},
        bot=AsyncMock(),
        bot_data={"claude_integration": integration, "_session_index": index},
        files=lambda: sorted(p.name for p in (tmp_path / "p").iterdir()),
    )


def press(session_id):
    query = SimpleNamespace(
        data=ib.PREFIX + session_id,
        from_user=SimpleNamespace(id=1),
        message=SimpleNamespace(message_id=9, chat=SimpleNamespace(id=1)),
        answer=AsyncMock(),
    )
    return SimpleNamespace(callback_query=query)


async def notify(context, session_id, message_id=9):
    assert ib.on_message(wake(True), context)
    assert context.user_data["claude_session_id"] is None
    assert ib.keyboard(context, session_id, True)
    context.user_data.update(claude_session_id=session_id, force_new_session=False)
    await ib.shown(context, 1, session_id, message_id)


def test_only_a_marked_wake_starts_a_session(context):
    assert not ib.on_message(wake(False), context)
    assert context.user_data == {"claude_session_id": "old"}
    assert ib.keyboard(context, "old", False) is None


@pytest.mark.asyncio
async def test_a_press_deletes_that_session_and_starts_a_new_one(context):
    await notify(context, "s1")
    await ib.ignore_callback(press("s1"), context)
    assert context.files() == ["s2", "s2.jsonl"]
    assert context.user_data["claude_session_id"] is None
    assert context.user_data["force_new_session"] is True


@pytest.mark.asyncio
async def test_ignoring_an_older_one_leaves_the_open_session(context):
    await notify(context, "s1", 8)
    await notify(context, "s2", 9)
    await ib.ignore_callback(press("s1"), context)
    assert context.files() == ["s2", "s2.jsonl"]
    assert context.user_data["claude_session_id"] == "s2"
    assert not context.user_data["force_new_session"]


@pytest.mark.asyncio
async def test_a_session_somebody_wrote_in_is_kept(context):
    await notify(context, "s1")
    await ib.answered(person(), context)
    ib.on_message(person(), context)
    context.bot.edit_message_reply_markup.assert_awaited_once()
    assert ib.keyboard(context, "s1", False) is None
    info = context.bot_data["claude_integration"].get_session_info
    info.return_value = {"messages": 2}
    await ib.ignore_callback(press("s1"), context)
    assert len(context.files()) == 4


@pytest.mark.asyncio
async def test_it_works_after_a_restart(context):
    context.user_data.clear()
    await ib.ignore_callback(press("s1"), context)
    assert context.files() == ["s2", "s2.jsonl"]
    assert context.user_data["force_new_session"] is True


@pytest.mark.asyncio
async def test_a_wake_of_its_own_moves_the_button_but_another_session_gets_none(
    context,
):
    await notify(context, "s1", 8)
    ib.on_message(wake(False), context)
    assert ib.keyboard(context, "s1", False)
    await ib.shown(context, 1, "s1", 9)
    assert context.bot.edit_message_reply_markup.await_args.kwargs["message_id"] == 8
    assert ib.keyboard(context, "picked", False) is None


@pytest.mark.asyncio
async def test_the_button_is_under_the_last_part():
    api = AsyncMock(return_value={"message_id": 33})
    message = SimpleNamespace(
        chat_id=1, message_id=7, message_thread_id=None, is_topic_message=False,
        get_bot=lambda: SimpleNamespace(do_api_request=api),
    )
    ids = []
    assert await rich.send(message, ["a", "b"], AsyncMock(), "kb", ids.append)
    first, second = (call.args[1] for call in api.await_args_list)
    assert "reply_markup" not in first and second["reply_markup"] == "kb"
    assert ids == [33]
