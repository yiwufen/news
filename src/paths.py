from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = str(PROJECT_ROOT / "data" / "news.db")
DEFAULT_METRICS_DB_PATH = str(PROJECT_ROOT / "data" / "metrics.db")
DEFAULT_FEEDBACK_DB_PATH = str(PROJECT_ROOT / "data" / "feedback.db")


def derive_metrics_db_path(db_path: str | None = None) -> str:
    """Resolve the metrics SQLite path, keeping call logs out of the main KB DB.

    Priority:
    1. ``METRICS_DB_PATH`` environment variable (if non-empty)
    2. Sibling ``metrics.db`` alongside the provided ``db_path``
    3. ``DEFAULT_METRICS_DB_PATH``
    """
    env_override = os.environ.get("METRICS_DB_PATH", "").strip()
    if env_override:
        return env_override
    if db_path:
        return str(Path(db_path).parent / "metrics.db")
    return DEFAULT_METRICS_DB_PATH


def derive_feedback_db_path(db_path: str | None = None) -> str:
    """Resolve the feedback SQLite path, keeping user feedback isolated from ``news.db``.

    Priority:
    1. ``FEEDBACK_DB_PATH`` environment variable (if non-empty)
    2. Sibling ``feedback.db`` alongside the provided ``db_path``
    3. ``DEFAULT_FEEDBACK_DB_PATH``
    """
    env_override = os.environ.get("FEEDBACK_DB_PATH", "").strip()
    if env_override:
        return env_override
    if db_path:
        return str(Path(db_path).parent / "feedback.db")
    return DEFAULT_FEEDBACK_DB_PATH
