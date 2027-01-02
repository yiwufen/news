from __future__ import annotations

from pydantic import PositiveInt
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.paths import DEFAULT_DB_PATH, derive_metrics_db_path


class AdminSettings(BaseSettings):
    admin_token: str | None = None
    db_path: str = DEFAULT_DB_PATH
    metrics_db_path: str | None = None
    neo4j_uri: str = "bolt://neo4j:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: str = ""
    cors_origins: list[str] = ["*"]
    jwt_secret: str = ""
    pipeline_stale_seconds: PositiveInt = 1800
    pipeline_stall_hours: PositiveInt = 6
    pipeline_fail_fast_threshold: PositiveInt = 3

    model_config = SettingsConfigDict(env_prefix="", extra="ignore")

    def resolved_metrics_db_path(self) -> str:
        """Return metrics DB path, defaulting to sibling metrics.db."""
        if self.metrics_db_path:
            return self.metrics_db_path
        return derive_metrics_db_path(self.db_path)
