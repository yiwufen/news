"""FAISS-backed vector index for KnowledgeUnit dense retrieval."""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path

import faiss
import numpy as np

from src.knowledge_base import KnowledgeUnit
from src.retrieval.embedding import EmbeddingProvider

logger = logging.getLogger(__name__)

_INDEX_FILE = "faiss.index"
_ID_MAP_FILE = "id_map.json"


@dataclass(frozen=True)
class _VectorSnapshot:
    """Immutable point-in-time view of FAISS index and ID maps.

    Read paths grab a single reference to ``self._snapshot`` and never observe
    torn state between ``index`` and ``id_map`` during background reloads.
    """

    index: faiss.Index | None
    id_map: dict[int, str]
    reverse_map: dict[str, int]
    dim: int | None
    next_id: int
    mtime: float | None


_EMPTY_SNAPSHOT = _VectorSnapshot(
    index=None,
    id_map={},
    reverse_map={},
    dim=None,
    next_id=0,
    mtime=None,
)


def build_embedding_text(unit: KnowledgeUnit) -> str:
    """Build semantically rich text for embedding a KnowledgeUnit."""
    parts = [unit.summary]

    entity_mentions = [e.mention for e in unit.entities if e.mention]
    if entity_mentions:
        parts.append("[实体] " + " ".join(entity_mentions))

    if unit.unit_type:
        parts.append("[类型] " + unit.unit_type)

    if unit.tags:
        parts.append("[标签] " + " ".join(unit.tags))

    return " ".join(parts)


