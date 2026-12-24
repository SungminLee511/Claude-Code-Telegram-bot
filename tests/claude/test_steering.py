"""/tell messages: handed to a running request, and known to be seen or not."""

import asyncio
from types import SimpleNamespace

import pytest

from src.claude import sdk_integration as sdk_mod
from src.claude import steering as steering_mod
from src.claude.steering import Steering


class Client:
    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    async def query(self, stream):
        if self.fail:
            raise RuntimeError("pipe closed")
        async for message in stream:
            self.sent.append(message)


def echo(message):
    return {"type": "user", "isReplay": True, "uuid": message["uuid"]}


@pytest.mark.asyncio
async def test_a_message_counts_as_seen_only_once_it_is_echoed():
    s, client = Steering(), Client()
    s.attach(client)

    seen = await s.send("skip AH2")

    assert client.sent[0]["message"]["content"] == "skip AH2"
    assert s.waiting and not seen.done()
    assert s.observe(echo(client.sent[0])) is True
    assert not s.waiting and await seen is True


@pytest.mark.asyncio
async def test_a_message_the_run_never_reached_is_reported_unseen():
    s = Steering()
    s.attach(Client())
    seen = await s.send("hello")

    s.detach()

    assert await seen is False and not s.waiting


@pytest.mark.asyncio
async def test_nothing_to_send_to_or_a_broken_pipe_gives_none(monkeypatch):
    monkeypatch.setattr(steering_mod, "CONNECT_WAIT_SECONDS", 0.01)
    assert await Steering().send("x") is None

    s = Steering()
    s.attach(Client(fail=True))
    assert await s.send("x") is None and not s.waiting


@pytest.mark.asyncio
async def test_a_message_waits_for_a_run_that_is_still_starting():
    s, client = Steering(), Client()
    task = asyncio.create_task(s.send("early"))
    await asyncio.sleep(0)
    s.attach(client)
    await task
    assert len(client.sent) == 1


def test_ordinary_messages_are_not_skipped_but_give_the_session_id():
    s = Steering()
    assert s.observe({"type": "user", "session_id": "abc"}) is False
    assert s.session_id == "abc"


# --- the run loop ---


def result(text):
    return {
        "type": "result", "subtype": "success", "duration_ms": 1,
        "duration_api_ms": 1, "is_error": False, "num_turns": 1,
        "session_id": "sid", "total_cost_usd": 0.1, "result": text,
    }


def manager(monkeypatch, tmp_path, script):
    class FakeClient(Client):
        options = None

        def __init__(self, options):
            super().__init__()
            FakeClient.options = options
            self._query = SimpleNamespace(receive_messages=lambda: script(self))

        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def query(self, prompt):
            if not isinstance(prompt, str):
                await super().query(prompt)

    monkeypatch.setattr(sdk_mod, "ClaudeSDKClient", FakeClient)
    config = SimpleNamespace(
        disable_tool_validation=True, claude_max_turns=5, claude_model="opus",
        claude_effort=None, claude_max_buffer_mb=1, claude_cli_path=None,
        claude_max_cost_per_request=1.0, sandbox_enabled=False,
        sandbox_excluded_commands=[], enable_mcp=False, mcp_config_path=None,
        approved_directory=tmp_path, claude_timeout_seconds=5,
        claude_retry_max_attempts=1, claude_md_filename="none.md",
    )
    m = sdk_mod.ClaudeSDKManager.__new__(sdk_mod.ClaudeSDKManager)
    m.config, m.security_validator = config, None
    return m, FakeClient


@pytest.mark.asyncio
async def test_a_message_that_lands_at_the_end_still_gets_its_answer(
    monkeypatch, tmp_path
):
    s = Steering()

    async def script(client):
        await s.send("also this")
        yield result("first")
        yield echo(client.sent[0])
        yield result("second")
        raise AssertionError("must stop after the last result")

    m, fake = manager(monkeypatch, tmp_path, script)
    response = await m.execute_command("hi", tmp_path, steering=s)

    assert response.content == "first\n\nsecond"
    assert "replay-user-messages" in fake.options.extra_args


@pytest.mark.asyncio
async def test_a_late_message_nobody_picks_up_does_not_hang_the_run(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(sdk_mod, "LATE_MESSAGE_WAIT_SECONDS", 0.05)
    s, box = Steering(), []

    async def script(client):
        box.append(await s.send("too late"))
        yield result("done")
        await asyncio.sleep(60)

    m, _ = manager(monkeypatch, tmp_path, script)
    response = await asyncio.wait_for(
        m.execute_command("hi", tmp_path, steering=s), 3
    )

    assert response.content == "done"
    assert await box[0] is False


@pytest.mark.asyncio
async def test_side_questions_may_only_read():
    async def verdict(tool):
        return await sdk_mod._deny_unless_read_only({"tool_name": tool}, None, None)

    assert await verdict("Read") == {}
    for tool in ("Bash", "Write", "Edit", "Agent", "mcp__x__y"):
        out = (await verdict(tool))["hookSpecificOutput"]
        assert out["permissionDecision"] == "deny"
