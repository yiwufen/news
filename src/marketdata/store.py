"""marketdata SQLite 存储。

独立于知识库的 ``data/market.db``：缓存性质、可丢弃重建。WAL 模式 +
短连接（每次操作新开连接，用完显式关闭），避免多线程共享连接的锁问题。

美股扩展（news#37）不新增表、不改 schema：US 日 K 元数据落在既有
``meta`` 表（``history_us:{secid}``），US 快照币种按 secid 市场在读取时
追加，美股种子经 ``insert_missing_instruments`` 单事务 ``INSERT OR IGNORE``。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from src.marketdata.models import Instrument, KlineBar, Quote, USHistoryState
from src.marketdata.symbols import US_DOLLAR, is_us_secid

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS instruments (
    secid      TEXT PRIMARY KEY,
    symbol     TEXT NOT NULL,
    market     INTEGER NOT NULL,
    name       TEXT NOT NULL,
    pinyin     TEXT,
    asset_type TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_instruments_symbol ON instruments(symbol);
CREATE INDEX IF NOT EXISTS idx_instruments_name ON instruments(name);

CREATE TABLE IF NOT EXISTS quote_snapshot (
    secid       TEXT PRIMARY KEY,
    symbol      TEXT NOT NULL,
    name        TEXT NOT NULL,
    price       REAL, change_val REAL, change_pct REAL,
    open        REAL, high REAL, low REAL, pre_close REAL,
    volume      REAL, amount REAL,
    market_time TEXT NOT NULL,
    fetched_at  TEXT NOT NULL,
    source      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kline_daily (
    secid      TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    open  REAL NOT NULL,
    high  REAL NOT NULL,
    low   REAL NOT NULL,
    close REAL NOT NULL,
    volume REAL NOT NULL,
    amount REAL NOT NULL,
    PRIMARY KEY (secid, trade_date)
);
"""

UNIVERSE_SYNC_KEY = "universe_synced_at"
US_HISTORY_STATE_PREFIX = "history_us:"


