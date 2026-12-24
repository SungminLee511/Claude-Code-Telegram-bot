"""Background workers and the orchestrator switch."""

import asyncio
import io
import json
import os
from types import SimpleNamespace

import pytest

from src.claude.exceptions import ClaudeTimeoutError
from src.engines import workers


@pytest.fixture(autouse=True)
def place(tmp_path, monkeypatch):
    monkeypatch.setattr(workers, "REPO", tmp_path)
    monkeypatch.setattr(workers, "RECONNECT_WAIT_SECONDS", 0.01)
    monkeypatch.setenv("INJECT_DIR", str(tmp_path / "inject"))
    monkeypatch.delenv("TGBOT_WORKER", raising=False)


def answer(text="done it", **fields):
    base = dict(
        content=text, session_id="s1", interrupted=False, connection_lost=False
    )
    return SimpleNamespace(**{**base, "is_error": False, "limit_hit": False, **fields})


class Manager:
    """Answers in turn; an answer may be an error or something to await."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    async def execute_command(self, **kw):
        self.calls.append(kw)
        given = self.answers.pop(0)
        if callable(given):
            given = await given(kw)
        if isinstance(given, Exception):
            raise given
        return given


def make(name="w", **fields):
    folder = workers.root("b") / name
    folder.mkdir(parents=True)
    state = dict(name=name, model="sol", effort=None, cwd="/tmp", chat_id=7)
    state.update(session=None, task="do it", status="working", pid=None)
    state.update(started=workers.time.time(), **fields)
    workers.write(folder, state)
    return folder


def wakes(tmp_path):
    files = sorted((tmp_path / "inject/b").glob("*.json"))
    return [json.loads(f.read_text())["text"] for f in files]


async def run(folder, *answers):
    manager = Manager(*answers)
    worker = workers._Run("b", folder.name, manager)
    await worker.work()
    return manager, json.loads((folder / "state.json").read_text())


async def test_done_wakes_with_the_answer(tmp_path):
    folder = make()
    workers._post(folder, "the task")
    manager, state = await run(folder, answer())
    assert manager.calls[0]["prompt"] == "[worker w] the task"
    assert manager.calls[0]["model"] == "sol"
    assert state["status"] == "done" and state["session"] == "s1"
    assert (folder / "result.md").read_text() == "done it"
    (wake,) = wakes(tmp_path)
    assert wake.startswith("Worker w: done") and "done it" in wake


async def test_lost_connection_is_tried_again(tmp_path):
    folder = make()
    manager, state = await run(folder, answer("", connection_lost=True), answer())
    assert state["status"] == "done" and len(wakes(tmp_path)) == 1
    assert manager.calls[1]["session_id"] == "s1"


async def test_errors_wake_too(tmp_path):
    late = ClaudeTimeoutError("too long")
    late.session_id = "s9"
    _, state = await run(make(), late)
    assert state["status"] == "failed" and state["session"] == "s9"
    _, state = await run(make("x"), answer("limit", limit_hit=True))
    assert state["status"] == "failed" and len(wakes(tmp_path)) == 2


async def test_message_while_working(tmp_path):
    folder = make()

    async def turn(kw):
        class Client:
            async def query(self, messages):
                async for message in messages:
                    self.got = message["message"]["content"]
                    kw["steering"].observe(
                        {"type": "user", "isReplay": True, "uuid": message["uuid"]}
                    )

        client = Client()
        kw["steering"].attach(client)
        workers._post(folder, "use blue")
        for _ in range(40):
            await asyncio.sleep(0.1)
            if not list((folder / "inbox").glob("*.txt")):
                break
        return answer(client.got)

    manager, _ = await run(folder, turn)
    assert (folder / "result.md").read_text() == "use blue"
    assert len(manager.calls) == 1


async def test_message_that_came_too_late_is_the_next_turn():
    folder = make()

    async def turn(kw):
        workers._post(folder, "one more thing")
        return answer("first")

    manager, _ = await run(folder, turn, answer("second"))
    assert manager.calls[1]["prompt"] == "one more thing"
    assert (folder / "result.md").read_text() == "second"


async def test_stopped_does_not_wake(tmp_path):
    _, state = await run(make(), answer(interrupted=True))
    assert state["status"] == "stopped" and not wakes(tmp_path)


def test_dead_worker_is_reported_once(tmp_path):
    make(pid=999999999)
    assert workers.everyone("b")[0]["status"] == "died"
    workers.report_dead("b")
    workers.report_dead("b")
    assert len(wakes(tmp_path)) == 1


def test_number_of_a_worker_used_by_another_program():
    make(pid=os.getpid())
    assert workers.everyone("b")[0]["status"] == "died"


def test_start_checks(tmp_path, monkeypatch):
    launched = []
    monkeypatch.setattr(workers.subprocess, "Popen", lambda *a, **k: launched.append(k))

    def start(name, model="sol", cwd=str(tmp_path)):
        monkeypatch.setattr("sys.stdin", io.StringIO("task"))
        args = SimpleNamespace(name=name, model=model, cwd=cwd, effort=None)
        return workers.start("b", args, 7)

    for bad in ({"name": "../x"}, {"name": "a", "cwd": "/nope"}, {"name": "a", "model": "x;y"}):
        with pytest.raises(workers.WorkerError):
            start(**bad)
    for number in range(workers.MAX_AT_ONCE):
        start(f"w{number}")
    assert launched[0]["env"]["TGBOT_WORKER"] == "w0"
    with pytest.raises(workers.WorkerError, match="exists already"):
        start("w0")
    with pytest.raises(workers.WorkerError, match="busy"):
        start("more")
    assert not (workers.root("b") / "more").exists()
    assert workers.banner("b").count("sol") == workers.MAX_AT_ONCE


def test_instructions(monkeypatch):
    config = SimpleNamespace(bot_id="b", codex_cli_path="x")
    assert workers.extra_instructions(config) == ""
    workers.switch("b", True)
    assert "astra" in workers.extra_instructions(config)
    config.codex_cli_path = None
    assert "GPT: not available" in workers.extra_instructions(config)
    monkeypatch.setenv("TGBOT_WORKER", "w")
    assert "You are a worker" in workers.extra_instructions(config)
    workers.switch("b", False)