class VectorIndex:
    """Vector index backed by FAISS (IndexFlatIP with L2-normalized vectors).

    Cosine similarity via inner product on unit vectors.  No server required.
    Index and ID map are persisted to disk after each write operation.

    并发说明：
    - 只读路径（``search``/``is_available``/``indexed_count``）在 serve 进程中
      被多线程共享调用，``_load`` 使用 double-checked locking 保证首次加载只
      读盘一次，并记录索引文件 mtime；检测到离线 ingestion 写出新索引时
      惰性 reload，避免长期读到陈旧数据。
    - 写路径（``index_units``/``rebuild``）只在离线进程调用，与 serve 的共享
      实例进程隔离，不受读路径加锁影响。
    """

    def __init__(self, db_path: str, provider: EmbeddingProvider) -> None:
        self._vec_dir = Path(db_path).parent / "vector_db"
        self._provider = provider

        # Immutable snapshot swapped atomically under self._lock on load/reload.
        self._snapshot: _VectorSnapshot = _EMPTY_SNAPSHOT
        self._loaded: bool = False

        # Concurrency: protect lazy load + mtime-driven reload.
        self._lock = threading.Lock()

    # Back-compat properties for internal callers/tests inspecting state.
    @property
    def _index(self) -> faiss.Index | None:
        return self._snapshot.index

    @property
    def _id_map(self) -> dict[int, str]:
        return self._snapshot.id_map

    @property
    def _reverse_map(self) -> dict[str, int]:
        return self._snapshot.reverse_map

    @property
    def _dim(self) -> int | None:
        return self._snapshot.dim

    @property
    def _next_id(self) -> int:
        return self._snapshot.next_id

    @property
    def _loaded_index_mtime(self) -> float | None:
        return self._snapshot.mtime

    # ------------------------------------------------------------------
    # Persistence helpers
    # ------------------------------------------------------------------

    def _index_path(self) -> Path:
        return self._vec_dir / _INDEX_FILE

    def _id_map_path(self) -> Path:
        return self._vec_dir / _ID_MAP_FILE

    def _index_mtime(self) -> float | None:
        """Current on-disk index file mtime, or None if file is absent."""
        path = self._index_path()
        try:
            return path.stat().st_mtime
        except OSError:
            return None

    def _load(self) -> _VectorSnapshot:
        """Load existing index and ID map from disk (if present).

        Thread-safe double-checked locking. Publishes a complete immutable
        ``_VectorSnapshot`` atomically so concurrent readers never observe
        ``index=None`` or mismatched ``index``/``id_map`` pairs.
        """
        if self._loaded and self._snapshot.index is not None:
            return self._snapshot

        with self._lock:
            if self._loaded and self._snapshot.index is not None:
                return self._snapshot
            return self._load_locked()

    def _load_locked(self) -> _VectorSnapshot:
        """Perform disk read and atomically swap ``self._snapshot``."""
        current_mtime = self._index_mtime()

        idx: faiss.Index | None = None
        dim: int | None = None
        if self._index_path().exists():
            loaded_idx = faiss.read_index(str(self._index_path()))
            assert loaded_idx is not None
            idx = loaded_idx
            dim = loaded_idx.d
            logger.info("Loaded FAISS index (%d vectors)", loaded_idx.ntotal)

        id_map: dict[int, str] = {}
        reverse_map: dict[str, int] = {}
        next_id = 0
        if self._id_map_path().exists():
            raw: dict[str, str] = json.loads(
                self._id_map_path().read_text(encoding="utf-8")
            )
            id_map = {int(k): v for k, v in raw.items()}
            reverse_map = {v: k for k, v in id_map.items()}
            next_id = max(id_map.keys(), default=-1) + 1

        snap = _VectorSnapshot(
            index=idx,
            id_map=id_map,
            reverse_map=reverse_map,
            dim=dim,
            next_id=next_id,
            mtime=current_mtime,
        )
        self._snapshot = snap
        self._loaded = True
        return snap

    def _maybe_reload_locked(self) -> _VectorSnapshot:
        """Reload if the on-disk index changed since the last load.

        Caller must hold ``self._lock``. Never clears the live snapshot before
        the replacement snapshot is fully constructed in memory.
        """
        snap = self._snapshot
        if not self._loaded or (snap.mtime is None and snap.index is None):
            return self._load_locked()

        current_mtime = self._index_mtime()
        if current_mtime != snap.mtime:
            logger.info(
                "FAISS index changed on disk (mtime %s → %s), reloading",
                snap.mtime,
                current_mtime,
            )
            return self._load_locked()
        return snap

    def _ensure_fresh(self) -> _VectorSnapshot:
        """Return a fresh, immutable snapshot of the on-disk index.

        Entry point for read paths: cheap when the file is unchanged (one
        ``stat`` + lock-free early return), reloads atomically when mtime changes.
        """
        snap = self._snapshot
        if not self._loaded or snap.index is None:
            return self._load()
        if self._index_mtime() == snap.mtime:
            return snap
        with self._lock:
            return self._maybe_reload_locked()

    def _save(self) -> None:
        """Persist current index and ID map to disk atomically.

        Replaces ``id_map.json`` BEFORE ``faiss.index`` because readers watch
        ``faiss.index`` mtime as the reload trigger — guaranteeing that once a
        reader observes the new mtime, the matching ``id_map.json`` is already
        committed on disk.
        """
        snap = self._snapshot
        if snap.index is None:
            return
        self._vec_dir.mkdir(parents=True, exist_ok=True)
        # Write to temp files, then atomic rename (id_map first, index second)
        idx_tmp = str(self._index_path()) + ".tmp"
        idmap_tmp = str(self._id_map_path()) + ".tmp"
        try:
            faiss.write_index(snap.index, idx_tmp)
            raw = {str(k): v for k, v in snap.id_map.items()}
            Path(idmap_tmp).write_text(
                json.dumps(raw, ensure_ascii=False), encoding="utf-8"
            )
            os.replace(idmap_tmp, str(self._id_map_path()))
            os.replace(idx_tmp, str(self._index_path()))
        except Exception:
            # Clean up temp files on failure
            for tmp in (idx_tmp, idmap_tmp):
                try:
                    Path(tmp).unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        # Refresh mtime in snapshot so subsequent _ensure_fresh doesn't reload.
        self._snapshot = _VectorSnapshot(
            index=snap.index,
            id_map=snap.id_map,
            reverse_map=snap.reverse_map,
            dim=snap.dim,
            next_id=snap.next_id,
            mtime=self._index_mtime(),
        )

    def _create_index(self, dim: int) -> faiss.Index:
        """Create a new FAISS IndexIDMap wrapping IndexFlatIP."""
        flat = faiss.IndexFlatIP(dim)
        return faiss.IndexIDMap(flat)

    # ------------------------------------------------------------------
    # Public interface (unchanged from LanceDB version)
    # ------------------------------------------------------------------

    def index_units(self, units: list[KnowledgeUnit], *, batch_size: int = 20) -> int:
        """Embed and store vectors for KUs not yet indexed. Returns count."""
        if not units:
            return 0

        snap = self._load()

        new_units = [u for u in units if u.ku_id not in snap.reverse_map]
        if not new_units:
            return 0

        idx = snap.index
        dim = snap.dim
        id_map = dict(snap.id_map)
        reverse_map = dict(snap.reverse_map)
        next_id = snap.next_id

        total_indexed = 0
        for i in range(0, len(new_units), batch_size):
            batch = new_units[i : i + batch_size]
            texts = [build_embedding_text(u) for u in batch]
            vectors = self._provider.embed(texts)
            batch_dim = len(vectors[0])

            if idx is None:
                dim = batch_dim
                idx = self._create_index(batch_dim)

            arr = np.array(vectors, dtype=np.float32)
            faiss.normalize_L2(arr)

            ids = np.array(
                [next_id + j for j in range(len(batch))],
                dtype=np.int64,
            )
            idx.add_with_ids(arr, ids)  # type: ignore[call-arg]

            for j, unit in enumerate(batch):
                int_id = int(ids[j])
                id_map[int_id] = unit.ku_id
                reverse_map[unit.ku_id] = int_id
            next_id += len(batch)

            total_indexed += len(batch)
            logger.info("Indexed %d/%d vectors", total_indexed, len(new_units))

        with self._lock:
            self._snapshot = _VectorSnapshot(
                index=idx,
                id_map=id_map,
                reverse_map=reverse_map,
                dim=dim,
                next_id=next_id,
                mtime=snap.mtime,
            )
            self._loaded = True
        self._save()
        return total_indexed

    def search(self, query_text: str, *, top_k: int = 20) -> list[tuple[str, float]]:
        """Cosine similarity search. Returns (ku_id, similarity) sorted desc."""
        snap = self._ensure_fresh()
        if snap.index is None or snap.index.ntotal == 0:
            return []

        query_vectors = self._provider.embed([query_text])
        if not query_vectors:
            return []

        q = np.array([query_vectors[0]], dtype=np.float32)
        faiss.normalize_L2(q)

        k = min(top_k, snap.index.ntotal)
        distances, indices = snap.index.search(q, k)  # type: ignore[call-arg]

        results: list[tuple[str, float]] = []
        for score, idx in zip(distances[0], indices[0]):
            if idx == -1:
                continue
            ku_id = snap.id_map.get(int(idx))
            if ku_id is not None:
                results.append((ku_id, float(score)))
        return results

    def score_ids(self, query_text: str, ku_ids: list[str]) -> dict[str, float]:
        """Cosine similarity of the query against specific ku_ids.

        Unlike ``search`` (global top-k), this scores an arbitrary candidate
        subset — the entity route needs semantic scores for every recalled
        candidate, not just the globally nearest ones. KU ids missing from the
        index are simply absent from the returned dict.
        """
        snap = self._ensure_fresh()
        if snap.index is None or snap.index.ntotal == 0:
            return {}

        id_to_ku: dict[int, str] = {}
        int_ids: list[int] = []
        for ku_id in ku_ids:
            int_id = snap.reverse_map.get(ku_id)
            if int_id is not None:
                id_to_ku[int_id] = ku_id
                int_ids.append(int_id)
        if not int_ids:
            return {}

        query_vectors = self._provider.embed([query_text])
        if not query_vectors:
            return {}

        q = np.array([query_vectors[0]], dtype=np.float32)
        faiss.normalize_L2(q)

        # IndexIDMap does not implement reconstruct/reconstruct_batch in all
        # faiss builds (raises "not implemented for this type of index"), so go
        # through the wrapped flat index directly: id_map maps internal
        # position → external id, invert it once and reconstruct from the
        # inner IndexFlatIP, which always supports reconstruct.
        inner = snap.index.index  # type: ignore[attr-defined]
        external_ids = faiss.vector_to_array(snap.index.id_map)  # type: ignore[attr-defined]
        internal_of = {int(ext): pos for pos, ext in enumerate(external_ids)}
        missing = [i for i in int_ids if i not in internal_of]
        if missing:
            int_ids = [i for i in int_ids if i in internal_of]
            if not int_ids:
                return {}
        arr = np.stack(
            [inner.reconstruct(internal_of[i]) for i in int_ids]  # type: ignore[call-arg]
        ).astype(np.float32)
        # Stored vectors are already L2-normalized at index time; normalize the
        # reconstructed copy defensively in case of float drift.
        norms = np.linalg.norm(arr, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        arr = arr / norms

        scores = (arr @ q[0]).astype(np.float64)
        return {id_to_ku[i]: float(s) for i, s in zip(int_ids, scores)}

    def is_available(self) -> bool:
        snap = self._ensure_fresh()
        return snap.index is not None and snap.index.ntotal > 0

    def indexed_count(self) -> int:
        snap = self._ensure_fresh()
        if snap.index is None:
            return 0
        return snap.index.ntotal

    def rebuild(self, units: list[KnowledgeUnit]) -> int:
        """Full rebuild: drop and re-index all."""
        # Remove old files
        if self._index_path().exists():
            self._index_path().unlink()
        if self._id_map_path().exists():
            self._id_map_path().unlink()

        # Reset in-memory state
        with self._lock:
            self._snapshot = _EMPTY_SNAPSHOT
            self._loaded = False

        return self.index_units(units)
