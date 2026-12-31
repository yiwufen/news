"""Pydantic v2 DTOs for the deterministic sync plane (/api/sync/v1/*)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from src.knowledge_base import (
    ConflictStatus,
    EntityRef,
    EvidenceSpan,
    KnowledgeStatus,
    KnowledgeUnitKind,
    RelationHint,
    SourceRef,
    TimeRef,
)
from src.schemas.enums import EntityRoleValue

DirectRelationType = Literal["OWNERSHIP", "GOVERNANCE", "COMMERCIAL", "RISK"]
RelationDirection = Literal["outgoing", "incoming"]
FeedbackLabel = Literal["useful", "noise", "wrong_attribution"]
FeedbackStatus = Literal["pending", "reviewed", "exported", "rejected"]
EntityMatchReason = Literal[
    "secid_exact",
    "identifier_exact",
    "short_name_exact",
    "canonical_exact",
    "cross_lingual_exact",
    "alias_exact",
    "prefix_match",
    "contains_match",
]


class SyncErrorResponse(BaseModel):
    """Unified error response payload for sync endpoints."""

    detail: str
    code: str
    retryable: bool = False


class SyncEntitySummary(BaseModel):
    """Summary of the queried canonical entity."""

    entity_id: str
    canonical_name: str
    short_name: str | None = None
    secid: str | None = None
    entity_type: str | None = None
    aliases: list[str] = Field(default_factory=list)
    identifiers: dict[str, str] = Field(default_factory=dict)


class SyncEventItem(BaseModel):
    """KnowledgeUnit v1 payload enriched with deterministic sync metadata."""

    ku_id: str
    doc_id: str
    unit_kind: KnowledgeUnitKind
    unit_type: str
    summary: str
    entities: list[EntityRef]
    entity_ids: list[str] = Field(default_factory=list)
    source: SourceRef
    evidence: list[EvidenceSpan]
    time: TimeRef
    confidence: float = Field(ge=0.0, le=1.0)
    tags: list[str] = Field(default_factory=list)
    relation_hints: list[RelationHint] = Field(default_factory=list)
    cluster_id: str | None = None
    conflict_status: ConflictStatus
    status: KnowledgeStatus
    ingested_at: str
    updated_at: str | None = None


class EntityEventsResponse(BaseModel):
    """Cursor-paginated event stream for a single entity."""

    entity: SyncEntitySummary
    items: list[SyncEventItem]
    count: int
    limit: int
    has_more: bool
    next_cursor: str | None = None
    sync_cursor: str | None = None
    corpus_version: int


class EventsFeedResponse(BaseModel):
    """Cursor-paginated global or multi-entity event feed."""

    items: list[SyncEventItem]
    count: int
    limit: int
    has_more: bool
    next_cursor: str | None = None
    sync_cursor: str | None = None
    corpus_version: int
    unknown_entity_ids: list[str] = Field(default_factory=list)


class SyncCounterpartEntity(BaseModel):
    """Summary of the counterpart entity at the other end of a direct edge."""

    entity_id: str
    canonical_name: str
    short_name: str | None = None
    secid: str | None = None
    entity_type: str | None = None
    primary_identifier: str | None = None


class SyncRelationItem(BaseModel):
    """Directed structural edge between two entities with KU provenance."""

    relation_type: DirectRelationType
    subtype: str
    direction: RelationDirection
    source_entity_id: str
    target_entity_id: str
    counterpart: SyncCounterpartEntity
    first_seen: str | None = None
    last_seen: str | None = None
    source_ku_ids: list[str] = Field(default_factory=list)
    evidence_count: int
    confidence: float = Field(ge=0.0, le=1.0)


class EntityRelationsResponse(BaseModel):
    """Direct structural relations of a single entity from Neo4j."""

    entity: SyncEntitySummary
    relations: list[SyncRelationItem]
    count: int
    limit: int
    has_more: bool
    corpus_version: int


class EntitySearchItem(BaseModel):
    """Lightweight deterministic entity search candidate."""

    entity_id: str
    canonical_name: str
    short_name: str | None = None
    display_name: str
    secid: str | None = None
    symbol: str | None = None
    market: int | None = None
    entity_type: str | None = None
    aliases: list[str] = Field(default_factory=list)
    identifiers: dict[str, str] = Field(default_factory=dict)
    is_listed: bool = False
    ku_count: int = 0
    match_reason: EntityMatchReason
    score: float


class EntitySearchResponse(BaseModel):
    """Paginated lightweight entity search response."""

    query: str
    items: list[EntitySearchItem]
    count: int
    total: int
    limit: int
    offset: int
    has_more: bool
    corpus_version: int


class FeedbackCreateRequest(BaseModel):
    """Request payload for submitting downstream KU feedback."""

    ku_id: str = Field(min_length=1, max_length=64)
    label: FeedbackLabel
    external_id: str | None = Field(default=None, min_length=1, max_length=128)
    entity_id: str | None = Field(default=None, min_length=1, max_length=64)
    cluster_id: str | None = Field(default=None, min_length=1, max_length=64)
    expected_role: str | None = None
    expected_entity_id: str | None = Field(default=None, min_length=1, max_length=64)
    reason_code: str | None = Field(default=None, max_length=64)
    comment: str | None = Field(default=None, max_length=500)
    source_context: dict[str, Any] = Field(default_factory=dict)
    submitted_at: str | None = None


class FeedbackCreateResponse(BaseModel):
    """Response payload for feedback creation or idempotent replay."""

    feedback_id: str
    ku_id: str
    entity_id: str | None = None
    cluster_id: str | None = None
    label: FeedbackLabel
    expected_role: EntityRoleValue | None = None
    expected_entity_id: str | None = None
    reason_code: str | None = None
    status: FeedbackStatus
    deduplicated: bool = False
    created_at: str


class FeedbackRecordItem(BaseModel):
    """Stored feedback record returned by GET /api/sync/v1/feedback."""

    feedback_id: str
    caller_id: str
    external_id: str | None = None
    ku_id: str
    entity_id: str | None = None
    cluster_id: str | None = None
    label: FeedbackLabel
    expected_role: EntityRoleValue | None = None
    expected_entity_id: str | None = None
    reason_code: str | None = None
    comment: str | None = None
    source_context: dict[str, Any] = Field(default_factory=dict)
    status: FeedbackStatus
    submitted_at: str | None = None
    created_at: str
    exported_at: str | None = None


class FeedbackListResponse(BaseModel):
    """Paginated feedback query response."""

    items: list[FeedbackRecordItem]
    count: int
    total: int
    limit: int
    offset: int
    has_more: bool
    summary_by_label: dict[str, int] = Field(default_factory=dict)
