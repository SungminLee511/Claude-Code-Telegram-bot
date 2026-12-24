"""GPT beside Claude: the Codex program, switching, handover, menu, banner."""

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.bot.handlers import model_command
from src.bot.utils import models, usage_limits
from src.claude import sdk_integration
from src.claude.exceptions import ClaudeTimeoutError
from src.claude.sdk_integration import ClaudeResponse, ClaudeSDKManager
from src.claude.session_index import SessionIndex
from src.claude.steering import Steering
from src.engines import setup
from src.engines.codex import CodexManager, hide_secrets, is_codex_model
from src.engines.router import EngineRouter, handover

FAKE = Path(__file__).with_name("fake_codex.py")
TOKEN = "ghp_" + "a1B2" * 9


class FakeClaude:
    def __init__(self):
        self.calls, self.asides = [], []
        self.something_else = "passed through"

    async def execute_command(self, **kw):
        self.calls.append(kw)
        native = kw["session_id"] or "claude-session-1"
        return ClaudeResponse(
            content="from claude", session_id=native, cost=0, duration_ms=1, num_turns=1
        )

    async def ask_aside(self, **kw):
        self.asides.append(kw)
        return "aside"


@pytest.fixture
def codex(tmp_path):
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"tokens": {"access_token": "T", "account_id": "A"}}))
    return CodexManager(FAKE, tmp_path / "home", auth, 20, lambda cwd: "RULES")


@pytest.fixture
async def router(codex, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    found = EngineRouter(FakeClaude(), codex, tmp_path / "data", "b")
    yield found
    await asyncio.gather(*found._tasks)  # the limits, asked in the background


def sent(codex, method):
    lines = (codex.home / "calls.jsonl").read_text().splitlines()
    return [m["params"] for m in map(json.loads, lines) if m.get("method") == method]


async def run(manager, prompt, tmp_path, session=None, **kw):
    return await manager.execute_command(
        prompt=prompt,
        working_directory=tmp_path,
        session_id=session,
        continue_session=bool(session),
        **kw,
    )


# --- the Codex program ---


async def test_turn(codex, tmp_path):
    seen = []
    answer = await run(codex, "hi", tmp_path, stream_callback=seen.append)
    assert answer.content == "answer" and not answer.is_error
    assert answer.tools_used[0]["input"] == {"command": "ls"}
    assert answer.context_tokens == 77
    assert answer.model_id == "gpt-6.10-astra"  # 6.10 is newer than 6.3
    assert [u.content for u in seen if u.type == "stream_delta"] == ["he"]
    started = sent(codex, "thread/start")[0]
    assert started["developerInstructions"] == "RULES"
    assert started["sandbox"] == "danger-full-access"


async def test_image_is_handed_over_as_a_file(codex, tmp_path):
    image = {"data": base64.b64encode(b"x").decode(), "media_type": "image/png"}
    await run(codex, "hi", tmp_path, images=[image])
    given = sent(codex, "turn/start")[0]["input"][1]
    assert given["type"] == "localImage" and given["path"].endswith("0.png")


async def test_limit_and_lost_connection(codex, tmp_path):
    full = await run(codex, "limit", tmp_path)
    assert full.limit_hit and full.limit_resets_at == 4000000000 and full.session_id
    down = await run(codex, "netdown", tmp_path)
    assert down.connection_lost and not down.limit_hit


async def test_crash_and_missing_login_are_answers(codex, tmp_path):
    assert (await run(codex, "die", tmp_path)).is_error
    codex.shared_auth.unlink()
    answer = await run(codex, "hi", tmp_path)
    assert answer.is_error and "Sign in" in answer.content


async def test_stop(codex, tmp_path):
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.8, stop.set)
    answer = await run(codex, "hang", tmp_path, interrupt_event=stop)
    assert answer.interrupted and answer.session_id


