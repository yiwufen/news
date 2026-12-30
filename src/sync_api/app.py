"""FastAPI sub-application for the deterministic sync plane (/api/sync/v1/*)."""

from __future__ import annotations

import logging
import time
from typing import Any, Literal

from anyio import CapacityLimiter
from anyio.to_thread import run_sync as run_sync_in_thread
from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from src.admin.mcp_logger import MCPCallLogger
from src.admin.observability import (
    init_request_observability,
    mark_degraded,
    reset_request_observability,
)
from src.entities import ENTITY_KINDS, Entity
from src.mcp_resilience import (
    MAX_CALLER_ID_LEN,
    BulkheadPool,
    CorpusEpochReader,
    LaneOverloadedError,
)
from src.paths import DEFAULT_DB_PATH
from src.schemas.enums import (
    DIRECT_EDGE_TYPES,
    UnitType,
    is_known_unit_type,
    normalize_unit_type,
)
from src.sync_api.constants import (
    ENTITY_SEARCH_LIMIT_DEFAULT,
    ENTITY_SEARCH_LIMIT_MAX,
    ENTITY_SEARCH_LIMIT_MIN,
    ENTITY_SEARCH_OFFSET_MAX,
    ENTITY_SEARCH_QUERY_MAX_LEN,
    EVENTS_LIMIT_DEFAULT,
    EVENTS_LIMIT_MAX,
    EVENTS_LIMIT_MIN,
    FEED_MAX_ENTITY_IDS,
    FEEDBACK_LIMIT_DEFAULT,
    FEEDBACK_LIMIT_MAX,
    FEEDBACK_LIMIT_MIN,
    FEEDBACK_OFFSET_MAX,
    RELATIONS_LIMIT_DEFAULT,
    RELATIONS_LIMIT_MAX,
    RELATIONS_LIMIT_MIN,
)
from src.sync_api.cursor import (
    SyncCursor,
    decode_sync_cursor,
    encode_sync_cursor,
    parse_sync_time_bound,
)
from src.sync_api.errors import SyncAPIError
from src.sync_api.feedback import SyncFeedbackRepository
from src.sync_api.repository import (
    SyncEntitySearchRepository,
    SyncEventRepository,
    SyncRelationRepository,
)
from src.sync_api.schemas import (
    EntityEventsResponse,
    EntityRelationsResponse,
    EntitySearchResponse,
    EventsFeedResponse,
    FeedbackCreateRequest,
    FeedbackCreateResponse,
    FeedbackListResponse,
    SyncEntitySummary,
    SyncErrorResponse,
)

logger = logging.getLogger(__name__)

_NO_STORE_HEADERS = {"Cache-Control": "no-store"}


def _entity_to_summary(entity: Entity) -> SyncEntitySummary:
    return SyncEntitySummary(
        entity_id=entity.entity_id,
        canonical_name=entity.canonical_name,
        short_name=entity.short_name,
        secid=entity.secid,
        entity_type=entity.entity_type,
        aliases=list(entity.aliases),
        identifiers=dict(entity.identifiers),
    )


def _split_csv_params(raw_values: list[str] | None) -> list[str]:
    if not raw_values:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for entry in raw_values:
        for part in entry.split(","):
            clean = part.strip()
            if clean and clean not in seen:
                seen.add(clean)
                result.append(clean)
    return result


def _validate_event_types(raw_values: list[str] | None) -> list[str] | None:
    items = _split_csv_params(raw_values)
    if not items:
        return None
    unknown = [t for t in items if not is_known_unit_type(t)]
    if unknown:
        valid_types = ", ".join(t.value for t in UnitType)
        raise SyncAPIError(
            status_code=400,
            code="INVALID_EVENT_TYPE",
            detail=(
                f"Unknown event_types: {unknown}. "
                f"Valid canonical values: {valid_types}. "
                "Chinese aliases are also accepted."
            ),
        )
    return sorted({normalize_unit_type(t).value for t in items})


