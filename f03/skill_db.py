"""Path resolution for the SQLite database shared by F03 and personnel profile management."""
from __future__ import annotations

import os
from pathlib import Path

SKILL_DB_NAME = "f03_index.sqlite3"


def skill_db_path_from_env() -> Path:
    configured = (os.getenv("TASKMATE_F03_SKILL_DB") or "").strip()
    if configured:
        return Path(configured).expanduser()
    index_dir = (os.getenv("TASKMATE_F03_INDEX_DIR") or "").strip()
    if not index_dir:
        index_dir = str(Path(os.getenv("TASKMATE_UI_DATA_DIR") or "data/ui_agent") / "f03")
    return Path(index_dir).expanduser() / SKILL_DB_NAME


def workspace_scope_from_env() -> str:
    """Stable non-secret namespace for shared profiles in the configured Plane workspace."""
    return (os.getenv("PLANE_WORKSPACE_SLUG") or "").strip().casefold() or "default"
