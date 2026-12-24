"""What has to hold for the bot to run on macOS, checked on any system."""

import logging
import os
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest

from src.bot.utils import pending_wakes, usage_limits

REPO = Path(__file__).resolve().parent.parent


def bash(script, **env):
    return subprocess.run(
        ["bash", "-c", script], cwd=REPO, capture_output=True, text=True,
        env={**os.environ, **env}, timeout=60,
    )


# --- finding a bot's process ---

PS = """\
  101 /usr/bin/python3.11 -u -m src.main
  102 /repo/.venv/bin/python -u -m src.main --config-file bot2.env
  103 /opt/homebrew/Cellar/python@3.12/3.12.9/Frameworks/Python.framework/\
Versions/3.12/Resources/Python.app/Contents/MacOS/Python -u -m src.main --config-file mac.env
  104 bash -c ps | grep python -m src.main --config-file bot2.env
  105 /bin/zsh -c python -m src.main
  106 vim src.main
  107 python -u -m src.main_codex
  108 python -u -m src.main --config-file bot22.env
  109 /Users/My Name/tgbot/.venv/bin/python -u -m src.main --config-file sp.env
"""


@pytest.mark.parametrize(
    "bot,pids",
    [("main", "101"), ("bot2", "102"), ("mac", "103"), ("bot22", "108"),
     ("sp", "109"), ("bot", "")],
)
def test_only_the_named_bot_is_matched(bot, pids, tmp_path):
    (tmp_path / "ps").write_text(f"#!/bin/sh\ncat <<'X'\n{PS}X\n")
    (tmp_path / "ps").chmod(0o755)
    out = bash(f". ./bot_lib.sh; bot_pids {bot}",
               PATH=f"{tmp_path}:{os.environ['PATH']}")
    assert out.stdout.split() == pids.split(), out.stderr


# --- launchd ---


@pytest.fixture()
def fake_mac(tmp_path):
    """A `launchctl` that remembers what is loaded and logs its calls."""
    bin_dir, home = tmp_path / "bin", tmp_path / "home"
    bin_dir.mkdir()
    (home / "Library/LaunchAgents").mkdir(parents=True)
    (bin_dir / "uname").write_text("#!/bin/sh\necho Darwin\n")
    (bin_dir / "launchctl").write_text(
        f"""#!/bin/sh
case "$1" in
  print) [ -f {tmp_path}/loaded ]; exit ;;
  bootstrap) touch {tmp_path}/loaded ;;
  bootout) rm {tmp_path}/loaded ;;
esac
echo "$@" >> {tmp_path}/calls
"""
    )
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(home)}
    return tmp_path, home, env


def test_an_installed_bot_is_controlled_through_launchd_only(fake_mac):
    root, home, env = fake_mac
    label = "com.claude-telegram-bot.zz_test"
    (home / f"Library/LaunchAgents/{label}.plist").write_text("x")
    (REPO / "zz_test.env").write_text("BOT_ID=zz_test\n")
    try:
        (root / "loaded").touch()
        assert bash("bash restart_bot.sh zz_test", **env).returncode == 0
        bash(". ./bot_lib.sh; bot_agent_stop zz_test", **env)
        assert bash("bash start_bot.sh zz_test", **env).returncode == 0
    finally:
        (REPO / "zz_test.env").unlink()

    calls = [c.split()[0:2] for c in (root / "calls").read_text().splitlines()]
    assert calls == [["kickstart", "-k"], ["bootout", calls[1][1]],
                     ["bootstrap", calls[2][1]]]
    assert not (REPO / "bot_zz_test.log").exists()  # nothing started by hand


def test_the_launch_agent_survives_restarts_and_keeps_jobs_alive():
    out = subprocess.run(
        [sys.executable, "macos/launch_agent.py", "mac", "--path", "/a b:/c&d"],
        cwd=REPO, capture_output=True, check=True,
    ).stdout
    plist = plistlib.loads(out)

    assert plist["ProgramArguments"] == [
        sys.executable, "-u", "-m", "src.main", "--config-file", "mac.env"]
    env = plist["EnvironmentVariables"]
    assert env["PATH"] == "/a b:/c&d" and env["TGBOT_REPO"] == str(REPO)
    # launchd may not touch ~/Documents itself, so it must not be asked to.
    for key in ("WorkingDirectory", "StandardOutPath", "StandardErrorPath"):
        assert not plist[key].startswith(str(REPO))
    assert plist["KeepAlive"] and plist["RunAtLoad"]
    assert plist["AbandonProcessGroup"] is True


def test_supervise_reads_the_bot_list(tmp_path):
    bots = tmp_path / "bots.yaml"
    bots.write_text(
        "bots:\n - {bot_id: aa, enabled: true}\n - {bot_id: bb, enabled: false}\n"
        " - {bot_id: cc, enabled: true}\n")
    out = bash("bash supervise.sh status",
               BOTS_YAML=str(bots), PYTHON_BIN=sys.executable)
    assert out.stdout.splitlines() == [
        "[supervise] aa : stopped", "[supervise] cc : stopped"], out.stderr


# --- pending wakes without /proc ---