def _validate_relation_types(raw_values: list[str] | None) -> list[str] | None:
    items = _split_csv_params(raw_values)
    if not items:
        return None
    valid_set = set(DIRECT_EDGE_TYPES)
    normalized: list[str] = []
    unknown: list[str] = []
    for item in items:
        upper = item.upper()
        if upper in valid_set:
            if upper not in normalized:
                normalized.append(upper)
        else:
            unknown.append(item)
    if unknown:
        raise SyncAPIError(
            status_code=400,
            code="INVALID_RELATION_TYPE",
            detail=(
                f"Unknown relation_types: {unknown}. "
                f"Valid values: {', '.join(DIRECT_EDGE_TYPES)}"
            ),
        )
    return normalized


def _parse_time_bounds(
    since: str | None,
    until: str | None,
) -> tuple[str | None, str | None]:
    since_utc = parse_sync_time_bound(since, is_upper=False) if since is not None else None
    until_utc = parse_sync_time_bound(until, is_upper=True) if until is not None else None
    if since_utc is not None and until_utc is not None and since_utc > until_utc:
        raise SyncAPIError(
            status_code=400,
            code="INVALID_TIME_RANGE",
            detail=f"'since' ({since_utc}) must be less than or equal to 'until' ({until_utc})",
        )
    return since_utc, until_utc


def _extract_caller_id(request: Request) -> str:
    state = request.scope.get("state")
    if isinstance(state, dict):
        trusted = state.get("caller_id")
        if isinstance(trusted, str) and trusted.strip():
            return trusted.strip()[:MAX_CALLER_ID_LEN]
    raw_hdr = request.headers.get("x-caller-id", "").strip()
    return raw_hdr[:MAX_CALLER_ID_LEN] if raw_hdr else "default"


def _read_corpus_version(epoch_reader: CorpusEpochReader) -> int:
    epoch = epoch_reader.current()
    prefix = epoch.split(":", 1)[0]
    try:
        return int(prefix)
    except ValueError:
        return 0


