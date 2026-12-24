"""/btw and /tell: usable while a request is running, without stopping it."""

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest
from telegram import Chat, Message, Update, User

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
    def __init__(self, text):
        self.text, self.edits = text, []

    async def edit_text(self, text):
        self.edits.append(text)


class Msg:
    message_id = 5
    chat = SimpleNamespace()

    def __init__(self, text):
        self.text, self.replies = text, []

    async def reply_text(self, text, **kwargs):
        self.replies.append(Note(text))
        return self.replies[-1]


def make(text):
    orch = MessageOrchestrator.__new__(MessageOrchestrator)
    orch._active_requests, orch._asides, orch.wakes = {}, set(), []
    orch.settings = SimpleNamespace(approved_directory="/w")
    orch._spawn_wake = lambda update, seconds, t: orch.wakes.append((seconds, t))
    orch._start_typing_heartbeat = lambda chat: SimpleNamespace(cancel=lambda: None)
    update = SimpleNamespace(
        message=Msg(text), effective_user=SimpleNamespace(id=7)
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
