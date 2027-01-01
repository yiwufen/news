"""FAISS-backed vector index for KnowledgeUnit dense retrieval."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import faiss
import numpy as np

from src.knowledge_base import KnowledgeUnit
from src.offline_health import IndexRebuildRequired
from src.retrieval.embedding import EmbeddingProvider, validate_vectors

logger = logging.getLogger(__name__)

_INDEX_FILE = "faiss.index"
_ID_MAP_FILE = "id_map.json"
_MANIFEST_FILE = "manifest.json"
_KEEP_GENERATIONS = 2


def _build_internal_of(idx: faiss.Index | None) -> dict[int, int]:
    """Precompute external_id -> internal flat-index position map once per load."""
    if idx is None or idx.ntotal == 0:
        return {}
    try:
        id_map_vec = getattr(idx, "id_map", None)
        if id_map_vec is None:
            return {}
        external_ids = faiss.vector_to_array(id_map_vec)
        return {int(ext): pos for pos, ext in enumerate(external_ids)}
    except Exception:
        # Mocked/non-IndexIDMap index in unit tests
        return {}


def _atomic_replace(src: str, dst: str, *, retries: int = 5) -> None:
    """Atomic ``os.replace`` with brief backoff retry for Windows reader locks."""
    for attempt in range(retries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt + 1 >= retries:
                raise
            time.sleep(0.02 * (attempt + 1))


@dataclass(frozen=True)
class _VectorSnapshot:
    """Immutable point-in-time view of FAISS index and ID maps.

    Read paths grab a single reference to ``self._snapshot`` and never observe
    torn state between ``index``, ``id_map``, and ``internal_of`` during
    background reloads.
    """

    index: faiss.Index | None
    id_map: dict[int, str]
    reverse_map: dict[str, int]
    internal_of: dict[int, int]
    dim: int | None
    next_id: int
    version_sig: tuple[int, int, int] | None  # (mtime_ns, size, ino)
    generation: int
    embedding_space: str | None = None


_EMPTY_SNAPSHOT = _VectorSnapshot(
    index=None,
    id_map={},
    reverse_map={},
    internal_of={},
    dim=None,
    next_id=0,
    version_sig=None,
    generation=0,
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

    Cosine similarity via inner product on unit vectors. No server required.

    并发与一致性保障：
    - 写路径采用版本化成对文件（``faiss.<gen>.index`` + ``id_map.<gen>.json``）
      + 单文件原子替换 ``manifest.json``，同时向后兼容读取存量 ``faiss.index``
      + ``id_map.json``，彻底消除跨进程双文件撕裂读与 Windows 替换争用；
    - 读路径（``search`` / ``score_ids``）抓一次不可变 ``_VectorSnapshot``
      （含预计算 ``internal_of``），重载构建完整快照后单次原子替换；
    - ``index_units`` 先完成所有批次 embedding 再统一写入，``rebuild`` 构完新代
      索引后原子切清单，绝不先删活索引导致服务中断。
    """

    def __init__(self, db_path: str, provider: EmbeddingProvider) -> None:
        self._vec_dir = Path(db_path).parent / "vector_db"
        self._provider = provider

        # Immutable snapshot swapped atomically under self._lock on load/reload.
        self._snapshot: _VectorSnapshot = _EMPTY_SNAPSHOT
        self._loaded: bool = False

        # Concurrency: protect lazy load + reload.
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
        sig = self._snapshot.version_sig
        return sig[0] / 1e9 if sig is not None else None

    # ------------------------------------------------------------------
    # Persistence helpers (versioned manifest + legacy fallback)
    # ------------------------------------------------------------------

    def _manifest_path(self) -> Path:
        return self._vec_dir / _MANIFEST_FILE

    def _index_path(self) -> Path:
        return self._vec_dir / _INDEX_FILE

    def _id_map_path(self) -> Path:
        return self._vec_dir / _ID_MAP_FILE

    def _gen_index_path(self, gen: int) -> Path:
        return self._vec_dir / f"faiss.{gen}.index"

    def _gen_id_map_path(self, gen: int) -> Path:
        return self._vec_dir / f"id_map.{gen}.json"

    @staticmethod
    def _file_sig(path: Path) -> tuple[int, int, int] | None:
        try:
            st = path.stat()
            return (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            return None

    def _active_trigger_sig(self) -> tuple[int, int, int] | None:
        """Signature of the active on-disk pointer (manifest if present, else legacy)."""
        manifest_sig = self._file_sig(self._manifest_path())
        if manifest_sig is not None:
            return manifest_sig
        return self._file_sig(self._index_path())

    def _load(self) -> _VectorSnapshot:
        """Load existing index and ID map from disk (if present)."""
        if self._loaded and self._snapshot.index is not None:
            return self._snapshot

        with self._lock:
            if self._loaded and self._snapshot.index is not None:
                return self._snapshot
            return self._load_locked()

    def _read_pair_from_disk(self) -> _VectorSnapshot | None:
        """Read a consistent (index, id_map) pair from manifest or legacy files.

        Returns None if a transient concurrent-write tear is detected so the
        caller can retry or preserve the previous live snapshot.
        """
        manifest_path = self._manifest_path()
        if manifest_path.exists():
            sig_before = self._file_sig(manifest_path)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            gen = int(manifest.get("generation", 0))
            idx_file = self._vec_dir / str(manifest["index_file"])
            idmap_file = self._vec_dir / str(manifest["id_map_file"])
            if not idx_file.exists() or not idmap_file.exists():
                return None
            loaded_idx = faiss.read_index(str(idx_file))
            assert loaded_idx is not None
            raw: dict[str, str] = json.loads(idmap_file.read_text(encoding="utf-8"))
            id_map = {int(k): v for k, v in raw.items()}
            if loaded_idx.ntotal != len(id_map):
                return None
            sig_after = self._file_sig(manifest_path)
            if sig_before != sig_after:
                return None
            reverse_map = {v: k for k, v in id_map.items()}
            return _VectorSnapshot(
                index=loaded_idx,
                id_map=id_map,
                reverse_map=reverse_map,
                internal_of=_build_internal_of(loaded_idx),
                dim=loaded_idx.d,
                next_id=max(id_map.keys(), default=-1) + 1,
                version_sig=sig_after,
                generation=gen,
                embedding_space=manifest.get("embedding_space"),
            )

        # Legacy two-file layout (faiss.index + id_map.json)
        idx_path = self._index_path()
        idmap_path = self._id_map_path()
        if not idx_path.exists():
            return _EMPTY_SNAPSHOT

        sig_before = self._file_sig(idx_path)
        loaded_idx = faiss.read_index(str(idx_path))
        assert loaded_idx is not None
        id_map = {}
        if idmap_path.exists():
            raw = json.loads(idmap_path.read_text(encoding="utf-8"))
            id_map = {int(k): v for k, v in raw.items()}
        sig_after = self._file_sig(idx_path)
        if sig_before != sig_after or (id_map and loaded_idx.ntotal != len(id_map)):
            return None
        reverse_map = {v: k for k, v in id_map.items()}
        return _VectorSnapshot(
            index=loaded_idx,
            id_map=id_map,
            reverse_map=reverse_map,
            internal_of=_build_internal_of(loaded_idx),
            dim=loaded_idx.d,
            next_id=max(id_map.keys(), default=-1) + 1,
            version_sig=sig_after,
            generation=0,
        )

    def _load_locked(self) -> _VectorSnapshot:
        """Perform disk read with consistency retry; preserve old snapshot on failure."""
        for attempt in range(3):
            try:
                snap = self._read_pair_from_disk()
                if snap is not None:
                    self._snapshot = snap
                    self._loaded = True
                    if snap.index is not None:
                        if snap.embedding_space is None:
                            logger.warning("Legacy vector space unverified. Read only until knowledge-cli index-vectors --rebuild")
                        logger.info(
                            "Loaded FAISS index (%d vectors, gen=%d)",
                            snap.index.ntotal,
                            snap.generation,
                        )
                    return snap
            except Exception as exc:
                logger.warning(
                    "FAISS reload attempt %d/3 failed: %s", attempt + 1, exc
                )
            time.sleep(0.02 * (attempt + 1))

        # Preserve existing live snapshot if disk is mid-transition
        self._loaded = True
        return self._snapshot

    def _maybe_reload_locked(self) -> _VectorSnapshot:
        """Reload if the on-disk manifest/index signature changed."""
        snap = self._snapshot
        if not self._loaded or (snap.version_sig is None and snap.index is None):
            return self._load_locked()

        current_sig = self._active_trigger_sig()
        if current_sig != snap.version_sig:
            logger.info("FAISS index changed on disk, reloading atomically")
            return self._load_locked()
        return snap

    def _ensure_fresh(self) -> _VectorSnapshot:
        """Return a fresh, immutable snapshot of the on-disk index."""
        snap = self._snapshot
        if not self._loaded or snap.index is None:
            return self._load()
        if self._active_trigger_sig() == snap.version_sig:
            return snap
        with self._lock:
            return self._maybe_reload_locked()

    def _prune_old_generations(self, keep_gen: int) -> None:
        """Best-effort cleanup of old generation files, keeping recent generations."""
        min_keep = max(1, keep_gen - _KEEP_GENERATIONS + 1)
        for path in self._vec_dir.glob("faiss.*.index"):
            parts = path.name.split(".")
            if len(parts) == 3 and parts[1].isdigit() and int(parts[1]) < min_keep:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        for path in self._vec_dir.glob("id_map.*.json"):
            parts = path.name.split(".")
            if len(parts) == 3 and parts[1].isdigit() and int(parts[1]) < min_keep:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _save_snapshot(
        self,
        idx: faiss.Index,
        id_map: dict[int, str],
        reverse_map: dict[str, int],
        dim: int,
        next_id: int,
        base_gen: int,
    ) -> _VectorSnapshot:
        """Write versioned paired files and atomically swap ``manifest.json``."""
        self._vec_dir.mkdir(parents=True, exist_ok=True)
        # Read latest generation on disk if present to remain monotonic across processes
        disk_gen = base_gen
        manifest_path = self._manifest_path()
        if manifest_path.exists():
            try:
                disk_gen = max(
                    disk_gen,
                    int(json.loads(manifest_path.read_text(encoding="utf-8")).get("generation", 0)),
                )
            except Exception:
                pass
        new_gen = disk_gen + 1

        suffix = f".{os.getpid()}.{uuid4().hex[:8]}.tmp"
        idx_target = self._gen_index_path(new_gen)
        idmap_target = self._gen_id_map_path(new_gen)
        idx_tmp = str(idx_target) + suffix
        idmap_tmp = str(idmap_target) + suffix
        manifest_tmp = str(manifest_path) + suffix

        try:
            faiss.write_index(idx, idx_tmp)
            raw = {str(k): v for k, v in id_map.items()}
            Path(idmap_tmp).write_text(
                json.dumps(raw, ensure_ascii=False), encoding="utf-8"
            )
            _atomic_replace(idmap_tmp, str(idmap_target))
            _atomic_replace(idx_tmp, str(idx_target))

            manifest_payload = {
                "generation": new_gen,
                "index_file": idx_target.name,
                "id_map_file": idmap_target.name,
                "ntotal": int(idx.ntotal),
                "embedding_space": self._space_id(),
            }
            Path(manifest_tmp).write_text(
                json.dumps(manifest_payload, ensure_ascii=False), encoding="utf-8"
            )
            _atomic_replace(manifest_tmp, str(manifest_path))
        except Exception:
            for tmp in (idx_tmp, idmap_tmp, manifest_tmp):
                try:
                    Path(tmp).unlink(missing_ok=True)
                except OSError:
                    pass
            raise

        self._prune_old_generations(new_gen)
        new_snap = _VectorSnapshot(
            index=idx,
            id_map=id_map,
            reverse_map=reverse_map,
            internal_of=_build_internal_of(idx),
            dim=dim,
            next_id=next_id,
            version_sig=self._file_sig(manifest_path),
            generation=new_gen,
            embedding_space=self._space_id(),
        )
        with self._lock:
            self._snapshot = new_snap
            self._loaded = True
        return new_snap

    def _space_id(self) -> str:
        # Keep URLs (including any private path), model strings and keys
        # out of the manifest. Credential rotation does not change the space.
        endpoint = getattr(self._provider, "embedding_endpoint", "")
        model = self._provider.model_name
        if not isinstance(model, str) or not model.strip():
            raise IndexRebuildRequired()
        identity = [endpoint if isinstance(endpoint, str) else "", model]
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    def _check_space(self, snap: _VectorSnapshot, *, writing: bool = False) -> None:
        if writing and self._active_trigger_sig() != snap.version_sig:
            raise IndexRebuildRequired()
        if snap.index is None:
            return
        if snap.embedding_space is None and not writing:
            return  # Legacy compatibility, explicitly logged during load.
        if snap.embedding_space != self._space_id():
            raise IndexRebuildRequired()

    def _query_vector(self, snap: _VectorSnapshot, query_text: str) -> np.ndarray:
        self._check_space(snap)
        vectors = self._provider.embed([query_text])
        if validate_vectors(vectors, 1) != snap.dim:
            raise IndexRebuildRequired()
        q = np.array(vectors, dtype=np.float32)
        faiss.normalize_L2(q)
        return q

    def _save(self) -> None:
        """Persist current snapshot atomically (back-compat helper)."""
        snap = self._snapshot
        if snap.index is None or snap.dim is None:
            return
        self._check_space(snap, writing=True)
        self._save_snapshot(
            snap.index,
            snap.id_map,
            snap.reverse_map,
            snap.dim,
            snap.next_id,
            snap.generation,
        )

    def _create_index(self, dim: int) -> faiss.Index:
        """Create a new FAISS IndexIDMap wrapping IndexFlatIP."""
        flat = faiss.IndexFlatIP(dim)
        return faiss.IndexIDMap(flat)

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def index_units(self, units: list[KnowledgeUnit], *, batch_size: int = 20) -> int:
        """Embed and store vectors for KUs not yet indexed. Returns count.

        Computes all batch embeddings BEFORE mutating the FAISS index so a
        mid-batch embedding error never leaves the live snapshot polluted.
        """
        if not units:
            return 0

        snap = self._ensure_fresh()
        self._check_space(snap, writing=True)
        new_units = [u for u in units if u.ku_id not in snap.reverse_map]
        if not new_units:
            return 0

        # Phase 1: embed all batches first (no mutation if any batch fails).
        all_vectors: list[list[float]] = []
        for i in range(0, len(new_units), batch_size):
            batch = new_units[i : i + batch_size]
            texts = [build_embedding_text(u) for u in batch]
            batch_vecs = self._provider.embed(texts)
            if len(batch_vecs) != len(batch):
                raise RuntimeError(
                    f"Embedding provider returned {len(batch_vecs)} vectors for {len(batch)} units"
                )
            all_vectors.extend(batch_vecs)
            logger.info("Embedded %d/%d vectors", len(all_vectors), len(new_units))

        dim = validate_vectors(all_vectors, len(new_units))
        if snap.dim is not None and dim != snap.dim:
            raise IndexRebuildRequired()
        if snap.index is None:
            new_idx = self._create_index(dim)
        else:
            # Clone existing index bytes so live readers never see in-place mutation.
            new_idx = faiss.deserialize_index(faiss.serialize_index(snap.index))
            dim = snap.dim or dim

        arr = np.array(all_vectors, dtype=np.float32)
        faiss.normalize_L2(arr)
        ids = np.array(
            [snap.next_id + j for j in range(len(new_units))],
            dtype=np.int64,
        )
        new_idx.add_with_ids(arr, ids)  # type: ignore[call-arg]

        id_map = dict(snap.id_map)
        reverse_map = dict(snap.reverse_map)
        for j, unit in enumerate(new_units):
            int_id = int(ids[j])
            id_map[int_id] = unit.ku_id
            reverse_map[unit.ku_id] = int_id
        next_id = snap.next_id + len(new_units)

        self._check_space(snap, writing=True)
        self._save_snapshot(
            new_idx, id_map, reverse_map, dim, next_id, snap.generation
        )
        return len(new_units)

    def search(self, query_text: str, *, top_k: int = 20) -> list[tuple[str, float]]:
        """Cosine similarity search. Returns (ku_id, similarity) sorted desc."""
        snap = self._ensure_fresh()
        if snap.index is None or snap.index.ntotal == 0:
            return []

        q = self._query_vector(snap, query_text)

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
        """Cosine similarity of the query against specific ku_ids."""
        snap = self._ensure_fresh()
        if snap.index is None or snap.index.ntotal == 0:
            return {}

        id_to_ku: dict[int, str] = {}
        int_ids: list[int] = []
        for ku_id in ku_ids:
            int_id = snap.reverse_map.get(ku_id)
            if int_id is not None and int_id in snap.internal_of:
                id_to_ku[int_id] = ku_id
                int_ids.append(int_id)
        if not int_ids:
            return {}

        q = self._query_vector(snap, query_text)

        inner = snap.index.index  # type: ignore[attr-defined]
        arr = np.stack(
            [inner.reconstruct(snap.internal_of[i]) for i in int_ids]  # type: ignore[call-arg]
        ).astype(np.float32)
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

    def rebuild(self, units: list[KnowledgeUnit], *, batch_size: int = 20) -> int:
        """Atomic full rebuild: build new generation first, then swap manifest.

        Never deletes live on-disk index files before the new generation is
        committed, preventing online dense-retrieval outages during rebuilds.
        """
        base_gen = self._snapshot.generation
        if not units:
            # Empty rebuild: clear manifest/legacy files explicitly
            for path in (self._manifest_path(), self._index_path(), self._id_map_path()):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            with self._lock:
                self._snapshot = _EMPTY_SNAPSHOT
                self._loaded = True
            return 0

        all_vectors: list[list[float]] = []
        for i in range(0, len(units), batch_size):
            batch = units[i : i + batch_size]
            texts = [build_embedding_text(u) for u in batch]
            batch_vecs = self._provider.embed(texts)
            if len(batch_vecs) != len(batch):
                raise RuntimeError(
                    f"Embedding provider returned {len(batch_vecs)} vectors for {len(batch)} units"
                )
            all_vectors.extend(batch_vecs)

        dim = validate_vectors(all_vectors, len(units))
        new_idx = self._create_index(dim)
        arr = np.array(all_vectors, dtype=np.float32)
        faiss.normalize_L2(arr)
        ids = np.arange(len(units), dtype=np.int64)
        new_idx.add_with_ids(arr, ids)  # type: ignore[call-arg]

        id_map = {int(j): u.ku_id for j, u in enumerate(units)}
        reverse_map = {u.ku_id: int(j) for j, u in enumerate(units)}
        self._save_snapshot(
            new_idx, id_map, reverse_map, dim, len(units), base_gen
        )
        return len(units)
