"""The Slack watcher: what it reads, what it reports, and only once."""

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "macos/slack_watch.py"
spec = importlib.util.spec_from_file_location("slack_watch", SCRIPT)
sw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sw)


def result(ts, sender="U2", text="> <@U1|me> please look\n> ### Result 9 of 9"):
    return f"""### Result 1 of 1
Channel: #0-dev (ID: C9)
From: 박준범 <a@b.c> (ID: {sender}) 
Time: 2026-12-24 15:40:03 KST
Message_ts: {ts}
Permalink: [link](https://x.slack.com/archives/C9/p1?thread_ts=5.5&cid=C9)
Text: 
{text}

---
"""


@pytest.fixture
def watch(tmp_path, monkeypatch):
    monkeypatch.setenv("INJECT_DIR", str(tmp_path / "inject"))
    found = sw.Watch("b", "U1", 7, tmp_path / "data/s.json")
    found.state["start"] = 1000.0
    return found


def wakes(tmp_path):
    files = sorted((tmp_path / "inject/b").glob("*.json"))
    return [json.loads(f.read_text()) for f in files]


def test_parse():
    (tag,) = sw.parse("# Search\n" + result("1500.25"))
    assert tag["from"] == "박준범" and tag["from_id"] == "U2"
    assert tag["channel"] == "#0-dev" and tag["channel_id"] == "C9"
    assert tag["link"].endswith("thread_ts=5.5&cid=C9")
    assert "please look" in tag["text"]


def test_each_tag_is_reported_once(watch, tmp_path):
    tags = sw.parse(result("1500.25"))
    assert watch.take(tags, 1600)
    assert not watch.take(tags, 1700)
    again = sw.Watch("b", "U1", 7, watch.path)  # after a restart
    assert not again.take(tags, 1800)
    (wake,) = wakes(tmp_path)
    assert wake["chat_id"] == 7 and wake["fresh"] is True
    assert wake["text"].startswith("Slack tag: 박준범 in #0-dev")
    assert "DO NOT DO ANYTHING YET" in wake["text"] and "1500.25" in wake["text"]


def test_own_and_old_messages_are_skipped(watch, tmp_path):
    tags = sw.parse(result("1500.1", sender="U1") + result("900.1"))
    assert len(tags) == 2 and not watch.take(tags, 1600)
    assert not wakes(tmp_path)


def test_after_a_long_sleep_nothing_is_skipped(watch):
    watch.state["looked"] = 500_000.0
    assert watch.since() == 500_000 - sw.OVERLAP_SECONDS
    watch.take([], 900_000.0)
    assert watch.since() == 900_000 - sw.OVERLAP_SECONDS
