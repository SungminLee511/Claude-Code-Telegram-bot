"""/login: a new sign-in must never cost the login that still works."""

import json
import os
import stat
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from telegram import Chat, Message, Update, User

from src.bot.handlers import login_command
from src.bot.update_processor import StopAwareUpdateProcessor
from src.claude import login

GOOD = "goodcode1234#state5678"
OLD = {"claudeAiOauth": {"accessToken": "old"}, "mcpOAuth": {"x": 1}}

# Behaves like the CLI, including clearing the login of its folder at once.
FAKE_CLI = f"""#!{sys.executable}
import json, os, pathlib, sys
store = pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"], ".credentials.json")
if sys.argv[2] == "status":
    token = json.loads(store.read_text())["claudeAiOauth"]["accessToken"]
    ok = token in ("old", "new")
    print(json.dumps({{"loggedIn": ok, "email": "me@example.com",
                      "loginExpiresAt": "2027-01-21T14:40:39.381Z"}}))
    sys.exit(0 if ok else 1)
store.write_text(json.dumps({{"claudeAiOauth": {{"accessToken": ""}}}}))
print("If the browser didn't open, visit:\\nhttps://claude.ai/oauth/x?y=1")
print("Paste code here if prompted > ", end="", flush=True)
if sys.stdin.readline().strip() != "{GOOD}":
    print("Couldn't log in: That code wasn't accepted.")
    sys.exit(1)
token = os.environ.get("FAKE_TOKEN", "new")
store.write_text(json.dumps({{"claudeAiOauth": {{"accessToken": token}}}}))
store.with_name(".claude.json").write_text(
    json.dumps({{"oauthAccount": {{"accountUuid": "b"}}}}))
"""


class Msg:
    def __init__(self, text):
        self.text, self.replies = text, []

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)


@pytest.fixture
def world(tmp_path, monkeypatch):
    cli = tmp_path / "claude"
    cli.write_text(FAKE_CLI)
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
    real, temp = tmp_path / "real", tmp_path / "temp"
    real.mkdir()
    temp.mkdir()
    store = real / ".credentials.json"
    store.write_text(json.dumps(OLD))
    (real / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"accountUuid": "a"}, "keep": 1})
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(real))
    monkeypatch.setattr(login.tempfile, "tempdir", str(temp))
    monkeypatch.setattr(login.sys, "platform", "linux")
    monkeypatch.setattr(login_command, "_open", {})
    context = SimpleNamespace(
        bot_data={"settings": SimpleNamespace(claude_cli_path=str(cli))}
    )

    async def send(text):
        message = Msg(text)
        update = SimpleNamespace(
            effective_message=message, effective_user=SimpleNamespace(id=7)
        )
        await login_command.login_command(update, context)
        return message.replies

    return SimpleNamespace(send=send, store=store, real=real, temp=temp)


@pytest.mark.asyncio
async def test_the_whole_sign_in(world):
    link = await world.send("/login")
    assert "https://claude.ai/oauth/x?y=1\n" in link[0]
    assert json.loads(world.store.read_text()) == OLD  # untouched while open
    done = await world.send(f"/login {GOOD}")
    assert "Signed in" in done[0] and "21 Jan 2027, 23:40 KST" in done[0]
    saved = json.loads(world.store.read_text())
    assert saved["claudeAiOauth"]["accessToken"] == "new"
    assert saved["mcpOAuth"] == {"x": 1}
    assert stat.S_IMODE(os.stat(world.store).st_mode) == 0o600
    config = json.loads((world.real / ".claude.json").read_text())
    assert config == {"oauthAccount": {"accountUuid": "b"}, "keep": 1}
    assert not any(world.temp.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["/login wrong", "/login cancel"])
async def test_a_failed_sign_in_keeps_the_old_login(world, ending):
    await world.send("/login")
    replies = await world.send(ending)
    assert "wasn't accepted" in replies[0] or "cancelled" in replies[0]
    assert json.loads(world.store.read_text()) == OLD
    assert not any(world.temp.iterdir())
    assert not login_command._open


@pytest.mark.asyncio
async def test_a_new_login_that_does_not_work_is_undone(world, monkeypatch):
    monkeypatch.setenv("FAKE_TOKEN", "broken")
    await world.send("/login")
    replies = await world.send(f"/login {GOOD}")
    assert "old one is back" in replies[0]
    assert json.loads(world.store.read_text()) == OLD


@pytest.mark.asyncio
async def test_a_code_without_an_open_sign_in(world):
    assert "Send /login first" in (await world.send(f"/login {GOOD}"))[0]


def test_only_the_code_is_taken_and_only_while_signing_in(monkeypatch):
    def update(text):
        return Update(
            1,
            message=Message(
                1, datetime.now(), Chat(7, "private"),
                from_user=User(7, "u", False), text=text,
            ),
        )

    jumps = StopAwareUpdateProcessor._is_priority_callback
    monkeypatch.setattr(login_command, "_open", {})
    assert not jumps(update(GOOD))
    login_command._open[7] = object()
    assert jumps(update(GOOD)) and jumps(update("/login"))
    assert not jumps(update("please fix issue#12"))
    assert not login_command.is_code(8, GOOD)


def test_when_it_warns():
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)

    def says(**status):
        return login_command.warning(status, now)

    def ends(**delta):
        return (now + timedelta(**delta)).isoformat()

    assert says() is None
    assert "signed out" in says(loggedIn=False)
    assert says(loggedIn=True, loginExpiresAt=None) is None
    assert says(loggedIn=True, loginExpiresAt=ends(days=4)) is None
    assert "ends" in says(loggedIn=True, loginExpiresAt=ends(days=2))
    assert "expired" in says(loggedIn=True, loginExpiresAt=ends(days=-1))