async def test_timeout_keeps_the_session(codex, tmp_path):
    codex.timeout_seconds = 0.8
    with pytest.raises(ClaudeTimeoutError) as caught:
        await run(codex, "hang", tmp_path)
    assert caught.value.session_id


async def test_question_to_the_user(codex, tmp_path):
    async def ask(data):
        return f"{data['questions'][0]['question']} → Blue"

    assert (await run(codex, "choose", tmp_path, ask_user=ask)).content == "Blue"
    assert "best judgement" in (await run(codex, "choose", tmp_path)).content


async def test_tell(codex, tmp_path):
    steering = Steering()
    task = asyncio.ensure_future(run(codex, "hang", tmp_path, steering=steering))
    seen = await steering.send("also this")
    assert (await task).content.startswith("steered: ")
    assert await seen is True


async def test_nothing_is_written_to_the_apps_login(codex, tmp_path):
    before = codex.shared_auth.read_bytes()
    await run(codex, "hi", tmp_path)
    assert codex.shared_auth.read_bytes() == before
    config = (codex.home / "config.toml").read_text()
    assert "[analytics]\nenabled = false" in config
    assert "[feedback]\nenabled = false" in config


# --- switching ---


async def test_claude_alone_is_untouched(router, tmp_path):
    await run(router, "a", tmp_path, model="opus")
    await run(router, "b", tmp_path, "claude-session-1", model="opus")
    assert [c["prompt"] for c in router.claude.calls] == ["a", "b"]
    assert not router.links.path.exists() and not router.log.folder.exists()
    assert router.something_else == "passed through"


async def test_there_and_back(router, codex, tmp_path):
    project = tmp_path / "claude/projects/p"
    project.mkdir(parents=True)
    records = [
        {"type": "user", "message": {"role": "user", "content": f"key {TOKEN}"}},
        {
            "type": "assistant",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "OLD"}]},
        },
    ]
    (project / "claude-session-1.jsonl").write_text(
        "\n".join(map(json.dumps, records)) + "\n"
    )
    chat = "claude-session-1"

    answer = await run(router, "one", tmp_path, chat, model="luna")
    assert answer.session_id == chat
    prompt = sent(codex, "turn/start")[-1]["input"][0]["text"]
    assert "[Claude]\nOLD" in prompt and prompt.endswith("one")
    assert TOKEN not in prompt

    await run(router, "two", tmp_path, chat, model="luna")
    assert sent(codex, "turn/start")[-1]["input"][0]["text"] == "two"
    assert len(sent(codex, "thread/resume")) == 1

    await run(router, "three", tmp_path, chat, model="opus")
    call = router.claude.calls[-1]
    assert call["session_id"] == chat
    assert "[GPT]\nanswer" in call["prompt"] and "OLD" not in call["prompt"]

    await run(router, "four", tmp_path, chat, model="opus")
    assert router.claude.calls[-1]["prompt"] == "four"


async def test_chat_begun_with_gpt(router, tmp_path):
    chat = (await run(router, "one", tmp_path, model="luna")).session_id
    answer = await run(router, "two", tmp_path, chat, model="opus")
    call = router.claude.calls[-1]
    assert answer.session_id == chat
    assert call["session_id"] is None and call["continue_session"] is False
    index = SessionIndex(
        tmp_path / "i.json", tmp_path / "none", chats_dir=router.log.folder
    )
    assert [s.session_id for s in index.refresh()] == [chat]


async def test_lost_gpt_session_is_begun_again_with_everything(router, codex, tmp_path):
    chat = (await run(router, "remember", tmp_path, model="luna")).session_id
    (codex.home / chat).unlink()
    answer = await run(router, "again", tmp_path, chat, model="luna")
    assert answer.session_id == chat and answer.content == "answer"
    assert "remember" in sent(codex, "turn/start")[-1]["input"][0]["text"]


