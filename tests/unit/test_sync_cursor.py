"""Unit tests for sync cursor encoding/decoding and time-bound parsing."""

from __future__ import annotations

import base64
import json

import pytest

from src.sync_api.cursor import (
    SyncCursor,
    decode_sync_cursor,
    encode_sync_cursor,
    parse_sync_time_bound,
)
from src.sync_api.errors import InvalidCursorError, SyncAPIError


def _b64url(payload: object) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def test_cursor_roundtrip_and_unpadded_urlsafe() -> None:
    encoded = encode_sync_cursor("2026-06-18T06:39:38.123456Z", "ku_1a2b3c4d5e6f7890")
    assert "=" not in encoded
    decoded = decode_sync_cursor(encoded)
    assert decoded == SyncCursor(
        ingested_at="2026-06-18T06:39:38.123456Z",
        ku_id="ku_1a2b3c4d5e6f7890",
    )


def test_cursor_normalizes_input_timestamp_on_encode() -> None:
    encoded = encode_sync_cursor("2026-06-18 14:39:38+08:00", "ku_abc")
    decoded = decode_sync_cursor(encoded)
    assert decoded.ingested_at == "2026-06-18T06:39:38.000000Z"
    assert decoded.ku_id == "ku_abc"


@pytest.mark.parametrize(
    "bad_cursor",
    [
        "",
        "a" * 513,
        "invalid+char/=",
        "not-valid-base64!!!",
        base64.urlsafe_b64encode(b"not json").decode("ascii").rstrip("="),
        _b64url(["list", "not", "dict"]),
        _b64url({"v": 1, "t": "2026-06-18T06:39:38.000000Z"}),  # missing id
        _b64url({"v": 1, "t": "2026-06-18T06:39:38.000000Z", "id": "ku_1", "extra": 1}),
        _b64url({"v": 2, "t": "2026-06-18T06:39:38.000000Z", "id": "ku_1"}),
        _b64url({"v": True, "t": "2026-06-18T06:39:38.000000Z", "id": "ku_1"}),
        _b64url({"v": 1, "t": "2026-06-18T06:39:38Z", "id": "ku_1"}),  # not 27-char
        _b64url({"v": 1, "t": "2026-06-18 06:39:38", "id": "ku_1"}),
        _b64url({"v": 1, "t": "2026-99-99T06:39:38.000000Z", "id": "ku_1"}),
        _b64url({"v": 1, "t": "2026-06-18T06:39:38.000000Z", "id": ""}),
        _b64url({"v": 1, "t": "2026-06-18T06:39:38.000000Z", "id": " ku_1 "}),
        _b64url({"v": 1, "t": "2026-06-18T06:39:38.000000Z", "id": "k" * 129}),
    ],
)
def test_invalid_cursors_raise_400(bad_cursor: str) -> None:
    with pytest.raises(InvalidCursorError) as exc_info:
        decode_sync_cursor(bad_cursor)
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "INVALID_CURSOR"
    assert exc_info.value.retryable is False


def test_parse_sync_time_bound_date_and_datetime() -> None:
    assert parse_sync_time_bound("2026-06-18", is_upper=False) == "2026-06-18T00:00:00.000000Z"
    assert parse_sync_time_bound("2026-06-18", is_upper=True) == "2026-06-18T23:59:59.999999Z"
    assert (
        parse_sync_time_bound("2026-06-18T14:30:00+08:00", is_upper=False)
        == "2026-06-18T06:30:00.000000Z"
    )
    assert (
        parse_sync_time_bound("2026-06-18T06:30:00Z", is_upper=True)
        == "2026-06-18T06:30:00.000000Z"
    )


@pytest.mark.parametrize("bad_ts", ["", "   ", "2026-13-40", "not-a-date"])
def test_parse_sync_time_bound_rejects_invalid(bad_ts: str) -> None:
    with pytest.raises(SyncAPIError) as exc_info:
        parse_sync_time_bound(bad_ts, is_upper=False)
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "INVALID_TIME_RANGE"
