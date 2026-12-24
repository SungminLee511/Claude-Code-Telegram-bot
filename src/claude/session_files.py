"""Deleting a session for good: everything on this disk that belongs to it."""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import List, Optional

_ID = re.compile(r"^[0-9A-Za-z-]{2,64}$")

# What the bot's own database keeps of it. In this order: rows point upwards.
FORGET = (
    "DELETE FROM tool_usage WHERE session_id = ?",
    "DELETE FROM messages WHERE session_id = ?",
    "DELETE FROM sessions WHERE session_id = ?",
)


def delete_session_files(
    projects: Path,
    session_id: str,
    chats: Optional[Path] = None,
    temporary: Optional[Path] = None,
) -> List[Path]:
    """Delete the transcripts and what lies beside them; returns the former."""
    if not _ID.match(session_id):  # it goes into file patterns
        raise ValueError("bad session id")
    found = list(projects.glob(f"*/{session_id}.jsonl"))
    if chats is not None:
        found += chats.glob(f"{session_id}.jsonl")
    for file in found:
        shutil.rmtree(file.with_suffix(""), ignore_errors=True)
        file.unlink(missing_ok=True)
    for name in ("session-env", "file-history", "tasks", "todos"):
        shutil.rmtree(projects.parent / name / session_id, ignore_errors=True)
    # Claude's scratch folder: outputs of background commands and the like.
    scratch = temporary or Path(f"/private/tmp/claude-{os.getuid()}")
    for folder in scratch.glob(f"*/{session_id}"):
        shutil.rmtree(folder, ignore_errors=True)
    for file in scratch.glob(f"cache-break-state-{session_id}.json"):
        file.unlink(missing_ok=True)
    return found
