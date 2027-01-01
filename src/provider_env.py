"""Resolve deployment names per role. Never log configuration values."""
import logging
import os

logger = logging.getLogger(__name__)


def provider_env(name: str, legacy: str, default: str = "") -> str:
    return resolve(name, os.getenv(name), legacy, os.getenv(legacy), default)


def resolve(name: str, value: str | None, legacy: str, old: str | None, default: str = "") -> str:
    current = (value or "").strip()
    previous = (old or "").strip()
    if current and previous and current != previous:
        logger.warning("Configuration conflict: %s takes precedence over %s", name, legacy)
    return current or previous or default
