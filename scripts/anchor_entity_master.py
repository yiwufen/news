"""Idempotent CLI for anchoring entities to marketdata stock master data.

Usage:
    uv run python scripts/anchor_entity_master.py --db data/news.db --market-db data/market.db
    uv run python scripts/anchor_entity_master.py --db data/news.db --market-db data/market.db --execute
    uv run python scripts/anchor_entity_master.py --db data/news.db --market-db data/market.db --mode seed --execute
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Literal, Sequence

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.entities import EntityRepository
from src.entity_master import EntityMasterIndex, anchor_entities_with_master
from src.knowledge_base import bump_corpus_version
from src.knowledge_graph_sync import KnowledgeGraphSync
from src.paths import DEFAULT_DB_PATH

logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Anchor existing entities to marketdata stock master data (short_name / secid)."
    )
    parser.add_argument(
        "--db",
        default=DEFAULT_DB_PATH,
        help="Path to the main knowledge SQLite database (default: data/news.db).",
    )
    parser.add_argument(
        "--market-db",
        default=str(PROJECT_ROOT / "data" / "market.db"),
        help="Path to marketdata SQLite database (default: data/market.db).",
    )
    parser.add_argument(
        "--mode",
        choices=("backfill", "seed"),
        default="backfill",
        help="backfill: only update existing entities; seed: backfill + seed missing listed stocks.",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Audit and preview changes without writing (default).",
    )
    group.add_argument(
        "--execute",
        action="store_true",
        default=False,
        help="Persist changes to SQLite, sync Neo4j (unless --no-graph), and bump corpus_version.",
    )
    parser.add_argument(
        "--no-graph",
        action="store_true",
        default=False,
        help="Skip Neo4j incremental sync after persisting.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = build_parser().parse_args(argv)
    dry_run = not args.execute
    mode: Literal["backfill", "seed"] = args.mode

    master_index = EntityMasterIndex.from_market_db(args.market_db)
    if master_index.is_empty:
        logger.warning("Market master index at %s is empty.", args.market_db)

    entity_repo = EntityRepository(args.db)
    report, updated_entities = anchor_entities_with_master(
        entity_repo,
        master_index,
        mode=mode,
        dry_run=dry_run,
    )

    graph_synced = 0
    graph_errors: list[str] = []
    corpus_version: int | None = None

    if not dry_run and updated_entities:
        if not args.no_graph:
            try:
                stats = KnowledgeGraphSync().sync(updated_entities, [])
                graph_synced = stats["entities_created"]
                graph_errors = stats["errors"]
            except Exception as exc:  # noqa: BLE001
                graph_errors = [str(exc)]
                logger.warning("Neo4j sync failed (SQLite already committed): %s", exc)
        corpus_version = bump_corpus_version(args.db)

    summary = {
        "mode": report.mode,
        "dry_run": report.dry_run,
        "master_instruments": len(master_index),
        "scanned": report.scanned,
        "anchored": report.anchored,
        "short_name_updated": report.short_name_updated,
        "curated_updated": report.curated_updated,
        "seeded": report.seeded,
        "skipped": report.skipped,
        "total_written": report.total_written,
        "conflicts_count": len(report.conflicts),
        "conflicts": [
            {
                "kind": c.kind,
                "entity_id": c.entity_id,
                "canonical_name": c.canonical_name,
                "target_secid": c.target_secid,
                "reason": c.reason,
                "winner_entity_id": c.winner_entity_id,
            }
            for c in report.conflicts
        ],
        "graph_synced": graph_synced,
        "graph_errors": graph_errors,
        "corpus_version": corpus_version,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
