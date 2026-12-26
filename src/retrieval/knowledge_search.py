"""
Knowledge-centric two-route retrieval over KnowledgeUnit, Entity, and EventCluster.

Routes (the "clean retrieval" contract):
  Entity route: entity resolution → event-cluster recall (strict, any-participant)
                → time/label filters → semantic hard filter (dense threshold)
                → reranker precision re-rank
  Text route:   hybrid recall (BM25 ∥ dense, always parallel) → time/label filters
                → reranker precision re-rank

COMPARATIVE_ANALYSIS and ENTITY_TIMELINE keep dedicated strategies (quota
balance / month bucketing) and are exempt from reranking by design: a
comparison query carries no comparison axis, and timeline order is temporal.
"""

from __future__ import annotations

import logging
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime

from src.entities import (
    Entity,
    EntityRepository,
    EntityResolver,
    build_entity_name_variants,
)
from src.event_merging import EventCluster, EventClusterRepository, EventMerger
from src.schemas.query import IntentType, StructuredQuery
from src.knowledge_base import (
    KnowledgeUnit,
    KnowledgeUnitRepository,
)
from src.knowledge_extractor import KnowledgeExtractor
from src.retrieval.reranker import RerankProvider, try_create_reranker
from src.retrieval.scoring import INTENT_PROFILES, ScoringProfile
from src.retrieval.vector_index import VectorIndex, build_embedding_text

logger = logging.getLogger(__name__)


@dataclass
class KnowledgeSearchRequest:
    structured_query: StructuredQuery
    top_k: int = 20


@dataclass
class KnowledgeSearchResult:
    knowledge_units: list[KnowledgeUnit]
    entities: list[Entity]
    event_clusters: list[EventCluster]
    total_count: int
    bm25_count: int = 0
    applied_filters: dict[str, object] = field(default_factory=dict)
    hit_scores: dict[str, dict[str, object]] = field(default_factory=dict)
    retrieval_path: str = "hybrid"
    warnings: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "knowledge_units": [unit.model_dump(mode="json") for unit in self.knowledge_units],
            "entities": [entity.model_dump(mode="json") for entity in self.entities],
            "event_clusters": [cluster.model_dump(mode="json") for cluster in self.event_clusters],
            "total_count": self.total_count,
            "retrieval": {
                "retrieval_mode": self.retrieval_path,
                "bm25_count": self.bm25_count,
                "applied_filters": self.applied_filters,
                "hit_scores": self.hit_scores,
                "warnings": self.warnings,
            },
        }


