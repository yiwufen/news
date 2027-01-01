"""Read-only coverage of saved unit IDs by the active, published vector map."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import time
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from src.offline_health import readonly

logger = logging.getLogger(__name__)


class Coverage(NamedTuple):
    state: str
    missing_units: int | None


def _signature(path: Path) -> tuple[int, int, int]:
    stat = path.stat()
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


@lru_cache(maxsize=4)
def _compare(
    path: str, map_path: Path, digest: str | None, total: int,
    db_identity: tuple[int, int, int], map_signature: tuple[int, int, int], minute: int,
) -> int:
    # Cache only the scalar result. No FAISS load, payloads, or growing failure
    # journal. An unrelated success cannot compensate for a missing unit ID.
    raw = map_path.read_bytes()
    if digest is not None and hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError
    mapping = json.loads(raw)
    if not isinstance(mapping, dict) or len(mapping) != total:
        raise ValueError
    ids = set(mapping.values())
    if len(ids) != total or not all(isinstance(v, str) and v for v in ids):
        raise ValueError
    with closing(readonly(path)) as db:
        return sum(row[0] not in ids for row in db.execute("SELECT ku_id FROM knowledge_units"))


def vector_coverage(path: str) -> Coverage:
    """Derive missing IDs from durable data, including after restart or rollback."""
    directory = Path(path).parent / "vector_db"
    pointer = directory / "manifest.json"
    try:
        with closing(readonly(path)) as db:
            db.execute("SELECT ku_id FROM knowledge_units LIMIT 0")
            count = db.execute("SELECT count(*) FROM knowledge_units").fetchone()[0]
            identity = (Path(path).stat().st_ino, db.execute("PRAGMA schema_version").fetchone()[0], count)
        if not pointer.exists():
            if (directory / "faiss.index").exists() or (directory / "id_map.json").exists():
                return Coverage("unverified", None)
            if not count:
                return Coverage("empty", 0)
            # A failed first publication leaves the writer lock file. A DB
            # without any evidence of vector configuration may be FTS-only.
            return Coverage("incomplete" if directory.exists() else "unknown", count)
        version = _signature(pointer)
        data = json.loads(pointer.read_bytes())
        if not isinstance(data, dict) or not data.get("embedding_space"):
            return Coverage("unverified", None)
        if not re.fullmatch(r"[0-9a-f]{64}", data["embedding_space"]):
            raise ValueError
        token = str(data.get("token", data["generation"]))
        if (not re.fullmatch(r"[0-9]+(?:-[0-9a-f]{32})?", token)
                or data["id_map_file"] != f"id_map.{token}.json"
                or data["index_file"] != f"faiss.{token}.index"):
            raise ValueError
        map_path = directory / data["id_map_file"]
        size = (directory / data["index_file"]).stat().st_size
        if not size or size != data.get("index_bytes", size):
            raise ValueError
        missing = _compare(path, map_path, data.get("id_map_sha256"), data["ntotal"],
                           identity, _signature(map_path), int(time.monotonic() // 60))
        if _signature(pointer) != version:
            raise ValueError
        return Coverage("incomplete" if missing else "complete", missing)
    except (OSError, sqlite3.Error, KeyError, ValueError, TypeError, RecursionError):
        logger.warning("Vector coverage unavailable")
        return Coverage("unknown", None)