def us_history_state_key(secid: str) -> str:
    return f"{US_HISTORY_STATE_PREFIX}{secid}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class MarketStore:
    """market.db 的同步存取层；异步调用方需自行下放线程。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        """短连接 + 事务边界：异常回滚，离开时显式关闭。"""
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(_SCHEMA)

    # ------------------------------------------------------------------
    # meta
    # ------------------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (key, value),
            )

    # ------------------------------------------------------------------
    # instruments
    # ------------------------------------------------------------------

    def replace_instruments(self, items: list[Instrument]) -> int:
        """原子替换 A股域（market 0/1）主数据，并记录同步时间。

        其他市场的行（港股 suggest 回写累积）不随 A股全量同步清除；
        items 中与存量同 secid 的行（如硬编码指数）按 REPLACE 覆盖。
        """
        now = _now_iso()
        with self._conn() as conn:
            conn.execute("DELETE FROM instruments WHERE market IN (0, 1)")
            conn.executemany(
                "INSERT OR REPLACE INTO instruments"
                " (secid, symbol, market, name, pinyin, asset_type, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        i.secid,
                        i.symbol,
                        i.market,
                        i.name,
                        i.pinyin,
                        i.asset_type,
                        now,
                    )
                    for i in items
                ],
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (UNIVERSE_SYNC_KEY, now),
            )
        return len(items)

    def insert_missing_instruments(self, items: Sequence[Instrument]) -> int:
        """单事务 ``INSERT OR IGNORE`` 补齐缺失主数据（美股种子冷启动）。

        禁止逐行 upsert 覆盖已有 suggest 回写记录；返回新插入行数。
        任何现有/新建 DB 都可立即离线搜索种子，表结构不变。
        """
        if not items:
            return 0
        now = _now_iso()
        with self._conn() as conn:
            cur = conn.executemany(
                "INSERT OR IGNORE INTO instruments"
                " (secid, symbol, market, name, pinyin, asset_type, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        i.secid,
                        i.symbol,
                        i.market,
                        i.name,
                        i.pinyin,
                        i.asset_type,
                        now,
                    )
                    for i in items
                ],
            )
            return cur.rowcount

    def upsert_instrument(self, item: Instrument) -> None:
        """suggest 兜底命中后回写，让下次解析走本地。"""
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO instruments"
                " (secid, symbol, market, name, pinyin, asset_type, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    item.secid,
                    item.symbol,
                    item.market,
                    item.name,
                    item.pinyin,
                    item.asset_type,
                    _now_iso(),
                ),
            )

    def get_instrument(self, secid: str) -> Instrument | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT secid, symbol, market, name, pinyin, asset_type"
                " FROM instruments WHERE secid = ?",
                (secid,),
            ).fetchone()
        return _row_to_instrument(row) if row else None

    def find_by_symbol(self, symbol: str) -> list[Instrument]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT secid, symbol, market, name, pinyin, asset_type"
                " FROM instruments WHERE symbol = ? ORDER BY asset_type, secid",
                (symbol,),
            ).fetchall()
        return [_row_to_instrument(r) for r in rows]

    def find_by_name(
        self, name: str, *, us_only: bool | None = None
    ) -> list[Instrument]:
        """精确名 + 包含名两段检索，精确命中优先。

        ``us_only`` 将市场过滤同时作用于 exact 与包含两个 SQL 分支：
        ``None`` 维持原公共行为；``True`` 只查 105/106/107；``False`` 排除之。
        """
        market_clause = ""
        params: tuple[object, ...]
        if us_only is True:
            market_clause = " AND market IN (105, 106, 107)"
        elif us_only is False:
            market_clause = " AND market NOT IN (105, 106, 107)"
        with self._conn() as conn:
            exact = conn.execute(
                "SELECT secid, symbol, market, name, pinyin, asset_type"
                f" FROM instruments WHERE name = ?{market_clause}"
                " ORDER BY asset_type, secid",
                (name,),
            ).fetchall()
            if exact:
                return [_row_to_instrument(r) for r in exact]
            params = (f"%{name}%", 20)
            like = conn.execute(
                "SELECT secid, symbol, market, name, pinyin, asset_type"
                f" FROM instruments WHERE name LIKE ?{market_clause}"
                " ORDER BY LENGTH(name), asset_type, secid LIMIT ?",
                params,
            ).fetchall()
        return [_row_to_instrument(r) for r in like]

    def find_by_pinyin_prefix(
        self, prefix: str, *, exclude_us: bool = False
    ) -> list[Instrument]:
        """拼音前缀检索；``exclude_us`` 在 LIMIT 之前排除美股行（resolver 恒开）。"""
        exclude_clause = " AND market NOT IN (105, 106, 107)" if exclude_us else ""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT secid, symbol, market, name, pinyin, asset_type"
                f" FROM instruments WHERE pinyin LIKE ?{exclude_clause}"
                " ORDER BY asset_type, secid LIMIT 20",
                (f"{prefix}%",),
            ).fetchall()
        return [_row_to_instrument(r) for r in rows]

    def count_instruments(self) -> int:
        with self._conn() as conn:
            row = conn.execute("SELECT COUNT(*) FROM instruments").fetchone()
        return int(row[0]) if row else 0

    def list_instruments(
        self, *, asset_type: str | None = None
    ) -> list[Instrument]:
        """返回本地主数据列表（按 market, secid 确定性排序）。"""
        with self._conn() as conn:
            if asset_type is not None:
                rows = conn.execute(
                    "SELECT secid, symbol, market, name, pinyin, asset_type"
                    " FROM instruments WHERE asset_type = ?"
                    " ORDER BY market ASC, secid ASC",
                    (asset_type,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT secid, symbol, market, name, pinyin, asset_type"
                    " FROM instruments ORDER BY market ASC, secid ASC"
                ).fetchall()
        return [_row_to_instrument(r) for r in rows]

    # ------------------------------------------------------------------
    # quote_snapshot
    # ------------------------------------------------------------------

    def upsert_snapshots(self, quotes: list[Quote]) -> None:
        now = _now_iso()
        with self._conn() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO quote_snapshot"
                " (secid, symbol, name, price, change_val, change_pct, open,"
                "  high, low, pre_close, volume, amount, market_time,"
                "  fetched_at, source)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        q.secid,
                        q.symbol,
                        q.name,
                        q.price,
                        q.change,
                        q.change_pct,
                        q.open,
                        q.high,
                        q.low,
                        q.pre_close,
                        q.volume,
                        q.amount,
                        q.market_time.isoformat(),
                        now,
                        q.source,
                    )
                    for q in quotes
                ],
            )

    def get_snapshots(self, secids: list[str]) -> dict[str, dict[str, object]]:
        if not secids:
            return {}
        placeholders = ",".join("?" for _ in secids)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT secid, symbol, name, price, change_val, change_pct,"
                " open, high, low, pre_close, volume, amount, market_time,"
                " fetched_at, source FROM quote_snapshot"
                f" WHERE secid IN ({placeholders})",
                secids,
            ).fetchall()
        result: dict[str, dict[str, object]] = {}
        for r in rows:
            row: dict[str, object] = {
                "secid": r[0],
                "symbol": r[1],
                "name": r[2],
                "price": r[3],
                "change": r[4],
                "change_pct": r[5],
                "open": r[6],
                "high": r[7],
                "low": r[8],
                "pre_close": r[9],
                "volume": r[10],
                "amount": r[11],
                "market_time": r[12],
                "fetched_at": r[13],
                "source": r[14],
                "stale": True,  # 快照表读出的一律视为可能过期
                "as_of": r[12],  # 数据时间（交易所行情时间）
            }
            # 快照策略按 secid 市场确定币种：US 行追加 USD，无 schema 迁移；
            # 原始 market_time / fetched_at / as_of 原样保持
            if is_us_secid(r[0]):
                row["currency"] = US_DOLLAR
            result[r[0]] = row
        return result

    # ------------------------------------------------------------------
    # kline_daily
    # ------------------------------------------------------------------

    @staticmethod
    def _write_us_state(
        conn: sqlite3.Connection, bars: Sequence[KlineBar], us_state: USHistoryState | None
    ) -> None:
        """在同一事务内，按 bars 的同一 secid 写入 US 历史元数据（旧调用不写）。"""
        if us_state is None or not bars:
            return
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (us_history_state_key(bars[0].secid), us_state.to_json()),
        )

    def insert_klines(
        self,
        bars: list[KlineBar],
        *,
        us_state: USHistoryState | None = None,
    ) -> int:
        """只插入本地缺失的日期（主键冲突忽略），返回新插入行数。"""
        if not bars:
            return 0
        with self._conn() as conn:
            cur = conn.executemany(
                "INSERT OR IGNORE INTO kline_daily"
                " (secid, trade_date, open, high, low, close, volume, amount)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        b.secid,
                        b.trade_date,
                        b.open,
                        b.high,
                        b.low,
                        b.close,
                        b.volume,
                        b.amount,
                    )
                    for b in bars
                ],
            )
            self._write_us_state(conn, bars, us_state)
            return cur.rowcount

    def upsert_klines(
        self,
        bars: list[KlineBar],
        *,
        us_state: USHistoryState | None = None,
    ) -> None:
        """按日期覆盖写（INSERT OR REPLACE）。

        增量合并用：盘中/收盘后当日 close 会随最新价变化，IGNORE 语义
        会让首次落库的盘中价永远无法更新。
        """
        if not bars:
            return
        with self._conn() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO kline_daily"
                " (secid, trade_date, open, high, low, close, volume, amount)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        b.secid,
                        b.trade_date,
                        b.open,
                        b.high,
                        b.low,
                        b.close,
                        b.volume,
                        b.amount,
                    )
                    for b in bars
                ],
            )
            self._write_us_state(conn, bars, us_state)

    def count_klines(self, secid: str) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM kline_daily WHERE secid = ?", (secid,)
            ).fetchone()
        return int(row[0]) if row else 0

    def count_klines_range(
        self, secid: str, start: str | None = None, end: str | None = None
    ) -> int:
        """区间内日K根数（US 备源有界序列判断是否需要主源补齐）。"""
        clauses = ["secid = ?"]
        params: list[object] = [secid]
        if start:
            clauses.append("trade_date >= ?")
            params.append(start)
        if end:
            clauses.append("trade_date <= ?")
            params.append(end)
        where = " AND ".join(clauses)
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) FROM kline_daily WHERE {where}", params
            ).fetchone()
        return int(row[0]) if row else 0

    def replace_klines(
        self,
        secid: str,
        bars: list[KlineBar],
        *,
        us_state: USHistoryState | None = None,
    ) -> None:
        """除权重拉时整段替换该 secid 的日K（US 元数据同事务写入）。"""
        if not bars:
            return
        with self._conn() as conn:
            conn.execute("DELETE FROM kline_daily WHERE secid = ?", (secid,))
            conn.executemany(
                "INSERT OR REPLACE INTO kline_daily"
                " (secid, trade_date, open, high, low, close, volume, amount)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        b.secid,
                        b.trade_date,
                        b.open,
                        b.high,
                        b.low,
                        b.close,
                        b.volume,
                        b.amount,
                    )
                    for b in bars
                ],
            )
            self._write_us_state(conn, bars, us_state)

    # ------------------------------------------------------------------
    # US 历史元数据与区间
    # ------------------------------------------------------------------

    def get_us_history_state(self, secid: str) -> USHistoryState:
        """读取 ``history_us:{secid}``；缺失/坏 JSON 用保守默认并记录日志。

        保守默认 ``limited=True, finalized_through=None`` 让读过历史却没有
        状态的旧库按“可能只有备源范围、最新一根未定稿”自动恢复。
        """
        raw = self.get_meta(us_history_state_key(secid))
        if raw is None:
            return USHistoryState(limited=True, finalized_through=None)
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("state is not an object")
        except ValueError:
            logger.warning(
                "us history state for %s is corrupt; using conservative default",
                secid,
            )
            return USHistoryState(limited=True, finalized_through=None)
        return USHistoryState.from_json(raw)

    def set_us_history_state(self, secid: str, state: USHistoryState) -> None:
        """仅更新元数据（bars 不变时使用；与 bars 同写时走 insert/upsert/replace）。"""
        self.set_meta(us_history_state_key(secid), state.to_json())

    def kline_date_bounds(self, secid: str) -> tuple[str | None, str | None, int]:
        """``(min_date, max_date, count)``；无数据为 ``(None, None, 0)``。"""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT MIN(trade_date), MAX(trade_date), COUNT(*)"
                " FROM kline_daily WHERE secid = ?",
                (secid,),
            ).fetchone()
        if not row:
            return None, None, 0
        return row[0], row[1], int(row[2])

    def kline_dates(self, secid: str) -> set[str]:
        """本地已有交易日集合（整段替换校验全覆盖时调用）。"""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT trade_date FROM kline_daily WHERE secid = ?", (secid,)
            ).fetchall()
        return {r[0] for r in rows}

    def select_klines(
        self, secid: str, start: str | None = None, end: str | None = None
    ) -> list[KlineBar]:
        """升序返回区间内日K；不限区间时返回全部。"""
        clauses = ["secid = ?"]
        params: list[object] = [secid]
        if start:
            clauses.append("trade_date >= ?")
            params.append(start)
        if end:
            clauses.append("trade_date <= ?")
            params.append(end)
        where = " AND ".join(clauses)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT secid, trade_date, open, high, low, close, volume,"
                f" amount FROM kline_daily WHERE {where} ORDER BY trade_date",
                params,
            ).fetchall()
        return [
            KlineBar(
                secid=r[0],
                trade_date=r[1],
                open=r[2],
                high=r[3],
                low=r[4],
                close=r[5],
                volume=r[6],
                amount=r[7],
            )
            for r in rows
        ]

    def max_kline_date(self, secid: str) -> str | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT MAX(trade_date) FROM kline_daily WHERE secid = ?",
                (secid,),
            ).fetchone()
        return row[0] if row and row[0] else None

    def tail_klines(self, secid: str, n: int = 2) -> list[KlineBar]:
        """最近 n 根（升序返回），供增量合并时的除权比对。"""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT secid, trade_date, open, high, low, close, volume,"
                " amount FROM kline_daily WHERE secid = ?"
                " ORDER BY trade_date DESC LIMIT ?",
                (secid, n),
            ).fetchall()
        bars = [
            KlineBar(
                secid=r[0],
                trade_date=r[1],
                open=r[2],
                high=r[3],
                low=r[4],
                close=r[5],
                volume=r[6],
                amount=r[7],
            )
            for r in rows
        ]
        return list(reversed(bars))


def _row_to_instrument(r: tuple) -> Instrument:
    return Instrument(
        secid=r[0],
        symbol=r[1],
        market=int(r[2]),
        name=r[3],
        pinyin=r[4],
        asset_type=r[5],
    )
