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


class AmbiguousProvider(ValueError):
    """A partial migration would combine an unpaired key and endpoint."""


def credentials(
    role: str, legacy: str, *, default_url: str = "",
    models: tuple[str | None, str | None] | None = None,
    values: tuple[str | None, str | None, str | None, str | None] | None = None,
) -> tuple[str, str]:
    """Resolve one role's key and URL together. Models are independent overrides."""
    key_name, url_name = f"{role}_API_KEY", f"{role}_BASE_URL"
    old_key_name = f"{legacy}_API_KEY"
    old_url_name = "ANTHROPIC_API_BASE_URL" if legacy == "ANTHROPIC" else f"{legacy}_BASE_URL"
    if values is None:
        values = (os.getenv(key_name), os.getenv(url_name), os.getenv(old_key_name), os.getenv(old_url_name))
    key, url, old_key, old_url = ((v or "").strip() for v in values)
    url, old_url = url.rstrip("/"), old_url.rstrip("/")
    # A duplicate key or equivalent endpoint is an unambiguous staged rename.
    # Never send a different key to an inherited custom URL, or vice versa.
    if (key and key != old_key and not url and old_url and old_url != default_url) or (
        not key and old_key and url and url != (old_url or default_url)
    ):
        message = f"Ambiguous provider configuration. Set {key_name} and {url_name} together."
        logger.error(message)
        raise AmbiguousProvider(message)
    model_name = f"{role}_MODEL"
    old_model_name = "SILICONFLOW_RERANK_MODEL" if legacy == "SILICONFLOW" else f"{legacy}_MODEL"
    current, old = models if models is not None else (os.getenv(model_name), os.getenv(old_model_name))
    if url and url != (old_url or default_url) and not (current or "").strip() and (old or "").strip():
        logger.warning("Endpoint changed. Set %s explicitly to avoid inheriting %s", model_name, old_model_name)
    return (resolve(key_name, key, old_key_name, old_key),
            resolve(url_name, url, old_url_name, old_url, default_url))
