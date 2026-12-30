"""Contract constants for the deterministic sync plane (/api/sync/v1/*)."""

from __future__ import annotations

SYNC_API_BASE_PATH = "/api/sync/v1"

SYNC_ENDPOINTS: dict[str, str] = {
    "entity_search": "GET /api/sync/v1/entities/search",
    "entity_events": "GET /api/sync/v1/entities/{entity_id}/events",
    "events_feed": "GET /api/sync/v1/events/feed",
    "entity_relations": "GET /api/sync/v1/entities/{entity_id}/relations",
}

CURSOR_FORMAT = "base64url_json_v1"
CURSOR_SORT_ORDER: tuple[str, ...] = ("ingested_at:asc", "ku_id:asc")

EVENTS_LIMIT_MIN = 1
EVENTS_LIMIT_DEFAULT = 100
EVENTS_LIMIT_MAX = 200
FEED_MAX_ENTITY_IDS = 100

RELATIONS_LIMIT_MIN = 1
RELATIONS_LIMIT_DEFAULT = 100
RELATIONS_LIMIT_MAX = 500

ENTITY_SEARCH_LIMIT_MIN = 1
ENTITY_SEARCH_LIMIT_DEFAULT = 10
ENTITY_SEARCH_LIMIT_MAX = 50
ENTITY_SEARCH_OFFSET_MAX = 500
ENTITY_SEARCH_QUERY_MAX_LEN = 100

RELATION_DIRECTIONS: tuple[str, ...] = ("both", "outgoing", "incoming")

SYNC_ERROR_CODES: tuple[str, ...] = (
    "INVALID_CURSOR",
    "INVALID_TIME_RANGE",
    "INVALID_EVENT_TYPE",
    "INVALID_RELATION_TYPE",
    "INVALID_QUERY",
    "INVALID_ENTITY_TYPE",
    "TOO_MANY_ENTITIES",
    "ENTITY_NOT_FOUND",
    "VALIDATION_ERROR",
    "UNAUTHORIZED",
    "RATE_LIMITED",
    "LANE_OVERLOADED",
    "GRAPH_UNAVAILABLE",
    "STORAGE_UNAVAILABLE",
    "INTERNAL_ERROR",
)
