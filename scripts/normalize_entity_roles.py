#!/usr/bin/env python3
"""Normalize historical free-text ``entities[].role`` values in a production ``news.db``.

Defaults to ``--dry-run`` (read-only). Pass ``--apply`` to persist normalized roles.
Refuses to modify frozen evaluation fixture databases (``eval_snapshot.db``).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.paths import DEFAULT_DB_PATH
from src.schemas.enums import normalize_entity_role


def normalize_db_entity_roles(
    db_path: str | Path = DEFAULT_DB_PATH,
    *,
    apply: bool = False,
) -> dict[str, Any]:
    """Scan and optionally normalize ``entities[].role`` values in ``knowledge_units.payload``."""
    target = Path(db_path)
    if apply and target.name == "eval_snapshot.db":
        raise ValueError("Refusing to modify frozen eval_snapshot.db")
    if not target.exists():
        raise FileNotFoundError(f"Database not found: {target}")

    before_dist: Counter[str] = Counter()
    after_dist: Counter[str] = Counter()
    updates: list[tuple[str, str]] = []
    total_units = 0
    total_refs = 0

    conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT ku_id, payload FROM knowledge_units ORDER BY ku_id ASC"
        ).fetchall()
        total_units = len(rows)

        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            entities = payload.get("entities")
            if not isinstance(entities, list):
                continue

            changed = False
            for ent in entities:
                if not isinstance(ent, dict):
                    continue
                total_refs += 1
                raw_role = ent.get("role")
                before_key = "<null>" if raw_role is None else str(raw_role)
                before_dist[before_key] += 1

                if raw_role is None:
                    after_dist["<null>"] += 1
                    continue

                canonical = normalize_entity_role(raw_role).value
                after_dist[canonical] += 1
                if canonical != raw_role:
                    ent["role"] = canonical
                    changed = True

            if changed:
                updates.append(
                    (json.dumps(payload, ensure_ascii=False), row["ku_id"])
                )

        if apply and updates:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.executemany(
                "UPDATE knowledge_units SET payload = ?, updated_at = CURRENT_TIMESTAMP WHERE ku_id = ?",
                updates,
            )
            conn.commit()
    finally:
        conn.close()

    unknown_before = before_dist.get("unknown", 0) + before_dist.get("<null>", 0)
    unknown_after = after_dist.get("unknown", 0) + after_dist.get("<null>", 0)
    return {
        "db_path": str(target),
        "apply": apply,
        "total_units": total_units,
        "total_entity_refs": total_refs,
        "units_modified": len(updates),
        "unknown_or_null_before": unknown_before,
        "unknown_or_null_after": unknown_after,
        "before_distribution": dict(before_dist.most_common()),
        "after_distribution": dict(after_dist.most_common()),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Normalize historical entities[].role values in knowledge_units.payload."
    )
    parser.add_argument(
        "--db",
        default=DEFAULT_DB_PATH,
        help="Path to news SQLite database (default: data/news.db)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Persist changes to database (default is read-only dry-run)",
    )
    args = parser.parse_args(argv)
    report = normalize_db_entity_roles(args.db, apply=args.apply)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