class KnowledgeSearcher:
    """Search the normalized knowledge store via multi-path retrieval."""

    def __init__(
        self,
        db_path: str = "data/news.db",
        extractor: KnowledgeExtractor | None = None,
        reranker: RerankProvider | None = None,
        *,
        online: bool | None = None,
    ):
        use_online = (
            online
            if online is not None
            else os.environ.get("KNOWLEDGE_SERVE_MODE", "") == "1"
        )
        self.units = KnowledgeUnitRepository(db_path)
        self.entities = EntityRepository(db_path)
        self.clusters = EventClusterRepository(
            db_path,
            knowledge_units=self.units,
        )
        self.extractor = extractor or KnowledgeExtractor()
        self.entity_resolver = EntityResolver(self.entities)
        self.clusterer = EventMerger(
            self.clusters,
            knowledge_units=self.units,
        )
        # Reranker: injected for tests, auto-created from SILICONFLOW_* env.
        # None (unset config / KNOWLEDGE_RERANK_DISABLED=1) is a supported
        # degraded mode — weighted-fusion ordering is used, with an explicit
        # warning surfaced per query (no silent degradation).
        self.reranker: RerankProvider | None = (
            reranker if reranker is not None else try_create_reranker(online=use_online)
        )
        # Dense retrieval (optional — graceful degradation, warned per query)
        self._vector_index: VectorIndex | None = None
        try:
            from src.retrieval.embedding import EmbeddingProvider, OpenAICompatEmbedding
            from src.retrieval.vector_index import VectorIndex as _VI

            provider: EmbeddingProvider = OpenAICompatEmbedding(online=use_online)
            if use_online:
                from src.retrieval.resilience import CachedEmbeddingProvider

                raw_max = os.environ.get("EMBEDDING_CACHE_MAXSIZE", "4096").strip()
                try:
                    cache_max = int(raw_max) if raw_max else 4096
                    if cache_max < 1:
                        cache_max = 4096
                except ValueError:
                    cache_max = 4096
                provider = CachedEmbeddingProvider(provider, maxsize=cache_max)
            idx = _VI(db_path, provider)
            if idx.is_available():
                self._vector_index = idx
                logger.info("Dense retrieval enabled (%d vectors)", idx.indexed_count())
            else:
                closer = getattr(provider, "close", None)
                if callable(closer):
                    closer()
                logger.info(
                    "Vector index empty — run 'knowledge-cli index-vectors' to build"
                )
        except Exception:
            logger.info("Dense retrieval unavailable (no embedding config or empty index)")

    def close(self) -> None:
        """Release owned HTTP connection pools (reranker / online embedding)."""
        if self.reranker is not None:
            closer = getattr(self.reranker, "close", None)
            if callable(closer):
                closer()
        if self._vector_index is not None:
            prov = getattr(self._vector_index, "_provider", None)
            closer = getattr(prov, "close", None)
            if callable(closer):
                closer()

    # ------------------------------------------------------------------
    # Main entry point: intent-dispatched search
    # ------------------------------------------------------------------

    def search(self, request: KnowledgeSearchRequest) -> KnowledgeSearchResult:
        query = request.structured_query
        if query.intent == IntentType.COMPARATIVE_ANALYSIS:
            return self._search_comparative(request)
        if query.intent == IntentType.ENTITY_TIMELINE:
            return self._search_timeline(request)
        return self._dispatch_routes(request)

    def _dispatch_routes(
        self, request: KnowledgeSearchRequest
    ) -> KnowledgeSearchResult:
        """Two-route dispatch: entity route when entities resolve, text route otherwise."""
        query = request.structured_query
        matched_entities = self.entities.find_by_names(query.entities)
        if matched_entities:
            return self._search_entity_route(request, matched_entities)
        return self._search_text_route(request, matched_entities)

    # ------------------------------------------------------------------
    # Entity route: entity → events → time/label → semantic filter → rerank
    # ------------------------------------------------------------------

    def _search_entity_route(
        self,
        request: KnowledgeSearchRequest,
        matched_entities: list[Entity],
    ) -> KnowledgeSearchResult:
        query = request.structured_query
        entity_ids = [e.entity_id for e in matched_entities]
        time_range = self._serialize_time_range(query)
        event_types = self._expand_event_types(query)

        # 1. Strict event-first recall: KUs only from clusters where any
        #    queried entity participates (via cluster_entity_map).
        clusters = self.clusters.find_by_entity_ids(
            entity_ids, cluster_types=event_types, time_range=time_range
        )
        ku_ids: list[str] = []
        seen: set[str] = set()
        for cluster in clusters:
            for kid in cluster.member_ku_ids:
                if kid not in seen:
                    seen.add(kid)
                    ku_ids.append(kid)

        # Guardrail: cluster holes (stale map, unclustered KUs) would silently
        # shrink recall — fall back to direct entity-id lookup to top up.
        event_recall = "clusters" if ku_ids else "fallback_direct"
        if len(ku_ids) < request.top_k:
            direct = self.units.find_by_entity_ids(
                entity_ids,
                time_range=time_range,
                event_types=event_types,
                limit=max(request.top_k * 5, request.top_k),
            )
            if direct:
                event_recall = "clusters+direct" if ku_ids else "fallback_direct"
                for kid in direct:
                    if kid not in seen:
                        seen.add(kid)
                        ku_ids.append(kid)

        if not ku_ids:
            # Entity resolved but nothing reachable — degrade to the text route
            # with entity-scoped BM25 (mirrors the old relaxation behaviour).
            return self._search_text_route(request, matched_entities)

        # 2. Time/label hard filter on hydrated KUs (SQL-level pushdown already
        #    applied on the direct branch; cluster members are filtered here).
        all_units = self.units.get_by_ids(ku_ids)
        units = self._filter_candidates(all_units, query)
        if not units:
            result = self._empty_result(request, matched_entities)
            result.retrieval_path = "entity_events"
            return result

        # 3. Semantic hard filter: drop candidates whose dense similarity to
        #    the query is below threshold; backfill up to top_k when the cut
        #    is too aggressive (protects recall, warns nothing — by design).
        query_text = query.original_query or " ".join(query.entities)
        dense_scores: dict[str, float] = {}
        semantic_filter = "skipped_no_index"
        route_warnings: list[dict[str, str]] = []
        if self._vector_index is not None and query_text.strip():
            try:
                dense_scores = self._vector_index.score_ids(
                    query_text, [u.ku_id for u in units]
                )
            except Exception as exc:
                # Semantic scoring is an enhancement, never a hard dependency:
                # degrade explicitly (marker + warning) instead of failing the
                # whole entity search.
                logger.warning("Semantic scoring failed: %s", exc)
                semantic_filter = "skipped_error"
                route_warnings.append({
                    "code": "SEMANTIC_FILTER_SKIPPED",
                    "message": f"语义打分失败，已跳过硬过滤: {exc}",
                })
                dense_scores = {}
            if dense_scores:
                threshold = float(os.environ.get("SEMANTIC_FILTER_THRESHOLD", "0.30"))
                kept = [u for u in units if dense_scores.get(u.ku_id, -1.0) >= threshold]
                if len(kept) >= request.top_k:
                    units = kept
                    semantic_filter = "applied"
                else:
                    # Backfill the best of the dropped ones, by dense score.
                    dropped = sorted(
                        (u for u in units if dense_scores.get(u.ku_id, -1.0) < threshold),
                        key=lambda u: dense_scores.get(u.ku_id, -1.0),
                        reverse=True,
                    )
                    units = kept + dropped[: request.top_k - len(kept)]
                    semantic_filter = "applied_backfilled"
            elif semantic_filter != "skipped_error":
                semantic_filter = "skipped_no_vectors"

        hits = [(u.ku_id, -1.0) for u in units]

        result = self._build_ranked_result(
            request=request,
            bm25_hits=hits,
            matched_entities=matched_entities,
            dense_scores=dense_scores,
            profile=INTENT_PROFILES.get(query.intent),
            route_label="entity_events",
        )
        result.applied_filters["event_recall"] = event_recall
        result.applied_filters["semantic_filter"] = semantic_filter
        result.warnings.extend(route_warnings)
        return result

    # ------------------------------------------------------------------
    # Text route: hybrid BM25 + dense → time/label → rerank
    # ------------------------------------------------------------------

    def _search_text_route(
        self,
        request: KnowledgeSearchRequest,
        matched_entities: list[Entity],
    ) -> KnowledgeSearchResult:
        query = request.structured_query
        time_range = self._serialize_time_range(query)

        # 1. Hybrid recall — BM25 and dense ALWAYS run in parallel.
        bm25_hits = self._bm25_search(query, matched_entities)
        dense_scores, dense_warnings = self._dense_search(query)
        existing_ids = {kid for kid, _ in bm25_hits}
        hits = list(bm25_hits) + [
            (kid, 0.0) for kid in dense_scores if kid not in existing_ids
        ]

        if not hits:
            # Pure time-range fallback: no entities, no search terms,
            # but user specified a time range — return recent KUs.
            if time_range:
                time_ku_ids = self.units.find_by_time_range(
                    time_range, limit=max(request.top_k * 5, request.top_k)
                )
                if time_ku_ids:
                    hits = [(kid, 0.0) for kid in time_ku_ids]

        if not hits:
            result = self._empty_result(request, matched_entities)
            result.retrieval_path = "no_results"
            if dense_warnings:
                result.warnings.extend(dense_warnings)
                result.applied_filters["dense_retrieval"] = "degraded"
            return result

        pure_time = not query.entities and not query.original_query.strip() and bool(time_range)
        result = self._build_ranked_result(
            request=request,
            bm25_hits=hits,
            matched_entities=matched_entities,
            dense_scores=dense_scores,
            profile=INTENT_PROFILES.get(query.intent),
            route_label="time_range" if pure_time else "hybrid",
        )
        if dense_warnings:
            result.warnings.extend(dense_warnings)
            result.applied_filters["dense_retrieval"] = "degraded"
        return result

    # ------------------------------------------------------------------
    # Dense retrieval helper
    # ------------------------------------------------------------------

    def _dense_search(
        self, query: StructuredQuery
    ) -> tuple[dict[str, float], list[dict[str, str]]]:
        """Run dense retrieval if available.

        Returns ``(ku_id -> cosine_similarity, warnings)``. Degrades explicitly
        with ``DENSE_RETRIEVAL_DEGRADED`` on failure (including circuit open)
        so upstream caches never store degraded/empty results as healthy.
        """
        if self._vector_index is None:
            return {}, []
        try:
            query_text = query.original_query or " ".join(query.entities)
            if not query_text.strip():
                return {}, []
            hits = self._vector_index.search(query_text, top_k=60)
            return {kid: sim for kid, sim in hits}, []
        except Exception as exc:
            logger.warning("Dense retrieval failed: %s", exc)
            return {}, [
                {
                    "code": "DENSE_RETRIEVAL_DEGRADED",
                    "message": f"向量检索不可用，已降级为 BM25: {exc}",
                }
            ]

    def _bm25_search(
        self,
        query: StructuredQuery,
        matched_entities: list[Entity],
    ) -> list[tuple[str, float]]:
        """BM25 text search with two-stage broadening."""
        time_range = self._serialize_time_range(query)
        event_types = self._expand_event_types(query)
        candidate_limit = 60

        entity_id_filter = [e.entity_id for e in matched_entities] or None
        fts_query = self._build_fts_query(query, matched_entities)
        if fts_query.strip():
            hits = self.units.search_bm25(
                fts_query,
                top_k=candidate_limit,
                time_range=time_range,
                event_types=event_types,
                entity_ids=entity_id_filter,
            )
            if hits:
                return hits

        broad_query = self._build_text_only_fts_query(query)
        if broad_query.strip():
            return self.units.search_bm25(
                broad_query,
                top_k=candidate_limit,
                time_range=time_range,
                event_types=event_types,
            )
        return []

    # ------------------------------------------------------------------
    # Intent-specific strategies
    # ------------------------------------------------------------------

    def _search_comparative(
        self, request: KnowledgeSearchRequest
    ) -> KnowledgeSearchResult:
        """Balanced retrieval for A vs B comparison.

        First-principles: a comparison query carries only entity names — no
        comparison axis (financials? market share? technology?). The retrieval
        layer therefore cannot judge which KU is "more comparative"; that is the
        agent's job. Its sole responsibility here is *fair recall*: every named
        entity gets an equal share of the result slots, so neither side buries
        the other.

        Strategy: per-entity recall → co-occurrence first → round-robin by
        entity bucket → recency within each bucket. No coverage bonus, no
        semantic comparison scoring — those need information the query does
        not carry.
        """
        query = request.structured_query
        if len(query.entities) < 2:
            return self._dispatch_routes(request)

        profile = INTENT_PROFILES.get(query.intent)
        time_range = self._serialize_time_range(query)
        event_types = self._expand_event_types(query)

        # Per-entity recall — keep each entity's candidate pool SEPARATE so the
        # merge step can enforce balance. ku_ownership[ku_id] = {entity indices
        # that recalled this KU}; a KU recalled by >1 entity is a co-occurrence.
        ku_ownership: dict[str, set[int]] = {}
        bm25_scores: dict[str, float] = {}
        all_matched: list[Entity] = []

        for idx, entity_name in enumerate(query.entities):
            matched = self.entities.find_by_names([entity_name])
            all_matched.extend(matched)
            eids = [e.entity_id for e in matched]
            if eids:
                ku_ids = self.units.find_by_entity_ids(
                    eids,
                    time_range=time_range,
                    event_types=event_types,
                    limit=request.top_k * 3,
                )
                hits = [(kid, -1.0) for kid in ku_ids]
            else:
                fts = self._build_fts_query_for_terms([entity_name, query.original_query])
                hits = self.units.search_bm25(
                    fts, top_k=request.top_k * 3,
                    time_range=time_range,
                    event_types=event_types,
                ) if fts.strip() else []

            for kid, score in hits:
                ku_ownership.setdefault(kid, set()).add(idx)
                bm25_scores[kid] = min(bm25_scores.get(kid, 0.0), score)

        if not ku_ownership:
            return self._dispatch_routes(request)

        hits = [(kid, bm25_scores[kid]) for kid in ku_ownership]
        result = self._build_ranked_result_comparative(
            request=request,
            bm25_hits=hits,
            ku_ownership=ku_ownership,
            matched_entities=all_matched,
            profile=profile,
        )
        result.retrieval_path = "comparative"
        return result

    def _search_timeline(
        self, request: KnowledgeSearchRequest
    ) -> KnowledgeSearchResult:
        """Timeline search — temporal bucketing for even coverage."""
        query = request.structured_query
        profile = INTENT_PROFILES.get(query.intent)
        matched_entities = self.entities.find_by_names(query.entities)
        entity_ids = [e.entity_id for e in matched_entities]
        time_range = self._serialize_time_range(query)
        event_types = self._expand_event_types(query)

        if not entity_ids:
            return self._search_text_route(request, matched_entities)

        # Get all candidates with amplified limit
        ku_ids = self.units.find_by_entity_ids(
            entity_ids,
            time_range=time_range,
            event_types=event_types,
            limit=max(request.top_k * 5, 100),
        )

        if not ku_ids:
            return self._search_text_route(request, matched_entities)

        # Bucket by month for temporal coverage
        all_units = self.units.get_by_ids(ku_ids)
        units = self._filter_candidates(all_units, query)
        buckets: dict[str, list[KnowledgeUnit]] = defaultdict(list)
        for unit in units:
            anchor = self._unit_anchor(unit)
            month_key = anchor.strftime("%Y-%m")
            buckets[month_key].append(unit)

        # Select top N per bucket, sorted by recency within bucket
        per_bucket = max(request.top_k // max(len(buckets), 1), 2)
        selected_units: list[KnowledgeUnit] = []
        for month_key in sorted(buckets.keys(), reverse=True):
            bucket_units = buckets[month_key]
            bucket_units.sort(key=lambda u: self._unit_anchor(u), reverse=True)
            selected_units.extend(bucket_units[:per_bucket])

        selected_units.sort(key=lambda u: self._unit_anchor(u), reverse=True)
        selected_units = selected_units[:request.top_k]

        # Build result using entity scoring
        matched_entity_ids = {e.entity_id for e in matched_entities}
        hit_scores: dict[str, dict[str, object]] = {}
        for unit in selected_units:
            score, meta = self._score_final_hit(
                unit, query, -1.0,
                matched_entity_ids=matched_entity_ids,
                dense_score=0.0,
                profile=profile,
            )
            hit_scores[unit.ku_id] = meta

        selected_entity_ids = {
            entity.entity_id
            for unit in selected_units
            for entity in unit.entities
            if entity.entity_id
        } | matched_entity_ids
        selected_cluster_ids = {
            unit.cluster_id for unit in selected_units if unit.cluster_id
        }

        result_entities = self.entities.get_by_ids(selected_entity_ids)
        cluster_lookup_ids = matched_entity_ids if matched_entity_ids else selected_entity_ids
        related_clusters = self.clusters.find_related(
            primary_entity_ids=cluster_lookup_ids,
            cluster_types=self._expand_event_types(query),
            time_range=time_range,
        )
        related_cluster_ids = {c.cluster_id for c in related_clusters}
        result_clusters = self.clusters.get_by_ids(
            list(selected_cluster_ids | related_cluster_ids)
        )

        return KnowledgeSearchResult(
            knowledge_units=selected_units,
            entities=result_entities,
            event_clusters=result_clusters,
            total_count=len(units),
            bm25_count=len(units),
            applied_filters=self._build_applied_filters(query, matched_entities),
            hit_scores=hit_scores,
            retrieval_path="timeline",
        )

    def _empty_result(
        self,
        request: KnowledgeSearchRequest,
        matched_entities: list[Entity],
    ) -> KnowledgeSearchResult:
        return KnowledgeSearchResult(
            knowledge_units=[],
            entities=matched_entities,
            event_clusters=[],
            total_count=0,
            applied_filters=self._build_applied_filters(
                request.structured_query,
                matched_entities,
            ),
        )

    def _build_ranked_result(
        self,
        *,
        request: KnowledgeSearchRequest,
        bm25_hits: list[tuple[str, float]],
        matched_entities: list[Entity],
        dense_scores: dict[str, float] | None = None,
        profile: ScoringProfile | None = None,
        route_label: str = "hybrid",
    ) -> KnowledgeSearchResult:
        candidate_ids = [ku_id for ku_id, _ in bm25_hits]
        if not candidate_ids:
            return self._empty_result(request, matched_entities)

        all_units = self.units.get_by_ids(candidate_ids)
        filtered_units = self._filter_candidates(all_units, request.structured_query)
        unit_map = {unit.ku_id: unit for unit in filtered_units}
        bm25_lookup = dict(bm25_hits)
        ranked_hits: list[tuple[float, KnowledgeUnit, dict[str, object]]] = []
        matched_entity_ids = {entity.entity_id for entity in matched_entities}
        dense = dense_scores or {}

        for ku_id in candidate_ids:
            unit = unit_map.get(ku_id)
            if unit is None:
                continue
            final_score, metadata = self._score_final_hit(
                unit,
                request.structured_query,
                bm25_lookup.get(ku_id, 0.0),
                matched_entity_ids=matched_entity_ids,
                dense_score=dense.get(ku_id, 0.0),
                profile=profile,
            )
            ranked_hits.append((final_score, unit, metadata))

        ranked_hits.sort(
            key=lambda item: (
                item[0],
                self._unit_anchor(item[1]).timestamp(),
                item[1].ku_id,
            ),
            reverse=True,
        )

        # Precision re-rank of the fused top pool, then cluster diversification
        # (post-rerank, so a high-scored event still cannot flood top-K).
        reranked, rerank_warnings = self._apply_rerank(request, ranked_hits)
        ranked_hits = self._diversify_by_cluster(ranked_hits)
        selected = ranked_hits[: request.top_k]
        selected_units = [unit for _, unit, _ in selected]
        selected_unit_ids = [unit.ku_id for unit in selected_units]
        selected_entity_ids = {
            entity.entity_id
            for unit in selected_units
            for entity in unit.entities
            if entity.entity_id
        } | matched_entity_ids
        selected_cluster_ids = {
            unit.cluster_id for unit in selected_units if unit.cluster_id
        }

        selected_entities = self.entities.get_by_ids(selected_entity_ids)
        # Only use query-matched entities for cluster lookup to avoid
        # over-expansion from tangential entities in top KUs.
        cluster_lookup_ids = matched_entity_ids if matched_entity_ids else selected_entity_ids
        related_clusters = self.clusters.find_related(
            primary_entity_ids=cluster_lookup_ids,
            cluster_types=self._expand_event_types(request.structured_query),
            time_range=self._serialize_time_range(request.structured_query),
        )
        related_cluster_ids = {cluster.cluster_id for cluster in related_clusters}
        selected_clusters = self.clusters.get_by_ids(list(selected_cluster_ids | related_cluster_ids))

        hit_scores = {
            unit.ku_id: metadata
            for _, unit, metadata in selected
        }
        return KnowledgeSearchResult(
            knowledge_units=selected_units,
            entities=selected_entities,
            event_clusters=selected_clusters,
            total_count=len(ranked_hits),
            bm25_count=len(bm25_hits),
            applied_filters=self._build_applied_filters(
                request.structured_query,
                matched_entities,
            ),
            hit_scores=hit_scores,
            retrieval_path=route_label + ("+rerank" if reranked else ""),
            warnings=rerank_warnings,
        )

    def _apply_rerank(
        self,
        request: KnowledgeSearchRequest,
        ranked_hits: list[tuple[float, KnowledgeUnit, dict[str, object]]],
    ) -> tuple[bool, list[dict[str, str]]]:
        """Reorder the fused top pool via the reranker, in place.

        Returns (applied, warnings). Degraded modes are explicit, never silent:
        - no reranker configured → (False, []) — unconfigured is a deployment
          choice, logged at startup; fused order stands.
        - reranker call failed → (False, [RERANKER_DEGRADED warning]) — the
          fallback ordering is surfaced to the caller per query.
        """
        if self.reranker is None or not ranked_hits:
            return False, []
        query = request.structured_query
        query_text = query.original_query or " ".join(query.entities)
        if not query_text.strip():
            return False, []

        pool_n = int(os.environ.get("RERANK_POOL_N", "50"))
        pool = ranked_hits[:pool_n]
        documents = [build_embedding_text(unit) for _, unit, _ in pool]
        try:
            ranked = self.reranker.rerank(query_text, documents)
        except Exception as exc:
            logger.warning("Reranker failed, keeping fused order: %s", exc)
            for _, _, metadata in pool:
                metadata["rerank_degraded"] = True
            return False, [{
                "code": "RERANKER_DEGRADED",
                "message": f"重排服务调用失败，已降级为融合分数排序: {exc}",
            }]

        # Score-index map; entries missing from the response keep relative
        # fused order after the reranked ones.
        score_by_pos = {idx: score for idx, score in ranked}
        order = sorted(
            range(len(pool)),
            key=lambda i: (-score_by_pos.get(i, float("-inf")), i),
        )
        for i in order:
            score = score_by_pos.get(i)
            if score is not None:
                component_scores = pool[i][2]["component_scores"]
                if isinstance(component_scores, dict):
                    component_scores["rerank_score"] = score  # type: ignore[index]
        ranked_hits[:] = [pool[i] for i in order] + ranked_hits[pool_n:]
        return True, []

    def _build_ranked_result_comparative(
        self,
        *,
        request: KnowledgeSearchRequest,
        bm25_hits: list[tuple[str, float]],
        ku_ownership: dict[str, set[int]],
        matched_entities: list[Entity],
        dense_scores: dict[str, float] | None = None,
        profile: ScoringProfile | None = None,
    ) -> KnowledgeSearchResult:
        """Build ranked result for COMPARATIVE_ANALYSIS via balanced recall.

        A comparison query carries no comparison axis, so the layer does not
        attempt to score "comparative relevance". Instead it enforces fair
        coverage:

          1. Co-occurrence KUs (recalled for >1 entity) go first — these are the
             rare genuine "both sides in one statement" items.
          2. Remaining slots are filled round-robin across the per-entity
             buckets so each named entity keeps an equal share of the result,
             preventing the entity with more KUs from burying the other.
          3. Within each bucket, order by recency.

        Scores from ``_score_final_hit`` are still computed for metadata
        (component_scores), but they no longer drive the final order — that is
        intentional: without a comparison axis in the query, score differences
        across entities are not comparable.
        """
        candidate_ids = [ku_id for ku_id, _ in bm25_hits]
        if not candidate_ids:
            return self._empty_result(request, matched_entities)

        all_units = self.units.get_by_ids(candidate_ids)
        filtered_units = self._filter_candidates(all_units, request.structured_query)
        unit_map = {unit.ku_id: unit for unit in filtered_units}
        bm25_lookup = dict(bm25_hits)
        matched_entity_ids = {entity.entity_id for entity in matched_entities}
        dense = dense_scores or {}
        profile = profile or ScoringProfile()

        # Partition candidates: co-occurrence vs per-entity-exclusive.
        co_occurrence: list[KnowledgeUnit] = []
        per_entity: dict[int, list[KnowledgeUnit]] = defaultdict(list)
        for ku_id in candidate_ids:
            unit = unit_map.get(ku_id)
            if unit is None:
                continue
            owners = ku_ownership.get(ku_id, set())
            if len(owners) > 1:
                co_occurrence.append(unit)
            else:
                # Assign to the single entity that recalled it
                idx = next(iter(owners)) if owners else -1
                per_entity[idx].append(unit)

        # Sort each bucket by recency (newest first)
        co_occurrence.sort(key=lambda u: self._unit_anchor(u), reverse=True)
        for idx in per_entity:
            per_entity[idx].sort(key=lambda u: self._unit_anchor(u), reverse=True)

        # Round-robin merge: co-occurrence first, then alternate entity buckets
        # until top_k is reached. Once a bucket is exhausted, the others keep
        # filling so no slot is wasted — but earlier slots are balanced.
        n_entities = len(per_entity)
        entity_order = sorted(per_entity.keys())
        cursors: dict[int, int] = {idx: 0 for idx in entity_order}
        co_cursor = 0
        selected_units: list[KnowledgeUnit] = []
        seen: set[str] = set()

        # Pass 1: co-occurrence KUs first (genuine multi-entity statements)
        for unit in co_occurrence:
            if len(selected_units) >= request.top_k:
                break
            if unit.ku_id not in seen:
                selected_units.append(unit)
                seen.add(unit.ku_id)

        # Pass 2: round-robin across entity buckets
        while len(selected_units) < request.top_k:
            progressed = False
            for idx in entity_order:
                if len(selected_units) >= request.top_k:
                    break
                bucket = per_entity[idx]
                cur = cursors[idx]
                if cur < len(bucket):
                    unit = bucket[cur]
                    if unit.ku_id not in seen:
                        selected_units.append(unit)
                        seen.add(unit.ku_id)
                    cursors[idx] = cur + 1
                    progressed = True
            if not progressed:
                break  # all buckets exhausted

        # Cluster diversification still applies — comparisons benefit from not
        # repeating the same event repeatedly for one side.
        selected_tuples: list[tuple[float, KnowledgeUnit, dict[str, object]]] = []
        for unit in selected_units:
            score, metadata = self._score_final_hit(
                unit,
                request.structured_query,
                bm25_lookup.get(unit.ku_id, 0.0),
                matched_entity_ids=matched_entity_ids,
                dense_score=dense.get(unit.ku_id, 0.0),
                profile=profile,
            )
            owners = ku_ownership.get(unit.ku_id, set())
            if isinstance(metadata.get("component_scores"), dict) and len(owners) > 1:
                metadata["component_scores"]["co_occurrence"] = True  # type: ignore[index]
            metadata["entities_covered"] = sorted(owners)  # type: ignore[index]
            selected_tuples.append((score, unit, metadata))

        selected_tuples = self._diversify_by_cluster(selected_tuples)
        selected_units = [unit for _, unit, _ in selected_tuples]

        selected_entity_ids = {
            entity.entity_id
            for unit in selected_units
            for entity in unit.entities
            if entity.entity_id
        } | matched_entity_ids
        selected_cluster_ids = {
            unit.cluster_id for unit in selected_units if unit.cluster_id
        }

        selected_entities = self.entities.get_by_ids(selected_entity_ids)
        cluster_lookup_ids = matched_entity_ids if matched_entity_ids else selected_entity_ids
        related_clusters = self.clusters.find_related(
            primary_entity_ids=cluster_lookup_ids,
            cluster_types=self._expand_event_types(request.structured_query),
            time_range=self._serialize_time_range(request.structured_query),
        )
        related_cluster_ids = {cluster.cluster_id for cluster in related_clusters}
        selected_clusters = self.clusters.get_by_ids(list(selected_cluster_ids | related_cluster_ids))

        hit_scores = {
            unit.ku_id: metadata
            for _, unit, metadata in selected_tuples
        }
        return KnowledgeSearchResult(
            knowledge_units=selected_units,
            entities=selected_entities,
            event_clusters=selected_clusters,
            total_count=len(selected_tuples),
            bm25_count=len(bm25_hits),
            applied_filters=self._build_applied_filters(
                request.structured_query,
                matched_entities,
            ),
            hit_scores=hit_scores,
        )

    def _build_fts_query(
        self,
        query: StructuredQuery,
        matched_entities: list[Entity],
    ) -> str:
        terms: list[str] = []
        for token in self._tokenize_query(query.original_query.lower()):
            terms.append(token)
        for entity in matched_entities:
            for name in [entity.canonical_name, *entity.aliases]:
                terms.extend(self._tokenize_query(name.lower()))
                if name.strip():
                    terms.append(self._quote_fts_phrase(name.strip()))
        for event_type in query.filters.event_types or []:
            terms.extend(self._tokenize_query(event_type.lower()))
        unique_terms = list(dict.fromkeys(term for term in terms if term))
        return " OR ".join(unique_terms)

    def _build_text_only_fts_query(self, query: StructuredQuery) -> str:
        """FTS query using only original query terms (no entity names)."""
        terms: list[str] = []
        for token in self._tokenize_query(query.original_query.lower()):
            terms.append(token)
        for entity_name in query.entities:
            terms.extend(self._tokenize_query(entity_name.lower()))
            if entity_name.strip():
                terms.append(self._quote_fts_phrase(entity_name.strip()))
        for event_type in query.filters.event_types or []:
            terms.extend(self._tokenize_query(event_type.lower()))
        unique_terms = list(dict.fromkeys(term for term in terms if term))
        return " OR ".join(unique_terms)

    def _build_fts_query_for_terms(self, terms: list[str]) -> str:
        """Build FTS query from raw term strings."""
        parts: list[str] = []
        for term in terms:
            tokens = self._tokenize_query(term.lower())
            parts.extend(tokens)
            # Only add phrase quotes for non-Chinese terms (FTS5 unicode61 doesn't handle CJK phrases well)
            if term.strip() and not re.search(r"[一-鿿]", term.strip()):
                parts.append(self._quote_fts_phrase(term.strip()))
        unique = list(dict.fromkeys(p for p in parts if p))
        return " OR ".join(unique)

    def _expand_event_types(self, query: StructuredQuery) -> list[str] | None:
        event_types = query.filters.event_types or None
        if event_types:
            from src.retrieval.event_type_mapping import expand_event_types
            event_types = expand_event_types(event_types)
        return event_types

    def _score_final_hit(
        self,
        unit: KnowledgeUnit,
        query: StructuredQuery,
        bm25_score: float,
        *,
        matched_entity_ids: set[str],
        dense_score: float = 0.0,
        profile: ScoringProfile | None = None,
    ) -> tuple[float, dict[str, object]]:
        p = profile or ScoringProfile()
        component_scores: dict[str, float] = {
            "bm25_score": bm25_score,
            "dense_score": dense_score,
        }
        final_score = 0.0

        # Entity-ID match (highest priority)
        unit_entity_ids = {
            entity.entity_id for entity in unit.entities if entity.entity_id
        }
        if matched_entity_ids and unit_entity_ids & matched_entity_ids:
            component_scores["entity_bonus"] = p.entity_bonus
            final_score += p.entity_bonus

        # Dense semantic score
        if dense_score > 0:
            weighted = dense_score * p.dense_weight
            component_scores["dense_weighted"] = weighted
            final_score += weighted

        # Event type match — compare against the expanded synonym set, not the
        # raw user input. filters.event_types holds the original terms (e.g.
        # Chinese "减持"); unit.unit_type is the canonical DB value (e.g.
        # "shareholding_change"). Without expansion the bonus never fires.
        expanded_event_types = self._expand_event_types(query)
        if expanded_event_types and unit.unit_type in expanded_event_types:
            component_scores["event_type_bonus"] = p.event_type_bonus
            final_score += p.event_type_bonus

        # BM25 text score (normalize negative to positive)
        if bm25_score < 0:
            bm25_pos = min(-bm25_score * p.bm25_weight, p.bm25_cap)
            component_scores["bm25_weighted"] = bm25_pos
            final_score += bm25_pos

        recency_bonus = (
            self._unit_anchor(unit).timestamp() / 10_000_000_000_000
        ) * p.recency_scale
        component_scores["recency_bonus"] = recency_bonus
        final_score += recency_bonus

        metadata = {
            "score": final_score,
            "sources": ["dense" if dense_score > 0 else "bm25"],
            "component_scores": component_scores,
        }
        return final_score, metadata

    def _build_applied_filters(
        self,
        query: StructuredQuery,
        matched_entities: list[Entity],
    ) -> dict[str, object]:
        return {
            "entities": query.entities,
            "matched_entity_ids": [entity.entity_id for entity in matched_entities],
            "time_range": query.time_range.to_dict() if query.time_range else None,
            "event_types": query.filters.event_types or [],
        }

    def _matches_time(self, unit: KnowledgeUnit, query: StructuredQuery) -> bool:
        if query.time_range is None:
            return True
        anchor = self._unit_anchor(unit).date()
        return query.time_range.start <= anchor <= query.time_range.end

    def _serialize_time_range(self, query: StructuredQuery) -> tuple[str, str] | None:
        if query.time_range is None:
            return None
        return (
            query.time_range.start.isoformat(),
            query.time_range.end.isoformat(),
        )

    def _tokenize_query(self, raw_query: str) -> list[str]:
        from src.chinese_text import segment_query

        return segment_query(raw_query)

    def _quote_fts_phrase(self, value: str) -> str:
        return '"' + value.replace('"', '""') + '"'

    def _unit_anchor(self, unit: KnowledgeUnit) -> datetime:
        anchor = unit.time.event_time or unit.time.published_at
        if anchor is None:
            return datetime.min.replace(tzinfo=UTC)
        return anchor

    def _diversify_by_cluster(
        self,
        ranked_hits: list[tuple[float, KnowledgeUnit, dict[str, object]]],
        max_per_cluster: int = 3,
    ) -> list[tuple[float, KnowledgeUnit, dict[str, object]]]:
        """Limit KUs per cluster to ensure diversity in top-K."""
        cluster_counts: dict[str | None, int] = defaultdict(int)
        diversified = []
        for score, unit, meta in ranked_hits:
            cid = unit.cluster_id
            if cid is not None and cluster_counts[cid] >= max_per_cluster:
                continue
            cluster_counts[cid] += 1
            diversified.append((score, unit, meta))
        return diversified

    def _filter_candidates(
        self,
        units: list[KnowledgeUnit],
        query: StructuredQuery,
    ) -> list[KnowledgeUnit]:
        """Enforce time_range and event_types on hydrated KUs in memory."""
        filtered = units
        if query.time_range:
            filtered = [u for u in filtered if self._matches_time(u, query)]
        if query.filters.event_types:
            event_types = self._expand_event_types(query)
            if event_types:
                filtered = [u for u in filtered if u.unit_type in event_types]
        return filtered
