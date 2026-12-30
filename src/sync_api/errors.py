"""Structured error types for the deterministic sync plane."""

from __future__ import annotations


class SyncAPIError(Exception):
    """Base error mapped directly to SyncErrorResponse."""

    def __init__(
        self,
        status_code: int,
        code: str,
        detail: str,
        *,
        retryable: bool = False,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.retryable = retryable


class InvalidCursorError(SyncAPIError):
    """Raised when a sync cursor is malformed, unsupported, or invalid."""

    def __init__(self, detail: str) -> None:
        super().__init__(
            status_code=400,
            code="INVALID_CURSOR",
            detail=detail,
            retryable=False,
        )


class GraphUnavailableError(SyncAPIError):
    """Raised when Neo4j cannot serve direct-edge queries after retry."""

    def __init__(self, detail: str = "Knowledge graph service is unavailable") -> None:
        super().__init__(
            status_code=503,
            code="GRAPH_UNAVAILABLE",
            detail=detail,
            retryable=True,
        )


class StorageUnavailableError(SyncAPIError):
    """Raised when SQLite storage encounters a transient lock or IO error."""

    def __init__(self, detail: str = "Knowledge storage is temporarily unavailable") -> None:
        super().__init__(
            status_code=503,
            code="STORAGE_UNAVAILABLE",
            detail=detail,
            retryable=True,
        )
