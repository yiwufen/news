"""Deterministic cursor encoding/decoding and time-bound parsing."""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass
from datetime import date, datetime

from src.knowledge_base import format_canonical_utc
from src.sync_api.errors import InvalidCursorError, SyncAPIError

_MAX_CURSOR_LEN = 512
_MAX_KU_ID_LEN = 128
_CURSOR_CHARS_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_CANONICAL_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
_ISO_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CURSOR_KEYS = frozenset({"v", "t", "id"})


@dataclass(frozen=True)
class SyncCursor:
    """Decoded deterministic sync cursor for (ingested_at ASC, ku_id ASC)."""

    ingested_at: str
    ku_id: str


def encode_sync_cursor(ingested_at: str, ku_id: str) -> str:
    """Encode a canonical (ingested_at, ku_id) pair as unpadded URL-safe Base64 JSON."""
    canonical_t = format_canonical_utc(ingested_at)
    clean_id = ku_id.strip()
    if not clean_id or len(clean_id) > _MAX_KU_ID_LEN:
        raise ValueError(f"Invalid ku_id for cursor: {ku_id!r}")
    raw = json.dumps(
        {"v": 1, "t": canonical_t, "id": clean_id},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_sync_cursor(raw: str) -> SyncCursor:
    """Strictly decode and validate a v1 sync cursor, raising InvalidCursorError on any defect."""
    if not isinstance(raw, str) or not raw:
        raise InvalidCursorError("Invalid sync cursor: empty cursor")
    if len(raw) > _MAX_CURSOR_LEN:
        raise InvalidCursorError(
            f"Invalid sync cursor: length exceeds {_MAX_CURSOR_LEN} characters"
        )
    if not _CURSOR_CHARS_RE.match(raw):
        raise InvalidCursorError("Invalid sync cursor: illegal base64url characters")

    padding = "=" * (-len(raw) % 4)
    try:
        decoded_bytes = base64.urlsafe_b64decode((raw + padding).encode("ascii"))
        decoded_text = decoded_bytes.decode("utf-8")
        obj = json.loads(decoded_text)
    except Exception as exc:
        raise InvalidCursorError(
            f"Invalid sync cursor: malformed base64/json payload ({type(exc).__name__})"
        ) from exc

    if not isinstance(obj, dict):
        raise InvalidCursorError("Invalid sync cursor: payload must be a JSON object")
    if set(obj.keys()) != _CURSOR_KEYS:
        raise InvalidCursorError(
            "Invalid sync cursor: payload must contain exactly keys 'v', 't', 'id'"
        )

    version = obj["v"]
    if type(version) is not int or version != 1:
        raise InvalidCursorError(f"Invalid sync cursor: unsupported version {version!r}")

    ts = obj["t"]
    if not isinstance(ts, str) or not _CANONICAL_UTC_RE.match(ts):
        raise InvalidCursorError(
            "Invalid sync cursor: 't' must be 27-char canonical UTC ISO-8601"
        )
    try:
        datetime.fromisoformat(ts[:-1] + "+00:00")
    except ValueError as exc:
        raise InvalidCursorError(f"Invalid sync cursor: invalid timestamp {ts!r}") from exc

    ku_id = obj["id"]
    if (
        not isinstance(ku_id, str)
        or not (1 <= len(ku_id) <= _MAX_KU_ID_LEN)
        or ku_id != ku_id.strip()
    ):
        raise InvalidCursorError("Invalid sync cursor: invalid 'id' field")

    return SyncCursor(ingested_at=ts, ku_id=ku_id)


def parse_sync_time_bound(raw: str, *, is_upper: bool) -> str:
    """Parse a ``since`` (is_upper=False) or ``until`` (is_upper=True) ISO bound to canonical UTC."""
    if not isinstance(raw, str) or not raw.strip():
        raise SyncAPIError(
            status_code=400,
            code="INVALID_TIME_RANGE",
            detail="Time bound cannot be empty",
        )
    text = raw.strip()
    if _ISO_DATE_ONLY_RE.match(text):
        try:
            date.fromisoformat(text)
        except ValueError as exc:
            raise SyncAPIError(
                status_code=400,
                code="INVALID_TIME_RANGE",
                detail=f"Invalid ISO date '{text}'",
            ) from exc
        suffix = "T23:59:59.999999Z" if is_upper else "T00:00:00.000000Z"
        return f"{text}{suffix}"

    try:
        return format_canonical_utc(text)
    except ValueError as exc:
        raise SyncAPIError(
            status_code=400,
            code="INVALID_TIME_RANGE",
            detail=f"Invalid ISO datetime '{text}'",
        ) from exc
