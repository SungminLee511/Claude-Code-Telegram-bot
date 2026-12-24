"""A session that expired and is then used again must be resumable again."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.claude.facade import ClaudeIntegration
from src.claude.session import ClaudeSession
from src.storage.database import DatabaseManager
from src.storage.session_storage import SQLiteSessionStorage


@pytest.mark.asyncio
async def test_using_an_expired_session_makes_it_the_one_to_resume(tmp_path):
    db = DatabaseManager(f"sqlite:///{tmp_path}/bot.db")
    await db.initialize()
    try:
        storage = SQLiteSessionStorage(db)
        now = datetime.now(UTC)

        def session(name, used):
            return ClaudeSession(
                session_id=name, user_id=7, project_path=Path("/w"),
                created_at=now, last_used=used,
            )

        await storage.save_session(session("ours", now - timedelta(days=3)))
        await storage.delete_session("ours")  # what expiry does
        await storage.save_session(session("other", now - timedelta(minutes=5)))

        # A restarted bot has only the database to go by.
        bot = ClaudeIntegration.__new__(ClaudeIntegration)
        bot.config = SimpleNamespace(session_timeout_hours=24)
        bot.session_manager = SimpleNamespace(
            _get_user_sessions=storage.get_user_sessions
        )

        async def resumes():
            return (await bot._find_resumable_session(7, Path("/w"))).session_id

        assert await resumes() == "other"
        await storage.save_session(session("ours", now))  # switched back to it
        assert await resumes() == "ours"
    finally:
        await db.close()
