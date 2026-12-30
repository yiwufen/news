"""Multi-source collector scheduler with per-source intervals and backoff isolation."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from collectors.base import ArticleCollector, CollectRunStats
from collectors.cninfo_collector import CninfoCollector
from collectors.database import Database
from collectors.eastmoney_crawler import EastMoneyCrawler
from collectors.hkexnews_collector import HkexnewsCollector

logger = logging.getLogger(__name__)

DEFAULT_COLLECTOR_SOURCES: tuple[str, ...] = ("eastmoney", "cninfo", "hkexnews")


@dataclass
class SourceSchedule:
    """Scheduling state for a single collector source."""

    collector: ArticleCollector
    interval: float = 900.0
    limit: int = 100
    consecutive_errors: int = 0
    next_run_at: float = 0.0


def parse_sources_arg(raw: str | Sequence[str] | None) -> list[str]:
    """Parse comma-separated or list source names, falling back to env / defaults."""
    if raw is None:
        env_val = os.environ.get("COLLECTOR_SOURCES", "").strip()
        if not env_val:
            return list(DEFAULT_COLLECTOR_SOURCES)
        parts = [p.strip().lower() for p in env_val.split(",") if p.strip()]
        return parts or list(DEFAULT_COLLECTOR_SOURCES)

    if isinstance(raw, str):
        parts = [p.strip().lower() for p in raw.split(",") if p.strip()]
        return parts or list(DEFAULT_COLLECTOR_SOURCES)

    parts = [str(p).strip().lower() for p in raw if str(p).strip()]
    return parts or list(DEFAULT_COLLECTOR_SOURCES)


def build_default_collectors(
    sources: str | Sequence[str] | None = None,
    *,
    db_path: str = "data/news.db",
) -> list[ArticleCollector]:
    """Instantiate configured collectors by name."""
    selected = parse_sources_arg(sources)
    collectors: list[ArticleCollector] = []
    seen: set[str] = set()

    include_gem = os.environ.get("HKEX_INCLUDE_GEM", "0").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    cninfo_plate = os.environ.get("CNINFO_PLATE", "").strip()

    for name in selected:
        if name in seen:
            continue
        seen.add(name)
        if name == "eastmoney":
            collectors.append(EastMoneyCrawler(db_path=db_path))
        elif name == "cninfo":
            collectors.append(CninfoCollector(plate=cninfo_plate))
        elif name == "hkexnews":
            collectors.append(HkexnewsCollector(include_gem=include_gem))
        else:
            raise ValueError(
                f"Unknown collector source {name!r}; expected one of {DEFAULT_COLLECTOR_SOURCES}"
            )
    return collectors


class MultiSourceCollectorRunner:
    """Runs multiple ``ArticleCollector`` instances with independent error backoff."""

    def __init__(
        self,
        db: Database,
        schedules: Sequence[SourceSchedule],
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_backoff_power: int = 5,
    ) -> None:
        self.db = db
        self.schedules = list(schedules)
        self._clock = clock
        self._sleep = sleep_fn
        self._max_backoff_power = max(0, max_backoff_power)

    @classmethod
    def from_collectors(
        cls,
        db: Database,
        collectors: Sequence[ArticleCollector],
        *,
        interval: float = 900.0,
        limit: int = 100,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> MultiSourceCollectorRunner:
        schedules = [
            SourceSchedule(collector=c, interval=interval, limit=limit)
            for c in collectors
        ]
        return cls(db=db, schedules=schedules, clock=clock, sleep_fn=sleep_fn)

    def run_due(self) -> list[CollectRunStats]:
        """Run every schedule whose ``next_run_at`` is due now."""
        now = self._clock()
        results: list[CollectRunStats] = []

        for sched in self.schedules:
            if now < sched.next_run_at:
                continue

            stats = sched.collector.collect_once(self.db, limit=sched.limit)
            results.append(stats)

            if stats.failed:
                sched.consecutive_errors += 1
                backoff_power = min(
                    sched.consecutive_errors - 1, self._max_backoff_power
                )
                delay = sched.interval * (2**backoff_power)
                if stats.retry_after is not None:
                    delay = max(delay, stats.retry_after)
                sched.next_run_at = now + delay
                logger.warning(
                    "Collector %s failed (consecutive=%d, error=%s); next run in %.1fs",
                    sched.collector.name,
                    sched.consecutive_errors,
                    stats.error,
                    delay,
                )
            else:
                sched.consecutive_errors = 0
                delay = sched.interval
                if stats.retry_after is not None:
                    delay = max(delay, stats.retry_after)
                sched.next_run_at = now + delay
                logger.info(
                    "Collector %s finished: fetched=%d inserted=%d skipped=%d",
                    sched.collector.name,
                    stats.fetched,
                    stats.inserted,
                    stats.skipped,
                )

        return results

    def run_once(self) -> list[CollectRunStats]:
        """Force-run all schedules once regardless of ``next_run_at``."""
        now = self._clock()
        for sched in self.schedules:
            sched.next_run_at = now
        return self.run_due()

    def run_forever(self, *, max_cycles: int | None = None) -> None:
        """Continuously run due collectors until *max_cycles* (if given) completes."""
        cycles = 0
        while True:
            self.run_due()
            cycles += 1
            if max_cycles is not None and cycles >= max_cycles:
                break
            if not self.schedules:
                break
            now = self._clock()
            next_due = min(s.next_run_at for s in self.schedules)
            wait_seconds = max(0.0, next_due - now)
            if wait_seconds > 0:
                self._sleep(wait_seconds)