async def test_failed_turn_repeats_the_handover(router, codex, tmp_path):
    chat = "claude-session-1"
    router.log.add(chat, "claude", tmp_path, [{"role": "user", "text": "BEFORE"}])
    router.links.set(chat, {"claude": {"id": chat, "seen": 1}})
    await run(router, "netdown", tmp_path, chat, model="luna")
    await run(router, "hi", tmp_path, chat, model="luna")
    assert "BEFORE" in sent(codex, "turn/start")[-1]["input"][0]["text"]


async def test_aside_goes_to_whoever_answered_last(router, tmp_path):
    chat = (await run(router, "one", tmp_path, model="luna")).session_id
    assert await router.ask_aside("q", tmp_path, chat, model="opus") == "answer"
    await run(router, "two", tmp_path, chat, model="opus")
    assert await router.ask_aside("q", tmp_path, chat, model="opus") == "aside"
    assert router.claude.asides[0]["session_id"] == "claude-session-1"


async def test_aside_during_a_run_knows_the_native_session(router, codex, tmp_path):
    day = codex.home / "sessions/2026/12/24"
    day.mkdir(parents=True)
    (day / "rollout-2026-thread-7.jsonl").touch()
    assert await router.ask_aside("q", tmp_path, "thread-7", model="opus") == "answer"
    assert await router.ask_aside("q", tmp_path, "claude-9", model="luna") == "aside"


def test_long_handover_keeps_the_newest():
    turns = [
        {"role": "user", "text": f"m{n} " + "x" * 9000, "engine": "claude"}
        for n in range(20)
    ]
    text = handover(turns, "codex", Path("/full"))
    assert "m19 " in text and "m0 " not in text
    assert "older messages are left out" in text and "/full" in text


# --- instructions, menu, banner ---


def test_tokens_are_kept_from_gpt():
    text = setup.for_gpt(f"token `{TOKEN}` and hf_" + "x" * 30)
    assert TOKEN not in text and "hf_x" not in text and "keys/key.md" in text
    assert hide_secrets("task-sk-short") == "task-sk-short"


def test_without_codex_nothing_changes():
    claude = object()
    assert setup.build(SimpleNamespace(codex_cli_path=None), claude) is claude


@pytest.mark.parametrize("name", ["tgbot", "tgbot_orchestrator"])
def test_a_second_copy_names_its_own_folder(tmp_path, monkeypatch, name):
    root = "~/Documents/TELEGRAM_HOME/"
    (tmp_path / "CLAUDE_TELEGRAM.md").write_text(f"{root}tgbot/outbox {root}tgbot-x")
    monkeypatch.setattr(sdk_integration, "REPO_ROOT", Path("/x") / name)
    manager = ClaudeSDKManager.__new__(ClaudeSDKManager)
    manager.config = SimpleNamespace(
        claude_md_filename="CLAUDE_TELEGRAM.md", approved_directory=tmp_path
    )
    text = manager.instructions(tmp_path)
    assert f"{root}{name}/outbox" in text and f"{root}tgbot-x" in text


def test_model_names():
    assert is_codex_model("astra") and is_codex_model("GPT-6-luna")
    assert not is_codex_model("opus") and not is_codex_model(None)


async def test_menu(router):
    def context(manager):
        integration = SimpleNamespace(sdk_manager=manager)
        return SimpleNamespace(bot_data={"claude_integration": integration})

    both, alone = context(router), context(object())
    astra = models.resolve("astra")
    assert model_command._offered(both, astra)
    assert not model_command._offered(alone, astra)
    assert await model_command._probe(both, "gpt-6-luna") == (True, "")
    assert (await model_command._probe(both, "gpt-1-old"))[0] is False
    assert (await model_command._probe(alone, "gpt-6-luna"))[0] is False


async def test_banner(codex):
    await codex.refresh_limits()
    text = usage_limits.render_gpt(codex.limits, now=3999990000)
    assert "GPT 5h 100%" in text and "GPT week 4%" in text
    assert usage_limits.render_gpt(None) is None
    later = usage_limits.render_gpt(codex.limits, now=4000000001)
    assert "GPT 5h 0%" in later
