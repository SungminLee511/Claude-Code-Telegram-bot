"""Directories that depend on settings or the environment."""

import os
from pathlib import Path
from typing import Any


def start_directory(settings: Any) -> Path:
    """Where a chat works until it is pointed somewhere else."""
    return getattr(settings, "working_directory", None) or settings.approved_directory


def claude_config_dir() -> Path:
    """The CLI's own folder: ~/.claude, or wherever CLAUDE_CONFIG_DIR says.

    Read on use, not at import: the bot's env file may set it.
    """
    custom = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(custom).expanduser() if custom else Path.home() / ".claude"
