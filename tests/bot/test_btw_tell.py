"""/btw and /tell: usable while a request is running, without stopping it."""

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest
from telegram import Chat, Message, Update, User

from src.bot.handlers import aside_chat
from src.bot.orchestrator import ActiveRequest, MessageOrchestrator
from src.bot.update_processor import StopAwareUpdateProcessor


def real_update(text):
    return Update(
        1,
        message=Message(
            1, datetime.now(), Chat(42, "private"),
            from_user=User(7, "u", False), text=text,
        ),
    )


@pytest.mark.parametrize(
    "text,jumps",
    [
        ("/btw how far?", True),
        ("/tell@my_bot skip it", True),
        ("/TELL x", True),
        ("/btw\nmultiline", True),
        ("hello", False),
        ("/new", False),
        ("say /btw", False),
        ("/btwx", False),
    ],
)
def test_only_these_commands_skip_the_queue(text, jumps):
    assert StopAwareUpdateProcessor._is_priority_callback(real_update(text)) is jumps


@pytest.mark.asyncio
async def test_they_run_while_a_request_holds_the_queue():
    processor, release, order = StopAwareUpdateProcessor(), asyncio.Event(), []

    async def work(name, wait=False):
        if wait:
            await release.wait()
        order.append(name)

    run = asyncio.create_task(
        processor.do_process_update(real_update("go"), work("run", wait=True))
    )
    await asyncio.sleep(0)
    await processor.do_process_update(real_update("/btw hi"), work("btw"))
    release.set()
    await run
    assert order == ["btw", "run"]


class Note:
    message_id = 6

    def __init__(self, text, markup=None):
        self.text, self.markup, self.edits = text, markup, []

    async def edit_text(self, text):
        self.edits.append(text)


class Msg:
    message_id = 5
    chat = SimpleNamespace(id=42)
    via_bot = reply_to_message = None

    def __init__(self, text):
        self.text, self.replies = text, []

    async def reply_text(self, text, **kwargs):
        self.replies.append(Note(text, kwargs.get("reply_markup")))
        return self.replies[-1]


def make(text):
    orch = MessageOrchestrator.__new__(MessageOrchestrator)
    orch._active_requests, orch._asides, orch.wakes = {}, set(), []
    orch.settings = SimpleNamespace(approved_directory="/w")
    orch._spawn_wake = lambda update, seconds, t: orch.wakes.append((seconds, t))
    orch._start_typing_heartbeat = lambda chat: SimpleNamespace(cancel=lambda: None)
    message = Msg(text)
    update = SimpleNamespace(
        message=message, effective_message=message,
        effective_user=SimpleNamespace(id=7),
    )
    context = SimpleNamespace(user_data={}, bot_data={})
    return orch, update, context


@pytest.mark.asyncio
async def test_tell_with_nothing_running_becomes_a_normal_message():
    orch, update, context = make("/tell do it")
    await orch.agentic_tell(update, context)
    assert orch.wakes == [(0, "do it")]


@pytest.mark.asyncio
@pytest.mark.parametrize("seen,mark", [(True, "👀"), (False, "⚠️")])
async def test_tell_reports_whether_it_was_read(seen, mark):
    orch, update, context = make("/tell line one\nline two")
    active = ActiveRequest(user_id=7)
    got = []

    async def send(text):
        got.append(text)
        future = asyncio.get_running_loop().create_future()
        future.set_result(seen)
        return future

    active.steering.send = send
    orch._active_requests[7] = active
    await orch.agentic_tell(update, context)

    assert got == ["line one\nline two"] and orch.wakes == []
    assert update.message.replies[0].edits[0].startswith(mark)


@pytest.mark.asyncio
async def test_btw_asks_about_the_running_session_and_leaves_state_alone(monkeypatch):
    from src.bot import orchestrator as mod

    monkeypatch.setattr(mod.model_command, "current_model_id", lambda c: "opus")
    monkeypatch.setattr(mod.effort_command, "current_effort", lambda c: None)
    orch, update, context = make("/btw how far?")
    context.user_data["claude_session_id"] = "old"
    active = ActiveRequest(user_id=7)
    active.steering.session_id = "running"
    orch._active_requests[7] = active
    calls = []

    async def ask_aside(**kwargs):
        calls.append(kwargs)
        return "halfway"

    context.bot_data["claude_integration"] = SimpleNamespace(ask_aside=ask_aside)
    await orch.agentic_btw(update, context)

    assert calls[0]["session_id"] == "running" and calls[0]["question"] == "how far?"
    assert "halfway" in update.message.replies[-1].text
    assert context.user_data == {"claude_session_id": "old"}
    assert orch._active_requests[7] is active and orch._asides == set()


@pytest.mark.asyncio
async def test_a_failed_btw_says_so_and_can_be_asked_again(monkeypatch):
    from src.bot import orchestrator as mod

    monkeypatch.setattr(mod.model_command, "current_model_id", lambda c: None)
    monkeypatch.setattr(mod.effort_command, "current_effort", lambda c: None)
    orch, update, context = make("/btw x")

    async def ask_aside(**kwargs):
        raise RuntimeError("boom <b>")

    context.bot_data["claude_integration"] = SimpleNamespace(ask_aside=ask_aside)
    await orch.agentic_btw(update, context)

    assert "boom" in update.message.replies[-1].text and orch._asides == set()


