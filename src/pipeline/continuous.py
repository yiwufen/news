"""Offline continuous pipeline entrypoint."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal

if TYPE_CHECKING:
    from src.entity_master import EntityMasterIndex
    from src.retrieval.vector_index import VectorIndex

from src.entities import (
    Entity,
    EntityEnhancementError,
    EntityRepository,
    EntityResolver,
    is_valid_entity_mention,
)
from src.alias_generator import AliasGenerator
from src.entity_context_filter import filter_relevant_entities
from src.event_merging import EventCluster, EventClusterRepository, EventMerger
from src.knowledge_base import (
    KnowledgeProcessingLogRepository,
    KnowledgeUnit,
    KnowledgeUnitRepository,
    RawDocument,
    RawDocumentRepository,
    adapt_article_to_raw_document,
    bump_corpus_version,
)
from src.knowledge_extractor import KnowledgeExtractor
from src.knowledge_graph_sync import KnowledgeGraphSync
from src.offline_health import TRIP_THRESHOLD, BreakerState, active_monitor, category, observe
from src.pipeline.circuit_breaker import CircuitBreaker, CircuitOpenError
from src.provider_env import AmbiguousProvider
from src.retrieval.indexing import KnowledgeIndexBuilder
from src.vector_coverage import vector_coverage

logger = logging.getLogger(__name__)

ProcessingStage = Literal["extract", "resolve", "cluster", "save", "index", "complete"]


@dataclass
class DocumentProcessingResult:
    """单个文档的处理结果。"""

    doc_id: str
    status: Literal["success", "partial", "failed"]
    failed_stage: ProcessingStage | None
    error_message: str | None
    units: list[KnowledgeUnit] = field(default_factory=list)
    entities: list[Entity] = field(default_factory=list)
    clusters: list[EventCluster] = field(default_factory=list)

    @property
    def knowledge_units_count(self) -> int:
        return len(self.units)

    @property
    def entities_count(self) -> int:
        return len(self.entities)

    @property
    def clusters_count(self) -> int:
        return len(self.clusters)


@dataclass
class BatchProcessingContext:
    """Batch 级别的处理上下文，缓存跨文档共享的数据。"""

    entities_cache: dict[str, Entity] = field(default_factory=dict)
    clusters_cache: dict[str, EventCluster] = field(default_factory=dict)
    cluster_members_cache: dict[str, list[KnowledgeUnit]] = field(default_factory=dict)
    results: list[DocumentProcessingResult] = field(default_factory=list)


@dataclass
class ContinuousRunResult:
    """Result of one continuous run."""

    nodes_created: int
    edges_created: int
    errors: list[str]
    knowledge_units_extracted: int = 0
    knowledge_units_saved: int = 0
    entities_saved: int = 0
    clusters_saved: int = 0
    documents_succeeded: int = 0
    circuit_breaker: BreakerState = field(default_factory=BreakerState)


class ContinuousPipeline:
    """RawDocument -> KnowledgeUnit -> Entity/EventCluster -> graph sync."""

    def __init__(
        self,
        batch_size: int = 10,
        graph_enabled: bool = True,
        incremental: bool = True,
        db_path: str = "data/news.db",
        extractor: KnowledgeExtractor | None = None,
        index_builder: KnowledgeIndexBuilder | None = None,
        vector_index: VectorIndex | None = None,
        embedding_provider: Any | None = None,
        description_generator: Any | None = None,
        alias_generator: Any | None = None,
        market_db_path: str | None = None,
        master_index: EntityMasterIndex | None = None,
    ):
        self.batch_size = batch_size
        self.graph_enabled = graph_enabled
        self.incremental = incremental
        self._db_path = db_path
        self.raw_documents = RawDocumentRepository(db_path)
        self.knowledge_units = KnowledgeUnitRepository(db_path)
        self.entity_repo = EntityRepository(db_path)
        self.cluster_repo = EventClusterRepository(
            db_path,
            knowledge_units=self.knowledge_units,
        )
        self.log_repo = KnowledgeProcessingLogRepository(db_path)
        self.extractor = extractor or KnowledgeExtractor()
        self._embedding_provider = embedding_provider or self._try_create_embedding_provider()
        self._description_generator = (
            description_generator if description_generator is not None
            else self._try_create_description_generator()
        )
        # Shared vector index — same instance for clusterer and index_builder
        self._vector_index = vector_index or self._try_create_vector_index()
        # Circuit breaker shared with the entity resolver: trips after N
        # consecutive enhancement-API failures (e.g. offline-LLM quota
        # exhausted) to stop a cascading outage from producing half-baked,
        # unmatchable entities — the 2026-05 duplicate-entity root cause.
        self._circuit_breaker = CircuitBreaker(failure_threshold=TRIP_THRESHOLD)
        self._master_index = (
            master_index
            if master_index is not None
            else self._try_load_master_index(market_db_path, db_path)
        )
        self.entity_resolver = EntityResolver(
            self.entity_repo,
            embedding_provider=self._embedding_provider,
            description_generator=self._description_generator,
            alias_generator=alias_generator or AliasGenerator(),
            circuit_breaker=self._circuit_breaker,
            master_index=self._master_index,
        )
        self.clusterer = EventMerger(
            self.cluster_repo,
            knowledge_units=self.knowledge_units,
            embedding_provider=self._embedding_provider,
            vector_index=self._vector_index,
        )
        self.graph_sync = KnowledgeGraphSync() if graph_enabled else None
        self.index_builder = index_builder or KnowledgeIndexBuilder(
            self.knowledge_units,
            vector_index=self._vector_index,
        )
        logger.info(f"ContinuousPipeline initialized (batch_size={batch_size}, graph_enabled={graph_enabled}, incremental={incremental})")

    @staticmethod
    def _try_create_embedding_provider():
        """Attempt to create an embedding provider. Returns None on failure."""
        try:
            from src.retrieval.embedding import OpenAICompatEmbedding
            return OpenAICompatEmbedding()
        except AmbiguousProvider:
            raise
        except Exception:
            logger.info("Entity disambiguation disabled (no embedding config)")
            return None

    def _try_create_vector_index(self):
        """Create a VectorIndex if embedding is configured. Returns None on failure."""
        try:
            if self._embedding_provider is None:
                return None
            from src.retrieval.vector_index import VectorIndex
            return VectorIndex(self._db_path, self._embedding_provider)
        except Exception:
            logger.info("Vector index disabled (no embedding config)")
            return None

    @staticmethod
    def _try_load_master_index(
        market_db_path: str | None, db_path: str
    ) -> EntityMasterIndex | None:
        """Lazily load EntityMasterIndex from market.db if present and non-empty."""
        try:
            from src.entity_master import EntityMasterIndex

            candidate = (
                Path(market_db_path)
                if market_db_path is not None
                else Path(db_path).parent / "market.db"
            )
            if not candidate.exists():
                return None
            index = EntityMasterIndex.from_market_db(candidate)
            return index if not index.is_empty else None
        except Exception as exc:
            logger.info("Entity master index unavailable (%s); continuing without it", exc)
            return None

    @staticmethod
    def _try_create_description_generator():
        """Attempt to create an entity description generator. Returns None on failure."""
        try:
            from src.entity_description import EntityDescriptionGenerator
            return EntityDescriptionGenerator(enable=True)
        except Exception:
            logger.info("Entity description generation disabled")
            return None

    def run(
        self,
        time_window: str | None = None,
        dry_run: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> ContinuousRunResult:
        logger.info(f"Starting pipeline run (time_window={time_window}, dry_run={dry_run})")
        monitor = active_monitor.get()
        breaker = self._circuit_breaker
        if monitor:
            monitor.state.processing = True
            monitor.publish(breaker.snapshot(), force=True)
        if breaker.is_tripped:
            self._warn_halted()
            if monitor:
                monitor.complete(breaker.snapshot(), 0, 0)
            return ContinuousRunResult(
                nodes_created=0,
                edges_created=0,
                errors=["[circuit_breaker] run halted"],
                circuit_breaker=breaker.snapshot(),
            )

        if not dry_run and self._vector_index is not None:
            try:
                self._vector_index.preflight()
            except Exception as exc:
                reason = category(exc)
                logger.error("Vector preflight blocked ingestion (%s). Verify the index before retrying.", reason)
                observe("index", reason)
                if monitor:
                    monitor.complete(breaker.snapshot(), 0, 0)
                return ContinuousRunResult(nodes_created=0, edges_created=0,
                                           errors=[f"[index] preflight blocked: {reason}"],
                                           circuit_breaker=breaker.snapshot())

            # An authorized external backfill can resolve a gap even when
            # there are no new articles to trigger another index operation.
            previous = monitor.state.dependencies.get("index") if monitor else None
            if previous and previous.status != "ok" and vector_coverage(self._db_path).state == "complete":
                observe("index", "ok")

        succeeded = 0
        all_errors: list[str] = []
        all_units: list[KnowledgeUnit] = []
        total_nodes = 0
        total_edges = 0
        total_entities_saved = 0
        total_clusters_saved = 0
        batch_count = 0
        docs_done = 0

        # 一次性加载全量实体缓存，后续通过 resolve_entities 增量追加
        shared_entities_cache: dict[str, Entity] = {
            entity.entity_id: entity for entity in self.entity_repo.get_all()
        }

        for batch, total in self.raw_documents.iter_documents(
            batch_size=self.batch_size,
            time_window=time_window,
            incremental=self.incremental,
        ):
            batch_count += 1
            logger.debug(f"Processing batch {batch_count} with {len(batch)} documents")

            context = BatchProcessingContext(
                entities_cache=shared_entities_cache,
                clusters_cache={},
            )

            # 文档级独立处理
            for document in batch:
                try:
                    result = self._process_single_document(
                        document=document,
                        context=context,
                        dry_run=dry_run,
                    )
                except CircuitOpenError:
                    break
                context.results.append(result)

                # 收集成功的产出
                if result.status in ("success", "partial"):
                    all_units.extend(result.units)
                    total_entities_saved += result.entities_count
                    total_clusters_saved += result.clusters_count

                # 收集错误
                if result.error_message:
                    all_errors.append(f"[{document.doc_id}] {result.error_message}")
                if monitor:
                    monitor.publish(breaker.snapshot())
                if breaker.is_tripped:
                    break

            if breaker.is_tripped:
                self._warn_halted()
                all_errors.append("[circuit_breaker] run halted")

            # 后处理：图同步
            if not dry_run and self.graph_enabled and self.graph_sync:
                all_entities = [
                    entity for r in context.results for entity in r.entities
                ]
                all_clusters = [
                    cluster for r in context.results for cluster in r.clusters
                ]
                if all_entities or all_clusters:
                    try:
                        sync_result = self.graph_sync.sync(
                            all_entities, all_clusters, units=all_units
                        )
                        total_nodes += sync_result["entities_created"] + sync_result["clusters_created"]
                        total_edges += sync_result["edges_created"]
                        all_errors.extend(sync_result["errors"])
                    except Exception as exc:
                        all_errors.append(f"[graph_sync] {exc}")
                        logger.error(f"Graph sync failed: {exc}")

            # 记录日志
            if not dry_run:
                log_records = [
                    {
                        "doc_id": r.doc_id,
                        "status": r.status,
                        "knowledge_units_count": r.knowledge_units_count,
                        "entities_count": r.entities_count,
                        "clusters_count": r.clusters_count,
                        "error_message": r.error_message,
                    }
                    for r in context.results
                ]
                self.log_repo.log_batch(log_records)
                succeeded += sum(r.status == "success" for r in context.results)
                if any(
                    r.status in ("success", "partial")
                    and (r.units or r.entities or r.clusters)
                    for r in context.results
                ):
                    try:
                        bump_corpus_version(self._db_path)
                    except Exception as exc:
                        logger.warning("Failed to bump corpus_version after batch: %s", exc)

            docs_done += len(context.results)
            if on_progress:
                on_progress(docs_done, total)
            if breaker.is_tripped:
                break

        # Prune orphan Entity nodes: SQLite-side entity merges delete
        # duplicate rows but the graph kept the old entity_id nodes,
        # still wired to EventClusters. Those stale edges pollute
        # GraphRAG. Reconcile the graph against the SQLite source of
        # truth once per run (orphans only accrue from merges, so a
        # per-run cadence is sufficient and cheap). Note this runs
        # after all batches so live_ids reflect the final DB state.
        if not dry_run and not breaker.is_tripped and self.graph_enabled and self.graph_sync:
            try:
                live_ids = self.entity_repo.get_all_ids()
                name_to_live_id = self.entity_repo.get_name_to_id()
                prune_result = self.graph_sync.prune_orphans(
                    live_ids, name_to_live_id=name_to_live_id
                )
                if prune_result["nodes_deleted"]:
                    logger.info(
                        "Graph prune: removed %d orphan entity nodes "
                        "(%d edges migrated, %d edges merged)",
                        prune_result["nodes_deleted"],
                        prune_result["edges_migrated"],
                        prune_result["edges_merged"],
                    )
                    try:
                        bump_corpus_version(self._db_path)
                    except Exception as exc:
                        logger.warning("Failed to bump corpus_version after prune: %s", exc)
                all_errors.extend(prune_result["errors"])
            except Exception as exc:
                all_errors.append(f"[graph_prune] {exc}")
                logger.error(f"Graph prune failed: {exc}")

        if not dry_run and (
            all_units
            or total_entities_saved > 0
            or total_clusters_saved > 0
            or total_nodes > 0
            or total_edges > 0
        ):
            try:
                new_ver = bump_corpus_version(self._db_path)
                logger.info("Bumped corpus_version to %d", new_ver)
            except Exception as exc:
                logger.warning("Failed to bump corpus_version: %s", exc)

        result = ContinuousRunResult(
            nodes_created=total_nodes,
            edges_created=total_edges,
            errors=all_errors,
            documents_succeeded=succeeded,
            circuit_breaker=breaker.snapshot(),
            knowledge_units_extracted=len(all_units),
            knowledge_units_saved=len(all_units) if not dry_run else 0,
            entities_saved=total_entities_saved if not dry_run else 0,
            clusters_saved=total_clusters_saved if not dry_run else 0,
        )
        logger.info(
            f"Pipeline run completed: {result.knowledge_units_extracted} units extracted, "
            f"{result.nodes_created} nodes, {result.edges_created} edges"
        )
        if all_errors:
            logger.warning(f"Pipeline completed with {len(all_errors)} errors")
        if monitor:
            monitor.complete(result.circuit_breaker, succeeded, result.knowledge_units_saved)
        return result

    def _warn_halted(self) -> None:
        breaker = self._circuit_breaker.snapshot()
        logger.warning(
            "Offline circuit breaker tripped: %d consecutive failures (%s). "
            "Processing halted. Repair the dependency, then restart ingestion.",
            breaker.consecutive_failures, breaker.last_reason,
        )

    def _backfill_announcement_entity_identifiers(
        self,
        document: RawDocument,
        unit: KnowledgeUnit,
    ) -> None:
        """Backfill missing ticker/secid on announcement issuer EntityRefs using EntityMasterIndex.

        Strictly enforces ``is_subsidiary_or_branch_name`` guardrails so subsidiaries
        or branches never inherit the listed parent's secid.
        """
        if document.source_type != "announcement" or not document.tickers:
            return
        if self._master_index is None or self._master_index.is_empty:
            return

        from src.entity_master import (
            clean_stock_short_name,
            extract_stock_core_name,
            format_ticker_from_secid,
            is_subsidiary_or_branch_name,
        )

        issuers = []
        for raw_ticker in document.tickers:
            inst = self._master_index.lookup_by_code(raw_ticker)
            if inst is not None:
                issuers.append(inst)
        if not issuers:
            return

        for entity_ref in unit.entities:
            if entity_ref.entity_type not in ("Company", None):
                continue
            mention_clean = clean_stock_short_name(entity_ref.mention)
            mention_core = extract_stock_core_name(entity_ref.mention)
            if not mention_clean:
                continue

            for inst in issuers:
                inst_short = clean_stock_short_name(inst.name)
                inst_core = extract_stock_core_name(inst.name)
                if not inst_core:
                    continue

                if is_subsidiary_or_branch_name(
                    entity_ref.mention,
                    inst_core,
                    entity_type=entity_ref.entity_type,
                    master_short_name=inst_short,
                ):
                    continue

                is_match = (
                    mention_clean.lower() == inst_short.lower()
                    or (mention_core and mention_core.lower() == inst_core.lower())
                )
                if not is_match:
                    continue

                ticker = format_ticker_from_secid(inst.secid)
                if ticker and "ticker" not in entity_ref.identifiers:
                    entity_ref.identifiers["ticker"] = ticker
                if "secid" not in entity_ref.identifiers:
                    entity_ref.identifiers["secid"] = inst.secid
                break

    def _process_single_document(
        self,
        document: RawDocument,
        context: BatchProcessingContext,
        dry_run: bool,
    ) -> DocumentProcessingResult:
        """
        处理单个文档，每个阶段独立 try-except。

        使用 context 中的缓存进行实体解析和集群分配。
        """
        result = DocumentProcessingResult(
            doc_id=document.doc_id,
            status="failed",
            failed_stage=None,
            error_message=None,
        )

        # Stage 1: Extract (with entity context)
        try:
            entity_context = filter_relevant_entities(
                document=document,
                all_entities=context.entities_cache,
                max_entities=50,
                max_tokens_estimate=2000,
            )
            units = self.extractor.extract(document, entity_context=entity_context)
            result.units = units
            observe("llm", "ok")
        except Exception as exc:
            observe("llm", category(exc))
            result.failed_stage = "extract"
            result.error_message = f"extract failed: {category(exc)}"
            logger.error("[%s] %s", document.doc_id, result.error_message)
            return result

        if not units:
            result.status = "success"
            result.failed_stage = "complete"
            return result

        # Post-extraction: normalize unit_type, entity roles, announcement ticker backfill,
        # and filter invalid entity mentions.
        from src.schemas.enums import normalize_entity_role, normalize_unit_type

        valid_units: list[KnowledgeUnit] = []
        for unit in units:
            # Normalize unit_type to canonical vocabulary
            unit.unit_type = normalize_unit_type(unit.unit_type).value
            # Filter invalid entity mentions, redirect to tags
            valid_entities = []
            for entity_ref in unit.entities:
                if is_valid_entity_mention(entity_ref.mention):
                    if entity_ref.role is not None:
                        entity_ref.role = normalize_entity_role(entity_ref.role).value  # type: ignore[assignment]
                    valid_entities.append(entity_ref)
                elif entity_ref.mention.strip() not in unit.tags:
                    unit.tags.append(entity_ref.mention.strip())
            unit.entities = valid_entities
            self._backfill_announcement_entity_identifiers(document, unit)
            valid_units.append(unit)
        units = valid_units
        result.units = units

        if not units:
            result.status = "success"
            result.failed_stage = "complete"
            return result

        # Stage 2: Resolve Entities (defer persist until KUs are saved)
        try:
            resolved_units, resolved_entities = self.entity_resolver.resolve_units_with_cache(
                units=units,
                entities_cache=context.entities_cache,
                persist=False,
            )
            result.units = resolved_units
            result.entities = resolved_entities

            # Backfill relation_hints: map mention → entity_id
            # This must run after entity resolution so entity_ids are populated
            for unit in resolved_units:
                entity_mention_map: dict[str, str] = {
                    e.mention: e.entity_id
                    for e in unit.entities
                    if e.entity_id
                }
                for rh in unit.relation_hints:
                    if rh.subject_mention:
                        rh.subject_entity_id = entity_mention_map.get(rh.subject_mention)
                    if rh.object_mention:
                        rh.object_entity_id = entity_mention_map.get(rh.object_mention)
            # Remove relation_hints with unresolvable mentions
            for unit in resolved_units:
                unit.relation_hints = [
                    rh for rh in unit.relation_hints
                    if rh.subject_entity_id or rh.object_entity_id
                ]

            # 更新缓存，使后续文档可见新实体
            for entity in resolved_entities:
                context.entities_cache[entity.entity_id] = entity
        except CircuitOpenError:
            # Breaker already tripped: propagate so run() aborts this run.
            raise
        except EntityEnhancementError as exc:
            # An enhancement dependency (description/alias/embedding) failed.
            # Fail-fast: mark the document failed and count towards the
            # circuit breaker so a sustained outage trips it.
            status = category(exc)
            self._circuit_breaker.record_failure(role=exc.role, status=status)
            observe(exc.role, status)
            # Resolution mutates the shared cache before all enhancements
            # finish. Discard unpublished entities before retrying another doc.
            context.entities_cache.clear()
            if not self._circuit_breaker.is_tripped:
                context.entities_cache.update((e.entity_id, e) for e in self.entity_repo.get_all())
            result.failed_stage = "resolve"
            result.error_message = f"entity enhancement failed (fail-fast): {exc.role}:{status}"
            logger.error(
                f"[{document.doc_id}] Enhancement fail-fast: {exc.role}:{status} "
                f"(consecutive failures: {self._circuit_breaker.consecutive_failures})"
            )
            return result
        except Exception as exc:
            result.failed_stage = "resolve"
            result.error_message = f"resolve failed: {category(exc)}"
            logger.error("[%s] %s", document.doc_id, result.error_message)
            return result

        # Stage 3: Assign Clusters (defer persist until KUs are saved)
        try:
            clustered_units, clusters = self.clusterer.assign_clusters_with_cache(
                units=resolved_units,
                clusters_cache=context.clusters_cache,
                cluster_members_cache=context.cluster_members_cache,
                persist=False,
            )
            result.units = clustered_units
            result.clusters = clusters

            # 更新缓存
            for cluster in clusters:
                context.clusters_cache[cluster.cluster_id] = cluster
        except Exception as exc:
            result.failed_stage = "cluster"
            result.error_message = f"cluster failed: {category(exc)}"
            logger.error("[%s] %s", document.doc_id, result.error_message)
            return result

        # Stage 4: Persist KUs, entities, clusters in a single transaction
        if not dry_run:
            try:
                conn = self.knowledge_units._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    self.knowledge_units.save_batch(clustered_units, connection=conn)
                    self.entity_repo.save_batch(resolved_entities, connection=conn)
                    self.cluster_repo.save_batch(clusters, connection=conn)
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    conn.close()
            except Exception as exc:
                result.failed_stage = "save"
                result.error_message = f"save failed: {category(exc)}"
                logger.error("[%s] %s", document.doc_id, result.error_message)
                return result

        # Stage 5: Index
        indexing_error = None
        if not dry_run:
            try:
                self.index_builder.build_for_units(clustered_units)
            except Exception as exc:
                reason = category(exc)
                observe("index", reason)
                indexing_error = f"index failed: {reason}"
                if reason == "rebuild_required":
                    indexing_error += ". Verify the model and run knowledge-cli index-vectors --rebuild"
                logger.error("[%s] %s", document.doc_id, indexing_error)

        # 确定最终状态
        # 索引失败不影响文档处理成功状态，因为知识单元已成功保存
        if indexing_error:
            result.status = "success"
            result.error_message = indexing_error
        else:
            result.status = "success"
            result.failed_stage = "complete"

        return result

    def process_single_document(self, doc_id: str) -> DocumentProcessingResult:
        """处理或重新处理单个文档（供 Admin API 调用）。"""
        article = self.raw_documents.db.get_article_by_doc_id(doc_id)
        if not article:
            return DocumentProcessingResult(
                doc_id=doc_id,
                status="failed",
                failed_stage="extract",
                error_message="Document not found",
            )

        document = adapt_article_to_raw_document(article)

        # Build context with full entity cache
        context = BatchProcessingContext(
            entities_cache={e.entity_id: e for e in self.entity_repo.get_all()},
        )

        # Do not erase a successful document log when migration is blocked.
        if self._vector_index is not None:
            try:
                self._vector_index.preflight()
            except Exception as exc:
                return DocumentProcessingResult(doc_id=doc_id, status="failed", failed_stage="index",
                                                error_message=f"index failed: {category(exc)}")

        # Clear existing log entry so the doc can be reprocessed
        self.log_repo.log_batch([{
            "doc_id": doc_id,
            "status": "pending",
            "knowledge_units_count": 0,
            "entities_count": 0,
            "clusters_count": 0,
            "error_message": None,
        }])

        result = self._process_single_document(document, context, dry_run=False)

        # Persist processing result
        self.log_repo.log_batch([{
            "doc_id": result.doc_id,
            "status": result.status,
            "knowledge_units_count": result.knowledge_units_count,
            "entities_count": result.entities_count,
            "clusters_count": result.clusters_count,
            "error_message": result.error_message,
        }])

        # Graph sync
        if self.graph_enabled and self.graph_sync and (result.entities or result.clusters):
            try:
                self.graph_sync.sync(
                    result.entities, result.clusters, units=result.units
                )
            except Exception:
                logger.warning("Graph sync failed for %s", doc_id, exc_info=True)

        if result.status in ("success", "partial") and (
            result.units or result.entities or result.clusters
        ):
            try:
                bump_corpus_version(self._db_path)
            except Exception:
                logger.warning("Failed to bump corpus_version for %s", doc_id, exc_info=True)

        return result

    def run_once(self, limit: int = 10) -> ContinuousRunResult:
        original_batch_size = self.batch_size
        self.batch_size = limit
        result = self.run()
        self.batch_size = original_batch_size
        return result


def run_continuous(
    batch_size: int = 10,
    graph_enabled: bool = True,
    incremental: bool = True,
    time_window: str | None = None,
    dry_run: bool = False,
    db_path: str = "data/news.db",
    on_progress: Callable[[int, int], None] | None = None,
) -> ContinuousRunResult:
    """Convenience entrypoint for the continuous pipeline."""
    from src.retrieval.indexing import KnowledgeIndexBuilder, try_create_vector_index

    ku_repo = KnowledgeUnitRepository(db_path)
    vector_index = try_create_vector_index(db_path)
    index_builder = KnowledgeIndexBuilder(ku_repo, vector_index=vector_index)

    pipeline = ContinuousPipeline(
        batch_size=batch_size,
        graph_enabled=graph_enabled,
        incremental=incremental,
        db_path=db_path,
        index_builder=index_builder,
        vector_index=vector_index,
    )
    return pipeline.run(time_window=time_window, dry_run=dry_run, on_progress=on_progress)