def _error_response(
    status_code: int,
    code: str,
    detail: str,
    *,
    retryable: bool = False,
    extra_headers: dict[str, str] | None = None,
) -> JSONResponse:
    headers = dict(_NO_STORE_HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    payload = SyncErrorResponse(detail=detail, code=code, retryable=retryable)
    return JSONResponse(
        status_code=status_code,
        content=payload.model_dump(),
        headers=headers,
    )


def create_sync_app(
    *,
    db_path: str = DEFAULT_DB_PATH,
    feedback_db_path: str | None = None,
    bulkhead: BulkheadPool | None = None,
    epoch_reader: CorpusEpochReader | None = None,
    call_logger: MCPCallLogger | None = None,
    limiter: CapacityLimiter | None = None,
    event_repo: SyncEventRepository | None = None,
    relation_repo: SyncRelationRepository | None = None,
    entity_search_repo: SyncEntitySearchRepository | None = None,
    feedback_repo: SyncFeedbackRepository | None = None,
    ensure_schema: bool = True,
) -> FastAPI:
    """Create the FastAPI sub-application mounted at ``/api/sync/v1``."""

    app = FastAPI(
        title="Knowledge Sync API",
        version="1.3.0",
        description=(
            "Deterministic incremental event stream, direct-edge sync plane, "
            "lightweight entity search, and downstream feedback ingestion "
            "for consumers (e.g. fin-trace)."
        ),
        docs_url=None,
        redoc_url=None,
    )

    lanes = bulkhead if bulkhead is not None else BulkheadPool()
    epochs = epoch_reader if epoch_reader is not None else CorpusEpochReader(db_path)
    ev_repo = (
        event_repo
        if event_repo is not None
        else SyncEventRepository(db_path=db_path, ensure_schema=ensure_schema)
    )
    rel_repo = (
        relation_repo
        if relation_repo is not None
        else SyncRelationRepository(db_path=db_path, entity_repo=ev_repo.entity_repo)
    )
    search_repo = (
        entity_search_repo
        if entity_search_repo is not None
        else SyncEntitySearchRepository(db_path=db_path, entity_repo=ev_repo.entity_repo)
    )
    fb_repo = (
        feedback_repo
        if feedback_repo is not None
        else SyncFeedbackRepository(
            db_path=db_path,
            feedback_db_path=feedback_db_path,
            ensure_schema=False,
        )
    )

    @app.middleware("http")
    async def _add_no_store_header(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(SyncAPIError)
    async def _handle_sync_api_error(_request: Request, exc: SyncAPIError) -> JSONResponse:
        return _error_response(
            exc.status_code,
            exc.code,
            exc.detail,
            retryable=exc.retryable,
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        _request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        first_err = exc.errors()[0] if exc.errors() else None
        if first_err is not None:
            loc = ".".join(str(part) for part in first_err.get("loc", ()))
            msg = first_err.get("msg", "Validation error")
            detail = f"{loc}: {msg}" if loc else str(msg)
        else:
            detail = "Request validation error"
        return _error_response(
            422,
            "VALIDATION_ERROR",
            detail,
            retryable=False,
        )

    @app.exception_handler(Exception)
    async def _handle_unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled error in sync API: %s", exc)
        return _error_response(
            500,
            "INTERNAL_ERROR",
            "Internal server error",
            retryable=False,
        )

    async def _run_tracked(
        request: Request,
        *,
        tool_name: str,
        entity_count: int,
        fn: Any,
    ) -> Any:
        start_ts = time.perf_counter()
        caller_id = _extract_caller_id(request)
        obs_bucket, obs_token = init_request_observability()
        success = False
        error_message: str | None = None
        try:
            async with lanes.acquire("sync"):
                result = await run_sync_in_thread(fn, limiter=limiter)
            success = True
            return result
        except LaneOverloadedError as exc:
            mark_degraded(True)
            error_message = f"HTTP 503 lane overloaded ({exc.reason})"
            return _error_response(
                503,
                "LANE_OVERLOADED",
                f"Sync lane busy ({exc.reason}); please retry shortly",
                retryable=True,
                extra_headers={"Retry-After": "2"},
            )
        except SyncAPIError as exc:
            if exc.status_code >= 500:
                mark_degraded(True)
            error_message = f"{exc.code}: {exc.detail}"
            raise
        except Exception as exc:
            mark_degraded(True)
            error_message = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            duration_ms = int((time.perf_counter() - start_ts) * 1000)
            degraded = bool(obs_bucket.get("degraded"))
            stage_ms = obs_bucket.get("stage_ms") or None
            reset_request_observability(obs_token)
            if call_logger is not None:
                call_logger.log(
                    tool_name=tool_name,
                    intent=None,
                    entity_count=entity_count,
                    success=success,
                    duration_ms=duration_ms,
                    error_message=error_message,
                    caller_id=caller_id,
                    cache_hit=False,
                    degraded=degraded,
                    stage_ms=stage_ms,
                )

    @app.get(
        "/entities/search",
        response_model=EntitySearchResponse,
        responses={
            400: {"model": SyncErrorResponse},
            401: {"model": SyncErrorResponse},
            422: {"model": SyncErrorResponse},
            429: {"model": SyncErrorResponse},
            503: {"model": SyncErrorResponse},
        },
    )
    async def search_entities(
        request: Request,
        q: str = Query(...),
        entity_type: str | None = Query(default=None),
        listed_only: bool = Query(default=False),
        limit: int = Query(
            default=ENTITY_SEARCH_LIMIT_DEFAULT,
            ge=ENTITY_SEARCH_LIMIT_MIN,
            le=ENTITY_SEARCH_LIMIT_MAX,
        ),
        offset: int = Query(
            default=0,
            ge=0,
            le=ENTITY_SEARCH_OFFSET_MAX,
        ),
    ) -> Any:
        clean_q = q.strip()
        if not clean_q or len(clean_q) > ENTITY_SEARCH_QUERY_MAX_LEN:
            raise SyncAPIError(
                status_code=400,
                code="INVALID_QUERY",
                detail=(
                    f"Query 'q' must be 1..{ENTITY_SEARCH_QUERY_MAX_LEN} non-whitespace characters"
                ),
            )

        clean_entity_type: str | None = None
        if entity_type is not None:
            stripped_type = entity_type.strip()
            if stripped_type not in ENTITY_KINDS:
                raise SyncAPIError(
                    status_code=400,
                    code="INVALID_ENTITY_TYPE",
                    detail=(
                        f"Unknown entity_type: {entity_type!r}. "
                        f"Valid values: {', '.join(ENTITY_KINDS)}"
                    ),
                )
            clean_entity_type = stripped_type

        def _query() -> tuple[list[Any], int, bool, int]:
            items, total, has_more = search_repo.search_entities(
                clean_q,
                entity_type=clean_entity_type,
                listed_only=listed_only,
                limit=limit,
                offset=offset,
            )
            corpus_version = _read_corpus_version(epochs)
            return items, total, has_more, corpus_version

        outcome = await _run_tracked(
            request,
            tool_name="sync:entity_search",
            entity_count=1,
            fn=_query,
        )
        if isinstance(outcome, JSONResponse):
            return outcome

        items, total, has_more, corpus_version = outcome
        return EntitySearchResponse(
            query=clean_q,
            items=items,
            count=len(items),
            total=total,
            limit=limit,
            offset=offset,
            has_more=has_more,
            corpus_version=corpus_version,
        )

    @app.get(
        "/entities/{entity_id}/events",
        response_model=EntityEventsResponse,
        responses={
            400: {"model": SyncErrorResponse},
            401: {"model": SyncErrorResponse},
            404: {"model": SyncErrorResponse},
            422: {"model": SyncErrorResponse},
            429: {"model": SyncErrorResponse},
            503: {"model": SyncErrorResponse},
        },
    )
    async def get_entity_events(
        request: Request,
        entity_id: str,
        cursor: str | None = Query(default=None),
        limit: int = Query(
            default=EVENTS_LIMIT_DEFAULT,
            ge=EVENTS_LIMIT_MIN,
            le=EVENTS_LIMIT_MAX,
        ),
        since: str | None = Query(default=None),
        until: str | None = Query(default=None),
        event_types: list[str] | None = Query(default=None),
        include_superseded: bool = Query(default=False),
    ) -> Any:
        clean_entity_id = entity_id.strip()
        if not clean_entity_id:
            raise SyncAPIError(404, "ENTITY_NOT_FOUND", "Entity ID cannot be empty")

        decoded_cursor: SyncCursor | None = (
            decode_sync_cursor(cursor) if cursor is not None else None
        )
        since_utc, until_utc = _parse_time_bounds(since, until)
        norm_event_types = _validate_event_types(event_types)

        def _query() -> tuple[Entity, list[Any], bool, int]:
            entity, items, has_more = ev_repo.get_entity_events(
                clean_entity_id,
                cursor=decoded_cursor,
                limit=limit,
                since=since_utc,
                until=until_utc,
                event_types=norm_event_types,
                include_superseded=include_superseded,
            )
            corpus_version = _read_corpus_version(epochs)
            return entity, items, has_more, corpus_version

        outcome = await _run_tracked(
            request,
            tool_name="sync:entity_events",
            entity_count=1,
            fn=_query,
        )
        if isinstance(outcome, JSONResponse):
            return outcome

        entity, items, has_more, corpus_version = outcome
        if items:
            last = items[-1]
            last_cursor = encode_sync_cursor(last.ingested_at, last.ku_id)
            next_cursor = last_cursor if has_more else None
            sync_cursor = last_cursor
        else:
            next_cursor = None
            sync_cursor = cursor

        return EntityEventsResponse(
            entity=_entity_to_summary(entity),
            items=items,
            count=len(items),
            limit=limit,
            has_more=has_more,
            next_cursor=next_cursor,
            sync_cursor=sync_cursor,
            corpus_version=corpus_version,
        )

    @app.get(
        "/events/feed",
        response_model=EventsFeedResponse,
        responses={
            400: {"model": SyncErrorResponse},
            401: {"model": SyncErrorResponse},
            422: {"model": SyncErrorResponse},
            429: {"model": SyncErrorResponse},
            503: {"model": SyncErrorResponse},
        },
    )
    async def get_events_feed(
        request: Request,
        cursor: str | None = Query(default=None),
        limit: int = Query(
            default=EVENTS_LIMIT_DEFAULT,
            ge=EVENTS_LIMIT_MIN,
            le=EVENTS_LIMIT_MAX,
        ),
        entity_ids: list[str] | None = Query(default=None),
        since: str | None = Query(default=None),
        until: str | None = Query(default=None),
        event_types: list[str] | None = Query(default=None),
        include_superseded: bool = Query(default=False),
    ) -> Any:
        decoded_cursor: SyncCursor | None = (
            decode_sync_cursor(cursor) if cursor is not None else None
        )
        since_utc, until_utc = _parse_time_bounds(since, until)
        norm_event_types = _validate_event_types(event_types)

        norm_entity_ids: list[str] | None = None
        if entity_ids is not None:
            parsed_ids = _split_csv_params(entity_ids)
            if len(parsed_ids) > FEED_MAX_ENTITY_IDS:
                raise SyncAPIError(
                    status_code=400,
                    code="TOO_MANY_ENTITIES",
                    detail=(
                        f"At most {FEED_MAX_ENTITY_IDS} unique entity_ids allowed per feed request, "
                        f"got {len(parsed_ids)}"
                    ),
                )
            norm_entity_ids = parsed_ids

        def _query() -> tuple[list[Any], bool, list[str], int]:
            items, has_more, unknown_ids = ev_repo.get_events_feed(
                cursor=decoded_cursor,
                limit=limit,
                entity_ids=norm_entity_ids,
                since=since_utc,
                until=until_utc,
                event_types=norm_event_types,
                include_superseded=include_superseded,
            )
            corpus_version = _read_corpus_version(epochs)
            return items, has_more, unknown_ids, corpus_version

        outcome = await _run_tracked(
            request,
            tool_name="sync:events_feed",
            entity_count=len(norm_entity_ids) if norm_entity_ids else 0,
            fn=_query,
        )
        if isinstance(outcome, JSONResponse):
            return outcome

        items, has_more, unknown_ids, corpus_version = outcome
        if items:
            last = items[-1]
            last_cursor = encode_sync_cursor(last.ingested_at, last.ku_id)
            next_cursor = last_cursor if has_more else None
            sync_cursor = last_cursor
        else:
            next_cursor = None
            sync_cursor = cursor

        return EventsFeedResponse(
            items=items,
            count=len(items),
            limit=limit,
            has_more=has_more,
            next_cursor=next_cursor,
            sync_cursor=sync_cursor,
            corpus_version=corpus_version,
            unknown_entity_ids=unknown_ids,
        )

    @app.get(
        "/entities/{entity_id}/relations",
        response_model=EntityRelationsResponse,
        responses={
            400: {"model": SyncErrorResponse},
            401: {"model": SyncErrorResponse},
            404: {"model": SyncErrorResponse},
            422: {"model": SyncErrorResponse},
            429: {"model": SyncErrorResponse},
            503: {"model": SyncErrorResponse},
        },
    )
    async def get_entity_relations(
        request: Request,
        entity_id: str,
        relation_types: list[str] | None = Query(default=None),
        direction: Literal["both", "outgoing", "incoming"] = Query(default="both"),
        min_confidence: float | None = Query(default=None, ge=0.0, le=1.0),
        limit: int = Query(
            default=RELATIONS_LIMIT_DEFAULT,
            ge=RELATIONS_LIMIT_MIN,
            le=RELATIONS_LIMIT_MAX,
        ),
    ) -> Any:
        clean_entity_id = entity_id.strip()
        if not clean_entity_id:
            raise SyncAPIError(404, "ENTITY_NOT_FOUND", "Entity ID cannot be empty")

        norm_rel_types = _validate_relation_types(relation_types)

        def _query() -> tuple[Entity, list[Any], bool, int]:
            entity, relations, has_more = rel_repo.get_entity_relations(
                clean_entity_id,
                relation_types=norm_rel_types,
                direction=direction,
                min_confidence=min_confidence,
                limit=limit,
            )
            corpus_version = _read_corpus_version(epochs)
            return entity, relations, has_more, corpus_version

        outcome = await _run_tracked(
            request,
            tool_name="sync:entity_relations",
            entity_count=1,
            fn=_query,
        )
        if isinstance(outcome, JSONResponse):
            return outcome

        entity, relations, has_more, corpus_version = outcome
        return EntityRelationsResponse(
            entity=_entity_to_summary(entity),
            relations=relations,
            count=len(relations),
            limit=limit,
            has_more=has_more,
            corpus_version=corpus_version,
        )

    @app.post(
        "/feedback",
        status_code=201,
        response_model=FeedbackCreateResponse,
        responses={
            400: {"model": SyncErrorResponse},
            401: {"model": SyncErrorResponse},
            404: {"model": SyncErrorResponse},
            422: {"model": SyncErrorResponse},
            429: {"model": SyncErrorResponse},
            503: {"model": SyncErrorResponse},
        },
    )
    async def submit_feedback(
        request: Request,
        payload: FeedbackCreateRequest,
    ) -> Any:
        caller_id = _extract_caller_id(request)

        def _submit() -> FeedbackCreateResponse:
            return fb_repo.submit_feedback(payload, caller_id=caller_id)

        return await _run_tracked(
            request,
            tool_name="sync:feedback_submit",
            entity_count=1 if payload.entity_id else 0,
            fn=_submit,
        )

    @app.get(
        "/feedback",
        response_model=FeedbackListResponse,
        responses={
            400: {"model": SyncErrorResponse},
            401: {"model": SyncErrorResponse},
            422: {"model": SyncErrorResponse},
            429: {"model": SyncErrorResponse},
            503: {"model": SyncErrorResponse},
        },
    )
    async def list_feedback(
        request: Request,
        status: str | None = Query(default=None),
        label: str | None = Query(default=None),
        ku_id: str | None = Query(default=None),
        since: str | None = Query(default=None),
        until: str | None = Query(default=None),
        limit: int = Query(
            default=FEEDBACK_LIMIT_DEFAULT,
            ge=FEEDBACK_LIMIT_MIN,
            le=FEEDBACK_LIMIT_MAX,
        ),
        offset: int = Query(
            default=0,
            ge=0,
            le=FEEDBACK_OFFSET_MAX,
        ),
    ) -> Any:
        caller_id = _extract_caller_id(request)
        since_utc, until_utc = _parse_time_bounds(since, until)

        def _query() -> tuple[list[Any], int, bool, dict[str, int]]:
            return fb_repo.list_feedback(
                caller_id=caller_id,
                status=status.strip() if status else None,
                label=label.strip() if label else None,
                ku_id=ku_id.strip() if ku_id else None,
                since=since_utc,
                until=until_utc,
                limit=limit,
                offset=offset,
            )

        outcome = await _run_tracked(
            request,
            tool_name="sync:feedback_list",
            entity_count=0,
            fn=_query,
        )
        if isinstance(outcome, JSONResponse):
            return outcome

        items, total, has_more, summary_by_label = outcome
        return FeedbackListResponse(
            items=items,
            count=len(items),
            total=total,
            limit=limit,
            offset=offset,
            has_more=has_more,
            summary_by_label=summary_by_label,
        )

    return app
