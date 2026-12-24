"""Messages and wakes must survive a lost internet connection."""

import asyncio
import json

import httpx
import pytest
from telegram import Bot
from telegram.error import BadRequest, NetworkError, TimedOut

from src.bot import patient_request
from src.bot.inject_watcher import inject_watcher_loop
from src.bot.patient_request import MAX_UNSURE, PatientRequest

OK = {
    "ok": True,
    "result": {"message_id": 7, "date": 0, "chat": {"id": 1, "type": "private"}},
}


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(patient_request, "FIRST_DELAY", 0.001)
    monkeypatch.setattr(patient_request, "MAX_DELAY", 0.002)


def _bot(outcomes):
    """A real Bot whose network does `outcomes` in turn, then works."""
    calls = []

    def handler(request):
        calls.append(request)
        out = outcomes.pop(0) if outcomes else 200
        if isinstance(out, type):
            raise out("down", request=request)
        if out == 200:
            return httpx.Response(200, json=OK)
        return httpx.Response(out, json={"ok": False, "description": "no"})

    request = PatientRequest()
    request._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Bot("1:x", request=request), calls


@pytest.mark.asyncio
async def test_message_is_held_until_the_connection_returns():
    bot, calls = _bot([httpx.ReadError] + [httpx.ConnectError] * 40)
    message = await bot.send_message(1, "answer")
    assert message.message_id == 7
    assert len(calls) == 42
    assert b"answer" in calls[-1].content


@pytest.mark.asyncio
async def test_file_is_sent_whole_after_a_retry():
    bot, calls = _bot([httpx.ConnectError])
    await bot.send_document(1, b"file-body", filename="a.txt")
    assert b"file-body" in calls[-1].read()


@pytest.mark.asyncio
async def test_unsure_failures_end():
    bot, calls = _bot([httpx.WriteTimeout] * 50)
    with pytest.raises(TimedOut):
        await bot.send_message(1, "x")
    assert len(calls) == MAX_UNSURE


@pytest.mark.asyncio
async def test_edits_and_refusals_are_not_held():
    bot, calls = _bot([httpx.ConnectError])
    with pytest.raises(NetworkError):
        await bot.edit_message_text("x", 1, 7)
    assert len(calls) == 1
    bot, calls = _bot([400])
    with pytest.raises(BadRequest):
        await bot.send_message(1, "x")
    assert len(calls) == 1


class _App:
    def __init__(self, errors):
        self.bot = self
        self.errors = errors
        self.update_queue: asyncio.Queue = asyncio.Queue()

    async def send_message(self, chat_id, text):
        if self.errors:
            raise self.errors.pop(0)
        return type("M", (), {"message_id": 5})()


async def _watch(app, spool):
    stop = asyncio.Event()
    task = asyncio.create_task(
        inject_watcher_loop(
            app, spool_dir=spool, legacy_path=None, poll_seconds=0.01, stop_event=stop
        )
    )
    await asyncio.sleep(0.15)
    stop.set()
    await task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error,fired", [(NetworkError("down"), 1), (BadRequest("no chat"), 0)]
)
async def test_wake_stays_pending_only_while_offline(tmp_path, error, fired):
    (tmp_path / "1.json").write_text(json.dumps({"chat_id": 1, "text": "go on"}))
    app = _App([error])
    await _watch(app, tmp_path)
    assert app.update_queue.qsize() == fired
    assert not (tmp_path / "1.json").exists()


@pytest.mark.asyncio
async def test_wake_held_when_the_bot_dies_is_still_there(tmp_path):
    path = tmp_path / "1.json"
    path.write_text(json.dumps({"chat_id": 1, "text": "go on"}))
    app = _App([])

    async def forever(chat_id, text):
        await asyncio.sleep(60)

    app.send_message = forever
    task = asyncio.create_task(
        inject_watcher_loop(app, spool_dir=tmp_path, legacy_path=None)
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert path.exists()


@pytest.mark.asyncio
async def test_broken_wake_does_not_block_the_next(tmp_path):
    (tmp_path / "1.json").write_text(json.dumps({"chat_id": "abc", "text": "x"}))
    (tmp_path / "2.json").write_text(json.dumps({"chat_id": 1, "text": "go on"}))
    app = _App([])
    await _watch(app, tmp_path)
    assert app.update_queue.qsize() == 1
    assert not list(tmp_path.glob("*.json"))
