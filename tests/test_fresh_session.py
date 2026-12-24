"""Deleting the current session after a clean-up."""

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "macos"))
import fresh_session as fs  # noqa: E402


def test_only_that_session_is_deleted(tmp_path):
    (tmp_path / "p/one/subagents").mkdir(parents=True)
    for name in ("one", "two"):
        (tmp_path / f"p/{name}.jsonl").write_text("{}")
    assert fs.delete(tmp_path, "one") == [tmp_path / "p/one.jsonl"]
    assert [f.name for f in (tmp_path / "p").iterdir()] == ["two.jsonl"]


def test_nothing_is_resumed_and_foreign_sessions_are_refused(tmp_path):
    db = tmp_path / "b.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE sessions (session_id, user_id, is_active)")
    conn.executemany("INSERT INTO sessions VALUES (?, 7, 1)", [("one",), ("two",)])
    conn.commit()
    with pytest.raises(SystemExit):
        fs.forget(db, "other")
    assert conn.execute("SELECT sum(is_active) FROM sessions").fetchone() == (2,)
    assert fs.forget(db, "one") == 7
    assert conn.execute("SELECT sum(is_active) FROM sessions").fetchone() == (0,)