def reply_to(message_id, text="and now?", prompt=False):
    bot = User(9, "b", True)
    to = Message(
        message_id, datetime.now(), Chat(42, "private"), from_user=bot,
        text=aside_chat.PROMPT if prompt else "answer",
    )
    return Update(
        2,
        message=Message(
            8, datetime.now(), Chat(42, "private"),
            from_user=User(7, "u", False), text=text, reply_to_message=to,
        ),
    )


@pytest.fixture
def no_asides():
    aside_chat._asides.clear()
    yield
    aside_chat._asides.clear()


def test_only_replies_to_a_side_answer_skip_the_queue(no_asides):
    jumps = StopAwareUpdateProcessor._is_priority_callback
    aside_chat.remember(42, 6, aside_chat.Aside("s"))
    assert jumps(reply_to(6)) and not jumps(reply_to(60))
    assert not jumps(reply_to(6, "/new"))  # a command stays a command
    assert jumps(reply_to(60, prompt=True))  # forgotten: told so, not run


@pytest.mark.asyncio
async def test_a_side_chat_goes_on_with_what_was_said(monkeypatch, no_asides):
    from telegram.ext import ApplicationHandlerStop

    from src.bot import orchestrator as mod

    monkeypatch.setattr(mod.model_command, "current_model_id", lambda c: None)
    monkeypatch.setattr(mod.effort_command, "current_effort", lambda c: None)
    orch, update, context = make("/btw how far?")
    context.user_data["claude_session_id"] = "first"
    calls, answers = [], ["halfway", "nearly done"]

    async def ask_aside(**kwargs):
        calls.append(kwargs)
        return answers.pop(0)

    context.bot_data["claude_integration"] = SimpleNamespace(ask_aside=ask_aside)
    await orch.agentic_btw(update, context)
    button = update.message.replies[-1].markup.inline_keyboard[0][0]
    assert button.callback_data == aside_chat.PREFIX

    # The main chat has moved on; the side chat stays with its session.
    context.user_data["claude_session_id"] = "second"
    follow = Msg("and now?")
    follow.reply_to_message = SimpleNamespace(
        message_id=6, from_user=SimpleNamespace(is_bot=True), text="x"
    )
    update.message = update.effective_message = follow
    with pytest.raises(ApplicationHandlerStop):
        await orch._handle_typed_answer(update, context)
    asked = calls[1]["question"]
    assert calls[1]["session_id"] == "first"
    assert "how far?" in asked and "halfway" in asked and asked.endswith("and now?")
    assert follow.replies[-1].markup is not None
    assert len(aside_chat._asides[(42, 6)].said) == 2


@pytest.mark.asyncio
async def test_the_button_opens_a_reply_box_once_known(no_asides):
    toasts, message = [], Msg("answer")

    async def answer(text=None, **kwargs):
        toasts.append(text)

    update = SimpleNamespace(callback_query=SimpleNamespace(message=message, answer=answer))
    await aside_chat.reply_callback(update, None)
    assert toasts == [aside_chat.FORGOTTEN] and message.replies == []

    aside_chat.remember(42, 5, aside_chat.Aside("s", (("q", "a"),)))
    await aside_chat.reply_callback(update, None)
    assert message.replies[0].text == aside_chat.PROMPT
    assert aside_chat._asides[(42, 6)] == aside_chat._asides[(42, 5)]


@pytest.mark.asyncio
@pytest.mark.parametrize("running", [None, True, False])  # idle, read, too late
async def test_sharing_gives_the_main_chat_only_what_is_new(no_asides, running):
    orch, update, _ = make("answer")
    toasts, marks, got = [], [], []

    async def answer(text=None, **kwargs):
        toasts.append(text)

    async def edit_reply_markup(reply_markup):
        marks.append(reply_markup)

    async def send(text):
        got.append(text)
        future = asyncio.get_running_loop().create_future()
        future.set_result(running)
        return future

    if running is not None:
        orch._active_requests[7] = ActiveRequest(user_id=7)
        orch._active_requests[7].steering.send = send
    update.message.edit_reply_markup = edit_reply_markup
    update.callback_query = SimpleNamespace(message=update.message, answer=answer)
    aside = aside_chat.Aside("s", (("old q", "old a"),), shared=1)
    aside_chat.remember(42, 5, aside.then("new q", "new a"))

    await orch._share_aside(update, None)
    await orch._share_aside(update, None)  # a second tap does nothing
    texts = got + [text for _, text in orch.wakes]
    assert len(got) == (running is not None) and len(orch.wakes) == (not running)
    assert all("new a" in t and "old a" not in t for t in texts)
    assert toasts == [None, "Already shared."]
    assert len(marks) == 1 and len(marks[0].inline_keyboard[0]) == 1
