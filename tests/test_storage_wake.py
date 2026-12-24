"""The nightly storage check: sizes, what changed, hidden sessions."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "macos"))
import storage_wake as sw  # noqa: E402

GB = 1024 * sw.MB


def test_changes_are_shown():
    before = {"/a": GB, "/same": 10 * sw.MB, "/gone": 50 * sw.MB}
    now = {"/a": 2 * GB, "/same": 11 * sw.MB, "/new": 30 * sw.MB}
    assert sw.table(now, before) == [
        "2.0 GB  /a  +1.0 GB",
        "30 MB  /new  NEW",
        "gone: /gone (was 50 MB)",
    ]
    assert sw.table(now, {}) == ["2.0 GB  /a"]


def test_measuring_deletes_nothing_and_survives_missing_folders(tmp_path):
    (tmp_path / "d").mkdir()
    (tmp_path / "d/f").write_bytes(b"x" * 300_000)
    found = sw.sizes([tmp_path, tmp_path / "none"])
    assert found[str(tmp_path / "d")] >= 300_000
    assert (tmp_path / "d/f").exists()


def test_hidden_sessions_of_every_copy(tmp_path):
    for copy, name in (("tgbot", "one"), ("tgbot_x", "two")):
        (tmp_path / copy / "data").mkdir(parents=True)
        hidden = tmp_path / copy / "data/hidden_sessions.json"
        hidden.write_text(json.dumps([name, "../bad", "absent"]))
    project = tmp_path / ".claude/projects/p"
    project.mkdir(parents=True)
    for name in ("one", "two", "visible"):
        (project / f"{name}.jsonl").write_text("{}")
    lines = "\n".join(sw.hidden_sessions(tmp_path))
    assert "one.jsonl" in lines and "two.jsonl" in lines and "visible" not in lines
