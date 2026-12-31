#!/usr/bin/env python3
"""Export user feedback from ``data/feedback.db`` into structured eval candidate queues."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.knowledge_base import format_canonical_utc
from src.paths import DEFAULT_FEEDBACK_DB_PATH
from src.sync_api.constants import FEEDBACK_LABELS, FEEDBACK_STATUSES
from src.sync_api.cursor import parse_sync_time_bound

_PROTECTED_FILENAMES = frozenset({
    "golden_dataset_v3.json",
    "baseline.json",
    "eval_snapshot.db",
})


def _assert_safe_output_path(output_path: Path) -> None:
    candidate_names = {
        output_path.name.lower(),
        output_path.resolve().name.lower(),
    }
    if candidate_names & _PROTECTED_FILENAMES:
        raise ValueError(
            f"Refusing to overwrite protected eval artifact: {output_path}"
        )


def _write_json_atomic(out_path: Path, payload: dict[str, Any]) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_path, out_path)


def export_feedback(
    *,
    feedback_db_path: str | Path = DEFAULT_FEEDBACK_DB_PATH,
    output_path: str | Path = ".tmp/feedback_candidates.json",
    status: str | None = "pending",
    label: str | None = None,
    since: str | None = None,
    until: str | None = None,
    mark_exported: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Read feedback rows, aggregate summary stats, and optionally write eval candidates."""
    out_path = Path(output_path)
    _assert_safe_output_path(out_path)

    if status is not None and status not in FEEDBACK_STATUSES:
        raise ValueError(f"Invalid status {status!r}; expected one of {FEEDBACK_STATUSES}")
    if label is not None and label not in FEEDBACK_LABELS:
        raise ValueError(f"Invalid label {label!r}; expected one of {FEEDBACK_LABELS}")

    since_utc = parse_sync_time_bound(since, is_upper=False) if since else None
    until_utc = parse_sync_time_bound(until, is_upper=True) if until else None

    db_path = Path(feedback_db_path)
    rows: list[sqlite3.Row] = []
    if db_path.exists():
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            table_exists = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ku_feedback'"
                ).fetchone()
                is not None
            )
            if table_exists:
                clauses: list[str] = []
                params: list[Any] = []
                if status is not None:
                    clauses.append("status = ?")
                    params.append(status)
                if label is not None:
                    clauses.append("label = ?")
                    params.append(label)
                if since_utc is not None:
                    clauses.append("created_at >= ?")
                    params.append(since_utc)
                if until_utc is not None:
                    clauses.append("created_at <= ?")
                    params.append(until_utc)
                where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
                rows = conn.execute(
                    f"""
                    SELECT feedback_id, caller_id, external_id, ku_id, entity_id,
                           cluster_id, label, expected_role, expected_entity_id,
                           reason_code, comment, source_context, ku_snapshot_json,
                           status, submitted_at, created_at, exported_at
                    FROM ku_feedback
                    {where}
                    ORDER BY created_at ASC, feedback_id ASC
                    """,
                    params,
                ).fetchall()
        finally:
            conn.close()

    by_label: Counter[str] = Counter()
    by_unit_type: Counter[str] = Counter()
    by_source_name: Counter[str] = Counter()
    by_reason_code: Counter[str] = Counter()
    misattributed_entities: Counter[str] = Counter()

    attribution_role_cases: list[dict[str, Any]] = []
    noise_filter_cases: list[dict[str, Any]] = []
    useful_relevance_cases: list[dict[str, Any]] = []
    exported_ids: list[str] = []

    for row in rows:
        exported_ids.append(row["feedback_id"])
        lbl = row["label"]
        by_label[lbl] += 1
        if row["reason_code"]:
            by_reason_code[row["reason_code"]] += 1

        try:
            ku_snapshot = json.loads(row["ku_snapshot_json"]) if row["ku_snapshot_json"] else {}
        except json.JSONDecodeError:
            ku_snapshot = {}
        try:
            source_context = json.loads(row["source_context"]) if row["source_context"] else {}
        except json.JSONDecodeError:
            source_context = {}

        if isinstance(ku_snapshot, dict):
            ut = ku_snapshot.get("unit_type")
            if ut:
                by_unit_type[str(ut)] += 1
            src = ku_snapshot.get("source")
            if isinstance(src, dict) and src.get("source_name"):
                by_source_name[str(src["source_name"])] += 1

        base_case = {
            "feedback_id": row["feedback_id"],
            "caller_id": row["caller_id"],
            "ku_id": row["ku_id"],
            "entity_id": row["entity_id"],
            "cluster_id": row["cluster_id"],
            "reason_code": row["reason_code"],
            "comment": row["comment"],
            "source_context": source_context,
            "ku_snapshot": ku_snapshot,
            "created_at": row["created_at"],
        }

        if lbl == "wrong_attribution":
            if row["entity_id"]:
                misattributed_entities[row["entity_id"]] += 1
            attribution_role_cases.append(
                {
                    **base_case,
                    "expected_role": row["expected_role"],
                    "expected_entity_id": row["expected_entity_id"],
                }
            )
        elif lbl == "noise":
            noise_filter_cases.append(base_case)
        elif lbl == "useful":
            useful_relevance_cases.append(base_case)

    exported_at = format_canonical_utc(datetime.now(UTC))
    payload: dict[str, Any] = {
        "metadata": {
            "exported_at": exported_at,
            "feedback_db": str(db_path),
            "filters": {
                "status": status,
                "label": label,
                "since": since_utc,
                "until": until_utc,
            },
            "total_records": len(rows),
            "counts_by_label": dict(by_label),
            "counts_by_unit_type": dict(by_unit_type),
            "counts_by_source_name": dict(by_source_name),
            "counts_by_reason_code": dict(by_reason_code),
            "top_misattributed_entities": [
                {"entity_id": eid, "count": cnt}
                for eid, cnt in misattributed_entities.most_common(20)
            ],
            "dry_run": dry_run,
            "marked_exported": False,
        },
        "queues": {
            "attribution_role_cases": attribution_role_cases,
            "noise_filter_cases": noise_filter_cases,
            "useful_relevance_cases": useful_relevance_cases,
        },
    }

    if dry_run:
        return payload

    _write_json_atomic(out_path, payload)

    if mark_exported and exported_ids and db_path.exists():
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.executemany(
                "UPDATE ku_feedback SET status = 'exported', exported_at = ? WHERE feedback_id = ?",
                [(exported_at, fid) for fid in exported_ids],
            )
            conn.commit()
            payload["metadata"]["marked_exported"] = True
        finally:
            conn.close()
        # Refresh persisted JSON atomically so disk metadata matches stdout/return value
        _write_json_atomic(out_path, payload)

    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export user feedback from feedback.db into eval candidate queues."
    )
    parser.add_argument(
        "--feedback-db",
        default=DEFAULT_FEEDBACK_DB_PATH,
        help="Path to feedback SQLite database (default: data/feedback.db)",
    )
    parser.add_argument(
        "--status",
        default="pending",
        choices=[*FEEDBACK_STATUSES, "all"],
        help="Filter by feedback status (default: pending; use 'all' for all statuses)",
    )
    parser.add_argument(
        "--label",
        default=None,
        choices=list(FEEDBACK_LABELS),
        help="Optional filter by feedback label",
    )
    parser.add_argument("--since", default=None, help="Lower created_at bound (ISO date/datetime)")
    parser.add_argument("--until", default=None, help="Upper created_at bound (ISO date/datetime)")
    parser.add_argument(
        "--output",
        default=".tmp/feedback_candidates.json",
        help="Output JSON path (default: .tmp/feedback_candidates.json)",
    )
    parser.add_argument(
        "--mark-exported",
        action="store_true",
        help="Mark exported records as status='exported' after atomic file write",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print summary report without writing output file or updating database",
    )
    args = parser.parse_args(argv)

    status_filter = None if args.status == "all" else args.status
    result = export_feedback(
        feedback_db_path=args.feedback_db,
        output_path=args.output,
        status=status_filter,
        label=args.label,
        since=args.since,
        until=args.until,
        mark_exported=args.mark_exported,
        dry_run=args.dry_run,
    )
    print(json.dumps(result["metadata"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