def test_wakes_are_found_through_ps_with_their_message(tmp_path):
    env = {"INJECT_DIR": str(tmp_path), "WAKE_NOTES": "1", "WAKE_CHAT_ID": "1"}
    message = "it's \"quoted\"\nsecond line 한글"
    bash('./wake_after.sh 60 "$M" zzps', M=message, **env)
    bash('./wake_when.sh --flag rel.done --timeout 2m --message "$M" --bot zzps',
         M=message, **env)
    found = pending_wakes.scan_ps("zzps", notes=tmp_path / ".pending")
    try:
        assert [w.kind for w in found] == ["timed", "conditional"]
        assert [w.message for w in found] == [message, message]
        assert found[1].flag == f"{REPO}/rel.done"
        assert 50 < found[0].seconds_left() <= 61
        assert 110 < found[1].seconds_left() <= 121
    finally:
        for w in found:
            os.kill(w.pid, 15)


def test_a_multi_line_ps_listing_is_read_per_process():
    listing = (
        "   10    02:00 bash -c \n    sleep 600\n"
        '    echo "[x] firing wake after 600s (bot=mac)" >> log\n\n'
        "   11 1-02:03:04 /usr/sbin/other thing\n"
        "   12 01:00:00 bash -c x\n y conditional wake (bot=mac timeout=7200s)\n"
    )
    found = pending_wakes.scan_ps("mac", listing, Path("/nonexistent"), now=10_000)
    assert [(w.pid, w.kind, w.fires_at) for w in found] == [
        (10, "timed", 10_000 - 120 + 600),
        (12, "conditional", 10_000 - 3600 + 7200),
    ]
    assert pending_wakes._elapsed("1-02:03:04") == 93784


# --- credentials and logging ---


def test_the_token_comes_from_keychain_when_there_is_no_file(monkeypatch, tmp_path):
    asked = []

    def run(command, **kwargs):
        asked.append(command)
        return subprocess.CompletedProcess(
            command, 0, '{"claudeAiOauth": {"accessToken": "tok"}}\n')

    monkeypatch.setattr(usage_limits.subprocess, "run", run)
    monkeypatch.setattr(usage_limits.sys, "platform", "darwin")
    assert usage_limits._token(tmp_path / "none.json") == "tok"
    monkeypatch.setattr(usage_limits.sys, "platform", "linux")
    assert usage_limits._token(tmp_path / "none.json") is None
    assert len(asked) == 1


def test_the_bot_token_does_not_reach_the_log():
    code = (
        "import httpx\n"
        "from src.main import setup_logging\n"
        "setup_logging(debug=True)\n"
        "t = httpx.MockTransport(lambda r: httpx.Response(200))\n"
        "httpx.Client(transport=t).get('https://x/bot123:SECRET/getMe')\n"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=REPO,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert "SECRET" not in out.stdout + out.stderr


# --- one folder for everything, access everywhere ---


def test_the_bot_starts_from_elsewhere_and_hides_how(tmp_path):
    (tmp_path / "src").mkdir()  # an unrelated ~/src must not be picked up
    (tmp_path / "src/__init__.py").write_text("raise SystemExit('wrong src')")
    code = (
        "import os, src.main as m; m._enter_repo();"
        "print(os.getcwd(), [k for k in ('TGBOT_REPO','PYTHONSAFEPATH')"
        " if k in os.environ])"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True,
        env={**os.environ, "TGBOT_REPO": str(REPO), "PYTHONSAFEPATH": "1",
             "PYTHONPATH": f"{REPO}:{os.environ.get('PYTHONPATH', '')}"},
    )
    assert out.stdout.strip() == f"{REPO} []", out.stderr


@pytest.fixture()
def settings(tmp_path, monkeypatch):
    from src.config.settings import Settings

    monkeypatch.chdir(tmp_path)

    def make(**kwargs):
        return Settings(telegram_bot_token="1:a", telegram_bot_username="b",
                        _env_file=None, **kwargs)

    return make


def test_chats_start_in_the_working_directory(settings, tmp_path):
    from src.config.paths import start_directory

    full = settings(approved_directory="/", working_directory=str(tmp_path))
    assert start_directory(full) == tmp_path.resolve()
    assert start_directory(settings(approved_directory=str(tmp_path))) == (
        tmp_path.resolve())
    with pytest.raises(ValueError, match="outside"):
        settings(approved_directory=str(tmp_path), working_directory="/")


def test_full_access_allows_any_path_and_says_so(settings, tmp_path):
    from src.claude.monitor import check_bash_directory_boundary
    from src.claude.sdk_integration import ClaudeSDKManager
    from src.security.validators import SecurityValidator

    config = settings(approved_directory="/", working_directory=str(tmp_path),
                      disable_security_patterns=True)
    validator = SecurityValidator(
        config.approved_directory, config.disable_security_patterns)
    assert validator.validate_path("/Volumes/USB/A & B (1); x.pdf", tmp_path)[0]
    assert check_bash_directory_boundary(
        "cp /Volumes/a ~/b && rm /tmp/x", tmp_path, config.approved_directory)[0]

    def prompt(cwd, cfg):
        return ClaudeSDKManager(cfg, None)._build_options(
            cwd, lambda line: None, False).system_prompt

    assert "anywhere under /." in prompt(tmp_path, config)
    narrow = settings(approved_directory=str(tmp_path))
    assert "must stay within" in prompt(tmp_path.resolve(), narrow)


def test_a_custom_claude_folder_is_used_everywhere(monkeypatch, tmp_path):
    from src.claude.monitor import _is_claude_internal_path
    from src.claude.session_index import SessionIndex

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert SessionIndex(cache_path=tmp_path / "c").projects_dir == tmp_path / "projects"
    assert _is_claude_internal_path(str(tmp_path / "plans" / "x.md"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert SessionIndex(cache_path=tmp_path / "c").projects_dir == (
        Path.home() / ".claude/projects")
