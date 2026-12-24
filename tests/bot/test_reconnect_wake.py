"""A run cut off by a lost connection continues by itself."""

from types import SimpleNamespace

import pytest
from claude_agent_sdk import ResultMessage

from src.bot import orchestrator as orch_mod
from src.claude.sdk_integration import _connection_lost
from tests.bot.test_timeout_wake import FakePopen, make


def result(text, is_error=True, status=None):
    return ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=0,
        is_error=is_error,
        num_turns=1,
        session_id="s",
        result=text,
        api_error_status=status,
    )


@pytest.mark.parametrize(
    "text",
    [  # the first three as printed by CLI 2.1.358
        "API Error: Can't reach the API server — check your internet or DNS (ENOTFOUND)",
        "API Error: Connection refused — a firewall or proxy may be blocking it (ECONNREFUSED)",
        "API Error: Connection to the API was lost (ECONNRESET). This is usually temporary — try again.",
        "API Error: No internet route — check your connection or VPN (ENETUNREACH)",
        "API Error: Request timed out.",
    ],
)
def test_connection_errors_are_recognised(text):
    assert _connection_lost([result(text)])


@pytest.mark.parametrize(
    "message",
    [
        result("The job failed with ECONNRESET, connection refused.", is_error=False),
        result("API Error: 529 Overloaded, connection error", status=529),
        result("API Error: Claude's response exceeded the output token maximum."),
        result("You've hit your limit"),
        result(None),
    ],
)
def test_other_results_are_not(message):
    assert not _connection_lost([message])
    assert not _connection_lost([])


def lost(**kw):
    return SimpleNamespace(
        **{"content": "API Error", "connection_lost": True, "interrupted": False, **kw}
    )


def test_a_lost_connection_schedules_a_continue(monkeypatch):
    orch, update, context = make(monkeypatch)
    response = lost()
    orch._wake_if_disconnected(update, context, response)
    ((args, _),) = FakePopen.calls
    assert args[2] == "5" and args[3].startswith("CONTINUE:") and args[4] == "bot3"
    assert "continue by myself" in response.content


def test_stop_wins_and_success_resets(monkeypatch):
    orch, update, context = make(monkeypatch)
    orch._wake_if_disconnected(update, context, lost(interrupted=True))
    assert FakePopen.calls == []
    context.user_data["reconnect_retries"] = 3
    fine = lost(connection_lost=False)
    orch._wake_if_disconnected(update, context, fine)
    assert FakePopen.calls == [] and fine.content == "API Error"
    assert context.user_data["reconnect_retries"] == 0


def test_it_slows_down_and_gives_up(monkeypatch):
    orch, update, context = make(monkeypatch)
    delays = orch_mod.RECONNECT_WAKE_SECONDS
    for _ in delays:
        orch._wake_if_disconnected(update, context, lost())
    assert [c[0][2] for c in FakePopen.calls] == [str(d) for d in delays]
    last = lost()
    orch._wake_if_disconnected(update, context, last)
    assert len(FakePopen.calls) == len(delays)
    assert "stopped retrying" in last.content
