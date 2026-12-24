"""Deleting the current session after a clean-up."""

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "macos"))
import fresh_session as fs  # noqa: E402


def test_only_that_session_is_deleted_with_all_its_traces(tmp_path):
    projects, scratch = tmp_path / "projects", tmp_path / "scratch"
    for name in ("one", "two"):
        (projects / f"p/{name}/subagents").mkdir(parents=True)
        (projects / f"p/{name}.jsonl").write_text("{}")
        (tmp_path / "session-env" / name).mkdir(parents=True)
        (scratch / "p" / name).mkdir(parents=True)
    gone = fs.delete_session_files(projects, "one", None, scratch)
    assert gone == [projects / "p/one.jsonl"]
    assert not [p for p in tmp_path.rglob("*one*")]
    assert len([p for p in tmp_path.rglob("*two*")]) == 4
    with pytest.raises(ValueError):
        fs.delete_session_files(projects, "*", None, scratch)


def test_nothing_is_resumed_and_foreign_sessions_are_refused(tmp_path):
    db = tmp_path / "b.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE sessions (session_id, user_id, is_active)")
    conn.executemany("INSERT INTO sessions VALUES (?, 7, 1)", [("one",), ("two",)])
    for table in ("messages", "tool_usage"):
        conn.execute(f"CREATE TABLE {table} (session_id)")
        conn.executemany(f"INSERT INTO {table} VALUES (?)", [("one",), ("two",)])
    conn.commit()
    with pytest.raises(SystemExit):
        fs.forget(db, "other")
    assert conn.execute("SELECT sum(is_active) FROM sessions").fetchone() == (2,)
    assert fs.forget(db, "one") == 7
    assert conn.execute("SELECT sum(is_active) FROM sessions").fetchone() == (0,)
    for table in ("sessions", "messages", "tool_usage"):
        left = conn.execute(f"SELECT session_id FROM {table}").fetchall()
        assert left == [("two",)]
