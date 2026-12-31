"""marketdata provider 解析测试。

fixtures 为 2026-09-21 盘中实测抓取的真实响应（含停牌、港股、指数、
干扰项等真实形态），锁定上游 schema 契约。

news#37：美股 fixtures 为 2026-12-31 06:30–07:15 UTC（美东 2026-12-30 收盘后）
只读采集的原始字节（见 tests/fixtures/marketdata/us_capture_notes.md）；业务边界
（800 截断、畸形、429/TLS）用 MockTransport 构造并显式标为 synthetic。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from src.marketdata.market_time import reset_zone_cache, us_kline_finalized, us_market_open
from src.marketdata.models import Instrument
from src.marketdata.providers.eastmoney import (
    EastMoneyProvider,
    parse_kline_payload,
    parse_quote_payload,
    parse_suggest_payload,
    parse_us_kline_payload,
)
from src.marketdata.providers.base import ProviderError
from src.marketdata.providers.sina import parse_sina_list_rows
from src.marketdata.providers.tencent import (
    TencentProvider,
    parse_tencent_klines,
    parse_tencent_quotes,
    secid_to_tencent,
    secid_to_tencent_history,
)
from src.marketdata.providers.us_http import (
    MIN_RATE_LIMIT_COOLDOWN,
    USRequestGate,
    endpoint_key,
    parse_retry_after,
    us_get,
)
from src.marketdata.quotes import AllSourcesUnavailable, MarketDataSettings, QuoteService
from src.marketdata.store import MarketStore
from src.marketdata.symbols import US_MARKETS

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "marketdata"


def _load_json(name: str) -> dict[str, object]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _load_text(name: str, encoding: str = "utf-8") -> str:
    return (FIXTURES / name).read_bytes().decode(encoding)


@pytest.fixture(autouse=True)
def _fallback_zone(monkeypatch: pytest.MonkeyPatch):
    """测试机可能无 tzdata：统一走标准库回退分支，断言值两分支相同。"""
    from src.marketdata import market_time

    monkeypatch.setattr(market_time, "_lookup_zone", lambda: None)
    reset_zone_cache()
    yield
    reset_zone_cache()


# ---------------------------------------------------------------------------
# EastMoney
# ---------------------------------------------------------------------------


class TestParseQuotePayload:
    def test_real_payload_a_share(self) -> None:
        quotes = parse_quote_payload(_load_json("eastmoney_ulist.json"))
        assert "1.600519" in quotes
        q = quotes["1.600519"]
        assert q.symbol == "600519"
        assert q.name == "贵州茅台"
        assert q.price == pytest.approx(1251.81)
        assert q.pre_close == pytest.approx(1257.12)
        assert q.change == pytest.approx(1251.81 - 1257.12)
        assert q.change_pct == pytest.approx(-0.42)
        assert q.open == pytest.approx(1259.0)
        assert q.high == pytest.approx(1259.95)
        assert q.low == pytest.approx(1250.8)
        assert q.volume == pytest.approx(14752)
        assert q.amount == pytest.approx(1849347311.0)
        assert q.source == "eastmoney"
        assert q.market_time.isoformat().startswith("2026-09-21T")

    def test_real_payload_hk_and_index(self) -> None:
        quotes = parse_quote_payload(_load_json("eastmoney_ulist.json"))
        assert "116.00700" in quotes and quotes["116.00700"].name == "腾讯控股"
        assert "1.000001" in quotes and quotes["1.000001"].name == "上证指数"
        assert "100.HSI" in quotes and quotes["100.HSI"].name == "恒生指数"

    def test_suspended_stock_fields_become_none(self) -> None:
        payload = {
            "rc": 0,
            "data": {
                "diff": [
                    {
                        "f2": "-",
                        "f3": "-",
                        "f12": "600519",
                        "f13": 1,
                        "f14": "贵州茅台",
                        "f18": "-",
                        "f124": 1789961050,
                    }
                ]
            },
        }
        q = parse_quote_payload(payload)["1.600519"]
        assert q.price is None
        assert q.change is None
        assert q.name == "贵州茅台"

    def test_rc_nonzero_raises(self) -> None:
        with pytest.raises(ValueError, match="rc"):
            parse_quote_payload({"rc": -1, "data": {}})

    def test_missing_diff_raises(self) -> None:
        with pytest.raises(ValueError, match="diff"):
            parse_quote_payload({"rc": 0, "data": None})

    def test_item_missing_required_field_raises(self) -> None:
        payload = {
            "rc": 0,
            "data": {"diff": [{"f12": "600519", "f13": 1}]},  # 无 f14/f124
        }
        with pytest.raises(ValueError, match="f14/f124"):
            parse_quote_payload(payload)


class TestParseKlinePayload:
    def test_real_payload(self) -> None:
        bars = parse_kline_payload(_load_json("eastmoney_kline.json"))
        assert len(bars) == 5
        assert all(b.secid == "1.600519" for b in bars)
        assert bars[0].trade_date == "2026-09-15"
        assert bars[0].open == pytest.approx(1281.00)
        assert bars[0].close == pytest.approx(1272.75)
        assert bars[-1].trade_date == "2026-09-21"
        assert bars[-1].close == pytest.approx(1252.00)
        assert bars[-1].volume == pytest.approx(14010)

    def test_malformed_row_raises(self) -> None:
        payload = {"data": {"market": 1, "code": "600519", "klines": ["2026-09-15"]}}
        with pytest.raises(ValueError, match="malformed"):
            parse_kline_payload(payload)

    def test_missing_klines_raises(self) -> None:
        with pytest.raises(ValueError, match="klines"):
            parse_kline_payload({"data": {"market": 1, "code": "600519"}})


class TestParseSuggestPayload:
    def test_filters_non_target_classify(self) -> None:
        result = parse_suggest_payload(
            _load_json("eastmoney_suggest_multi.json")
        )
        secids = [i.secid for i in result]
        # OTCBB 粉单干扰项被过滤，港股与指数保留
        assert secids == ["116.00700", "1.000001"]
        hk = result[0]
        assert hk.name == "腾讯控股"
        assert hk.pinyin == "TXKG"
        assert hk.asset_type == "stock"
        assert result[1].asset_type == "index"

    def test_single_hit(self) -> None:
        result = parse_suggest_payload(_load_json("eastmoney_suggest.json"))
        assert len(result) == 1
        assert result[0].secid == "1.600519"
        assert result[0].pinyin == "GZMT"


class TestParseSinaListRows:
    def test_real_rows_and_bj_filter(self) -> None:
        rows = json.loads(
            (FIXTURES / "sina_list.json").read_text(encoding="utf-8")
        )
        items = parse_sina_list_rows(rows)
        # 北交所前缀（bj）一期不覆盖，被过滤；沪深保留
        assert [i.secid for i in items] == ["1.600519", "0.000001"]
        assert items[0].name == "贵州茅台"
        assert items[0].asset_type == "stock"

    def test_missing_symbol_raises(self) -> None:
        with pytest.raises(ValueError, match="symbol/code"):
            parse_sina_list_rows([{"code": "600519", "name": "x"}])


# ---------------------------------------------------------------------------
# Tencent
# ---------------------------------------------------------------------------


class TestSecidToTencent:
    def test_all_markets(self) -> None:
        assert secid_to_tencent("1.600519") == "sh600519"
        assert secid_to_tencent("0.000001") == "sz000001"
        assert secid_to_tencent("116.00700") == "hk00700"
        assert secid_to_tencent("100.HSI") == "hkHSI"
        assert secid_to_tencent("garbage") is None


class TestParseTencentQuotes:
    def test_real_a_share(self) -> None:
        body = (FIXTURES / "tencent_sh.txt").read_text(encoding="utf-8")
        quotes = parse_tencent_quotes(body, {"1.600519": "sh600519"})
        q = quotes["1.600519"]
        assert q.name == "贵州茅台"
        assert q.price == pytest.approx(1251.89)
        assert q.pre_close == pytest.approx(1257.12)
        assert q.change == pytest.approx(-5.23)
        assert q.change_pct == pytest.approx(-0.42)
        assert q.high == pytest.approx(1259.95)
        assert q.low == pytest.approx(1250.80)
        # 腾讯 A股 amount 单位为万元，需换算成元
        assert q.amount == pytest.approx(184922 * 10000)
        assert q.market_time.isoformat().startswith("2026-09-21T11:24:07")

    def test_real_hk_share(self) -> None:
        body = (FIXTURES / "tencent_hk.txt").read_text(encoding="utf-8")
        quotes = parse_tencent_quotes(body, {"116.00700": "hk00700"})
        q = quotes["116.00700"]
        assert q.name == "腾讯控股"
        assert q.price == pytest.approx(427.200)
        assert q.pre_close == pytest.approx(419.000)
        assert q.change == pytest.approx(8.200)
        # 港股 amount 已是港元，无需换算
        assert q.amount == pytest.approx(3485108344.800)

    def test_row_not_in_wanted_raises(self) -> None:
        # 响应有行但都不在 wanted 映射里 = 调用方映射错误或响应异常，
        # 按源级失败处理而不是静默返回空
        body = (FIXTURES / "tencent_sh.txt").read_text(encoding="utf-8")
        with pytest.raises(ValueError, match="no parsable rows"):
            parse_tencent_quotes(body, {"116.00700": "hk00700"})

    def test_garbage_body_raises(self) -> None:
        with pytest.raises(ValueError, match="no parsable rows"):
            parse_tencent_quotes("garbage\n", {"1.600519": "sh600519"})


class TestParseTencentKlines:
    def test_real_a_share_qfq(self) -> None:
        bars = parse_tencent_klines(
            _load_json("tencent_kline_a.json"), "1.600519", 5
        )
        assert len(bars) == 5
        assert all(b.secid == "1.600519" for b in bars)
        assert bars[0].trade_date == "2026-09-14"
        # 腾讯行序：日期,开,收,高,低,量；无成交额 → amount=0
        assert bars[0].open == pytest.approx(1277.27)
        assert bars[0].close == pytest.approx(1277.96)
        assert bars[0].high == pytest.approx(1285.53)
        assert bars[0].low == pytest.approx(1270.36)
        assert bars[0].volume == pytest.approx(16571.0)
        assert bars[0].amount == 0.0

    def test_real_hk_row_with_dict_suffix(self) -> None:
        """港股行尾带除权信息 dict 与附加字段：解析只取前 6 列。"""
        bars = parse_tencent_klines(
            _load_json("tencent_kline_hk.json"), "116.00700", 5
        )
        assert len(bars) == 5
        assert bars[0].trade_date == "2026-09-15"
        assert bars[0].open == pytest.approx(428.0)
        assert bars[0].close == pytest.approx(438.8)
        assert bars[0].volume == pytest.approx(21791117.0)

    def test_real_index_day_key(self) -> None:
        """指数无复权概念，上游用 day 键（qfqday 缺失时回退）。"""
        bars = parse_tencent_klines(
            _load_json("tencent_kline_index.json"), "1.000001", 5
        )
        assert len(bars) == 5
        assert bars[0].trade_date == "2026-09-14"
        assert bars[0].close == pytest.approx(3885.33)

    def test_lmt_trims_to_latest(self) -> None:
        bars = parse_tencent_klines(
            _load_json("tencent_kline_a.json"), "1.600519", 2
        )
        assert [b.trade_date for b in bars] == ["2026-09-17", "2026-09-18"]

    def test_missing_data_raises(self) -> None:
        with pytest.raises(ValueError, match="data missing"):
            parse_tencent_klines(
                {"code": 0, "msg": "", "data": {}}, "1.600519", 5
            )

    def test_malformed_row_raises(self) -> None:
        payload = {"code": 0, "data": {"sh600519": {"qfqday": [["2026-09-14"]]}}}
        with pytest.raises(ValueError, match="malformed"):
            parse_tencent_klines(payload, "1.600519", 5)

    def test_unmappable_secid_raises(self) -> None:
        with pytest.raises(ValueError, match="unmappable"):
            parse_tencent_klines({"code": 0, "data": {}}, "99.999999", 5)


# ---------------------------------------------------------------------------
# news#37：US 映射
# ---------------------------------------------------------------------------

_US_WANTED = {
    "105.NVDA": "usNVDA",
    "107.SPY": "usSPY",
    "105.QQQ": "usQQQ",
    "106.BRK_B": "usBRK.B",
    "105.TLT": "usTLT",
}


class TestUsMappings:
    def test_tencent_quote_and_history_codes(self) -> None:
        assert secid_to_tencent("105.NVDA") == "usNVDA"
        assert secid_to_tencent("106.BRK_B") == "usBRK.B"
        assert secid_to_tencent("106.BRK.B") == "usBRK.B"  # 别名归一
        assert secid_to_tencent("107.SPY") == "usSPY"
        assert secid_to_tencent_history("105.NVDA") == "usNVDA.OQ"
        assert secid_to_tencent_history("106.BRK_B") == "usBRK.B.N"
        assert secid_to_tencent_history("107.SPY") == "usSPY.AM"
        assert secid_to_tencent_history("105.TLT") == "usTLT.OQ"
        assert secid_to_tencent_history("105.TLT") != "usTLT.N"  # 市场码决定后缀
        # A/H 映射原样
        assert secid_to_tencent_history("1.600519") == "sh600519"
        assert secid_to_tencent_history("116.00700") == "hk00700"
        assert secid_to_tencent("100.HSI") == "hkHSI"
        assert secid_to_tencent("153.TCTZF") is None
        assert secid_to_tencent_history("99.X") is None


# ---------------------------------------------------------------------------
# news#37：真包锁定（东财）
# ---------------------------------------------------------------------------


class TestEastMoneyUsRealPackets:
    def test_ulist_us_batch(self) -> None:
        quotes = parse_quote_payload(_load_json("eastmoney_us_ulist_closed.json"), isolate_bad_rows=True)
        assert set(quotes) == {"105.NVDA", "107.SPY", "105.QQQ", "106.BRK_B", "105.TLT"}
        nvda = quotes["105.NVDA"]
        assert nvda.symbol == "NVDA" and nvda.name == "英伟达" and nvda.currency == "USD"
        assert nvda.price == pytest.approx(136.67) and nvda.pre_close == pytest.approx(140.11)
        assert nvda.change == pytest.approx(-3.44, abs=1e-4) and nvda.change_pct == pytest.approx(-2.46)
        assert nvda.open == pytest.approx(140.38) and nvda.high == pytest.approx(140.48) and nvda.low == pytest.approx(135.24)
        assert nvda.volume == pytest.approx(158078705) and nvda.amount == pytest.approx(21680227584.0)
        assert nvda.market_time.isoformat() == "2026-12-30T16:00:00-05:00"  # f124=1798664400
        assert nvda.market_time.astimezone(timezone.utc).isoformat() == "2026-12-30T21:00:00+00:00"
        assert nvda.source == "eastmoney"
        brk = quotes["106.BRK_B"]
        assert brk.secid == "106.BRK_B" and brk.symbol == "BRK.B" and brk.name == "伯克希尔哈撒韦-B"
        assert brk.price == pytest.approx(591.36) and brk.currency == "USD"
        spy = quotes["107.SPY"]
        assert spy.price == pytest.approx(729.61) and spy.high == pytest.approx(736.976)  # ETF 三位小数
        assert quotes["105.TLT"].price == pytest.approx(79.17) and quotes["105.QQQ"].price == pytest.approx(669.63)
        d = nvda.to_dict()
        assert d["currency"] == "USD"
        # to_dict 键序：currency 追加在 source 之后，其余键不变
        assert list(d) == ["secid", "symbol", "name", "price", "change", "change_pct", "open", "high",
                           "low", "pre_close", "volume", "amount", "market_time", "source", "currency"]

    def test_legacy_rows_in_same_parser_keep_cst(self) -> None:
        quotes = parse_quote_payload(_load_json("eastmoney_ulist.json"))
        assert quotes["1.600519"].currency is None and "currency" not in quotes["1.600519"].to_dict()
        assert quotes["116.00700"].market_time.isoformat().startswith("2026-09-21T") and quotes["116.00700"].market_time.utcoffset() == timedelta(hours=8)

    def test_isolate_bad_rows_vs_strict(self) -> None:
        good = {"f2": 1.0, "f12": "NVDA", "f13": 105, "f14": "英伟达", "f18": 1.0, "f124": 1798664400}
        bad_missing_name = {"f2": 1.0, "f12": "SPY", "f13": 107, "f124": 1798664400}
        bad_us_code = {"f2": 1.0, "f12": "BRK.AB", "f13": 106, "f14": "x", "f124": 1798664400}
        bad_type = {"f2": 1.0, "f12": 1, "f13": 105}
        payload = {"rc": 0, "data": {"diff": [good, bad_missing_name, bad_us_code, bad_type]}}
        isolated = parse_quote_payload(payload, isolate_bad_rows=True)
        assert set(isolated) == {"105.NVDA"}
        with pytest.raises(ValueError):
            parse_quote_payload(payload)  # 旧域严格：整包失败
        with pytest.raises(ValueError, match="all 3 rows malformed"):
            parse_quote_payload({"rc": 0, "data": {"diff": [bad_missing_name, bad_us_code, bad_type]}}, isolate_bad_rows=True)
        assert parse_quote_payload({"rc": 0, "data": {"diff": []}}, isolate_bad_rows=True) == {}  # 正常空

    def test_kline_us_real(self) -> None:
        for name, secid in (("eastmoney_kline_us_nvda_closed.json", "105.NVDA"), ("eastmoney_kline_us_spy_closed.json", "107.SPY"),
                            ("eastmoney_kline_us_brk_b_closed.json", "106.BRK_B"), ("eastmoney_kline_us_qqq_closed.json", "105.QQQ"),
                            ("eastmoney_kline_us_tlt_closed.json", "105.TLT")):
            bars = parse_us_kline_payload(_load_json(name), secid)
            assert len(bars) == 30 and bars[-1].trade_date == "2026-12-30" and bars[0].trade_date == "2026-11-17"
            assert all(b.secid == secid for b in bars)
            assert [b.trade_date for b in bars] == sorted({b.trade_date for b in bars})
        nvda = parse_us_kline_payload(_load_json("eastmoney_kline_us_nvda_closed.json"), "105.NVDA")
        last = nvda[-1]
        assert (last.open, last.close, last.high, last.low) == (140.38, 136.67, 140.48, 135.24)  # 七列：日期,开,收,高,低,量,额
        assert last.volume == 158078705.0 and last.amount == 21680227584.0  # 与同日 quote f5/f6 一致
        brk = parse_us_kline_payload(_load_json("eastmoney_kline_us_brk_b_closed.json"), "106.BRK_B")[-1]
        assert brk.close == 591.36 and brk.volume == 3013447.0
        # 2026-12-31 部署路径实测：106.BRK_B 主源日K 可用（方案待验证项已验证）
        assert parse_us_kline_payload(_load_json("eastmoney_kline_us_nvda_split.json"), "105.NVDA")[-1].trade_date == "2024-06-12"

    def test_kline_us_identity_and_shape_checks(self) -> None:
        with pytest.raises(ValueError, match="rc=100"):
            parse_us_kline_payload(_load_json("eastmoney_kline_us_brk_dot_b_fail_closed.json"), "106.BRK_B")
        with pytest.raises(ValueError, match="identity mismatch"):
            parse_us_kline_payload(_load_json("eastmoney_kline_us_spy_closed.json"), "105.SPY")  # 市场不符
        with pytest.raises(ValueError, match="identity mismatch"):
            parse_us_kline_payload(_load_json("eastmoney_kline_us_nvda_closed.json"), "106.BRK_B")
        base = _load_json("eastmoney_kline_us_nvda_closed.json")

        def _synthetic(rows: list[object]) -> dict[str, Any]:
            import copy

            p = copy.deepcopy(base)
            cast(dict[str, Any], p["data"])["klines"] = rows
            return cast(dict[str, Any], p)

        good = "2026-12-30,140.380,136.670,140.480,135.240,158078705,21680227584.000"
        assert parse_us_kline_payload(_synthetic([]), "105.NVDA") == []  # 合法空
        for bad in ("2026-12-30,140.38,136.67,140.48,135.24,158078705",  # 6 列
                    "2026/12/30,140.38,136.67,140.48,135.24,158078705,1.0",
                    "2026-12-30,nan,136.67,140.48,135.24,158078705,1.0",
                    "2026-12-30,140.38,136.67,140.48,135.24,inf,1.0",
                    "2026-12-27,140.38,136.67,140.48,135.24,1,1.0",  # 周日
                    ["2026-12-30", 140.38, 136.67, 140.48, 135.24, 1, 1.0]):
            with pytest.raises(ValueError, match="malformed|non-finite|weekend"):
                parse_us_kline_payload(_synthetic([bad]), "105.NVDA")
        with pytest.raises(ValueError, match="not ascending"):
            parse_us_kline_payload(_synthetic(["2026-12-29,a,b,c,d,e,f".replace("a", "1").replace("b", "1").replace("c", "1").replace("d", "1").replace("e", "1").replace("f", "1"), good, good]), "105.NVDA")

    def test_suggest_us_real(self) -> None:
        nvda = parse_suggest_payload(_load_json("eastmoney_us_suggest_nvda.json"))
        assert nvda[0] == Instrument("105.NVDA", "NVDA", 105, "英伟达", "YWD", "stock")
        assert all(i.asset_type == "etf" and i.market in US_MARKETS for i in nvda[1:])  # TypeUS 5
        spy = parse_suggest_payload(_load_json("eastmoney_us_suggest_spy.json"))
        assert spy[0] == Instrument("107.SPY", "SPY", 107, "标普500ETF-SPDR", "BP500ETFSPDR", "etf")
        assert Instrument("1.600869", "600869", 1, "远东股份", "YDGF", "stock") in spy  # AStock 旧分支并存
        jd = parse_suggest_payload(_load_json("eastmoney_us_suggest_jd.json"))
        # TWSE(178.*)、OTCBB 等非白名单市场全部排除，HK 与 US ADR 保留
        assert [(i.secid, i.asset_type) for i in jd] == [("116.09618", "stock"), ("116.89618", "stock"), ("105.JD", "stock")]
        gme = parse_suggest_payload(_load_json("eastmoney_us_suggest_gme.json"))
        assert gme[0].secid == "106.GME" and gme[0].name == "游戏驿站"
        assert all(i.market in US_MARKETS or i.market == 116 for i in gme)
        assert {i.secid for i in gme} >= {"106.GME", "106.GMED", "105.GMEX", "107.ARKG"}
        assert parse_suggest_payload(_load_json("eastmoney_us_suggest_brk_b.json")) == [Instrument("106.BRK_B", "BRK.B", 106, "伯克希尔哈撒韦-B", "BKXEHSWB", "stock")]
        assert parse_suggest_payload(_load_json("eastmoney_us_suggest_brk_dot_b.json")) == []  # 东财不认 BRK.B
        assert parse_suggest_payload(_load_json("eastmoney_us_suggest_uso.json"))[0] == Instrument("107.USO", "USO", 107, "美国原油ETF", "MGYYETF", "etf")

    def test_suggest_us_synthetic_filtering(self) -> None:
        def item(**kw: object) -> dict[str, object]:
            base: dict[str, Any] = {"Code": "FOO", "Name": "x", "PinYin": "X", "Classify": "UsStock", "TypeUS": "1", "QuoteID": "105.FOO", "MktNum": "105", "JYS": "NASDAQ", "SecurityTypeName": "美股", "SecurityType": "7", "MarketType": "7"}
            base.update(kw)
            return cast(dict[str, object], base)

        def payload(*items: dict[str, object]) -> dict[str, Any]:
            return {"QuotationCodeTable": {"Data": list(items), "Status": 0}}

        ok = parse_suggest_payload(payload(item()))[0]
        assert ok.secid == "105.FOO" and ok.asset_type == "stock" and ok.symbol == "FOO"
        assert parse_suggest_payload(payload(item(TypeUS="3")))[0].asset_type == "stock"  # ADR
        assert parse_suggest_payload(payload(item(TypeUS=5)))[0].asset_type == "etf"  # 非字符串也按 str() 判定
        assert parse_suggest_payload(payload(item(TypeUS="8"))) == []  # 权证
        assert parse_suggest_payload(payload(item(TypeUS="9"))) == []  # 单位
        assert parse_suggest_payload(payload(item(TypeUS=""))) == []  # OTC 等
        assert parse_suggest_payload(payload(item(QuoteID="153.FOO", MktNum="153"))) == []  # OTCBB 市场不在白名单
        assert parse_suggest_payload(payload(item(Code="BAR"))) == []  # Code 与 quote id 不一致
        assert parse_suggest_payload(payload(item(Classify="Fund"))) == []  # Fund 不凭名称扩大覆盖
        assert parse_suggest_payload(payload(item(Classify="AStock"))) == []  # US 市场号归入其他 Classify 时排除
        assert parse_suggest_payload(payload(item(QuoteID="106.BRK_B", Code="BRK_B", TypeUS="1")))[0].symbol == "BRK.B"
        assert parse_suggest_payload({"QuotationCodeTable": {"Data": None}}) == []
        with pytest.raises(ValueError):
            parse_suggest_payload({"QuotationCodeTable": {"Data": "bad"}})
        with pytest.raises(ValueError):
            parse_suggest_payload({})


# ---------------------------------------------------------------------------
# news#37：真包锁定（腾讯）
# ---------------------------------------------------------------------------


class TestTencentUsRealPackets:
    def test_quote_us_batch(self) -> None:
        quotes = parse_tencent_quotes(_load_text("tencent_us_quote_closed.txt", "gbk"), _US_WANTED)
        assert set(quotes) == set(_US_WANTED)
        nvda = quotes["105.NVDA"]
        assert nvda.symbol == "NVDA" and nvda.name == "英伟达" and nvda.currency == "USD"
        assert nvda.price == pytest.approx(136.67) and nvda.pre_close == pytest.approx(140.11) and nvda.open == pytest.approx(140.38)
        assert nvda.change == pytest.approx(-3.44) and nvda.change_pct == pytest.approx(-2.46)
        assert nvda.high == pytest.approx(140.48) and nvda.low == pytest.approx(135.24)
        assert nvda.volume == pytest.approx(158078705) and nvda.amount == pytest.approx(21665961235.0)  # 美元，不乘一万
        assert nvda.market_time.isoformat() == "2026-12-30T16:00:01-05:00"
        assert nvda.source == "tencent"
        assert quotes["107.SPY"].price == pytest.approx(729.61) and quotes["107.SPY"].change_pct == pytest.approx(-0.90)
        assert quotes["106.BRK_B"].symbol == "BRK.B" and quotes["106.BRK_B"].market_time.isoformat() == "2026-12-30T16:04:19-05:00"
        assert quotes["105.TLT"].price == pytest.approx(79.17)
        # 与东财同日量级相符（精度差允许）
        em = parse_quote_payload(_load_json("eastmoney_us_ulist_closed.json"), isolate_bad_rows=True)
        for secid in _US_WANTED:
            assert quotes[secid].price == pytest.approx(em[secid].price)
            assert em[secid].volume and quotes[secid].volume
            assert abs(cast(float, quotes[secid].volume) - cast(float, em[secid].volume)) / cast(float, em[secid].volume) < 0.001

    def test_quote_us_isolation_rules(self) -> None:
        def body(row: str) -> str:
            return f'v_usNVDA="{row}";\n'

        fields = _load_text("tencent_us_quote_closed.txt", "gbk").split('v_usNVDA="')[1].split('";')[0].split("~")
        # 身份不符 / 币种 / 坏时间 / 字段不足各自隔离，不污染其他行
        bad_identity = list(fields); bad_identity[2] = "NVDA.N"
        bad_ccy = list(fields); bad_ccy[35] = "HKD"
        bad_time_gap = list(fields); bad_time_gap[30] = "2026-03-08 02:30:00"
        bad_time_dup = list(fields); bad_time_dup[30] = "2026-11-01 01:30:00"
        bad_time_fmt = list(fields); bad_time_fmt[30] = "20261230160001"
        short = "~".join(fields[:30])
        for row in (bad_identity, bad_ccy, bad_time_gap, bad_time_dup, bad_time_fmt):
            with pytest.raises(ValueError, match="no parsable"):
                parse_tencent_quotes(body("~".join(row)), {"105.NVDA": "usNVDA"})
        with pytest.raises(ValueError, match="no parsable"):
            parse_tencent_quotes(body(short), {"105.NVDA": "usNVDA"})
        # 一坏一好：好的照常解析
        mixed = body("~".join(bad_ccy)) + 'v_usSPY="' + _load_text("tencent_us_quote_closed.txt", "gbk").split('v_usSPY="')[1]
        quotes = parse_tencent_quotes(mixed, {"105.NVDA": "usNVDA", "107.SPY": "usSPY"})
        assert set(quotes) == {"107.SPY"}
        # 一条 US 行都没有但正文是协议文本（v_pv_none_match）→ 正常空（不是源失败）
        assert parse_tencent_quotes('v_pv_none_match="1";\n', {"105.NVDA": "usNVDA"}) == {}
        with pytest.raises(ValueError, match="not protocol"):
            parse_tencent_quotes("", {"105.NVDA": "usNVDA"})  # 空正文不是合法空
        assert parse_tencent_quotes(body("~".join(fields)), {"105.NVDA": "usNVDA", "107.SPY": "usSPY"})["105.NVDA"].price == pytest.approx(136.67)

    def test_quote_us_none_values(self) -> None:
        fields = _load_text("tencent_us_quote_closed.txt", "gbk").split('v_usNVDA="')[1].split('";')[0].split("~")
        fields[3] = ""; fields[31] = "nan"; fields[36] = "inf"
        q = parse_tencent_quotes(f'v_usNVDA="{"~".join(fields)}";', {"105.NVDA": "usNVDA"})["105.NVDA"]
        assert q.price is None and q.change is None and q.volume is None and q.pre_close == pytest.approx(140.11)

    def test_kline_us_real(self) -> None:
        cases = [("tencent_kline_us_nvda_closed.json", "105.NVDA"), ("tencent_kline_us_spy_closed.json", "107.SPY"),
                 ("tencent_kline_us_qqq_closed.json", "105.QQQ"), ("tencent_kline_us_tlt_closed.json", "105.TLT"),
                 ("tencent_kline_us_brk_b_closed.json", "106.BRK_B")]
        for name, secid in cases:
            bars = parse_tencent_klines(_load_json(name), secid, 800)
            assert len(bars) == 30 and bars[-1].trade_date == "2026-12-30" and all(b.secid == secid for b in bars)
            assert all(b.amount == 0.0 for b in bars)  # 腾讯无成交额列
            em_name = name.replace("tencent_kline_us_", "eastmoney_kline_us_")
            em = parse_us_kline_payload(_load_json(em_name), secid)
            assert [b.trade_date for b in bars] == [b.trade_date for b in em]
            # 两源 OHLC 同量级；SPY/BRK_B 同日 OHLC 完全一致
            if secid != "105.NVDA":
                t, e = bars[-1], em[-1]
                assert [t.open, t.high, t.low, t.close] == pytest.approx([e.open, e.high, e.low, e.close], abs=0.01)  # 腾讯 ETF 两位小数
        nvda = parse_tencent_klines(_load_json("tencent_kline_us_nvda_closed.json"), "105.NVDA", 30)[-1]
        assert (nvda.open, nvda.close, nvda.high, nvda.low, nvda.volume) == (140.38, 136.67, 140.48, 135.24, 158078705.0)
        tail5 = parse_tencent_klines(_load_json("tencent_kline_us_nvda_closed.json"), "105.NVDA", 5)
        assert [b.trade_date for b in tail5] == ["2026-12-23", "2026-12-24", "2026-12-28", "2026-12-29", "2026-12-30"]

    def test_kline_us_split_event_dict_ignored(self) -> None:
        bars = parse_tencent_klines(_load_json("tencent_kline_us_nvda_split.json"), "105.NVDA", 6)
        assert [(b.trade_date, b.close) for b in bars][3:5] == [("2024-06-07", 120.32), ("2024-06-10", 121.22)]
        assert all(b.amount == 0.0 for b in bars)  # 尾部事件字典不读

    def test_kline_us_negative_packets(self) -> None:
        # GLD .AM 只有 day → 不支持 qfq（显式不可用）
        with pytest.raises(ValueError, match="qfq unsupported"):
            parse_tencent_klines(_load_json("tencent_kline_us_gld_day_only_closed.json"), "107.GLD", 30)
        # 不带后缀 / 错后缀：键不匹配 → 坏身份，禁止退至无交易所后缀
        with pytest.raises(ValueError, match="identity mismatch"):
            parse_tencent_klines(_load_json("tencent_kline_us_nvda_nosuffix_closed.json"), "105.NVDA", 30)
        with pytest.raises(ValueError, match="identity mismatch"):
            parse_tencent_klines(_load_json("tencent_kline_us_nvda_wrong_suffix_closed.json"), "105.NVDA", 30)
        with pytest.raises(ValueError, match="identity mismatch"):
            parse_tencent_klines(_load_json("tencent_kline_us_nvda_closed.json"), "107.NVDA", 30)  # 市场码决定后缀
        # 合法空数组 / code!=0 / 行缺失 / 畸形行
        assert parse_tencent_klines({"code": 0, "data": {"usNVDA.OQ": {"qfqday": []}}}, "105.NVDA", 5) == []
        with pytest.raises(ValueError, match="code=1"):
            parse_tencent_klines({"code": 1, "data": {"usNVDA.OQ": {"qfqday": []}}}, "105.NVDA", 5)
        with pytest.raises(ValueError, match="rows missing"):
            parse_tencent_klines({"code": 0, "data": {"usNVDA.OQ": {}}}, "105.NVDA", 5)
        for bad in (["2026-12-30"], ["2026-12-30", "1", "1", "1", "1", "nan"], ["2026-13-30", "1", "1", "1", "1", "1"], "2026-12-30"):
            with pytest.raises(ValueError, match="malformed|non-finite"):
                parse_tencent_klines({"code": 0, "data": {"usNVDA.OQ": {"qfqday": [bad]}}}, "105.NVDA", 5)
        with pytest.raises(ValueError, match="not ascending"):
            parse_tencent_klines({"code": 0, "data": {"usNVDA.OQ": {"qfqday": [["2026-12-30", "1", "1", "1", "1", "1"], ["2026-12-30", "1", "1", "1", "1", "1"]]}}}, "105.NVDA", 5)

    def test_legacy_kline_parser_unchanged(self) -> None:
        bars = parse_tencent_klines(_load_json("tencent_kline_hk.json"), "116.00700", 10)
        assert bars[-1].trade_date == "2026-09-21" and bars[-1].close == 429.8 and bars[-1].amount == 0.0


# ---------------------------------------------------------------------------
# news#37：MockTransport 锁定请求 URL/参数与错误分类
# ---------------------------------------------------------------------------


def _mock(responses: list[httpx.Response | Exception]) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    seen: list[httpx.Request] = []
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        step = queue.pop(0) if queue else httpx.Response(200, json={})
        if isinstance(step, Exception):
            raise step
        return step

    return httpx.MockTransport(handler), seen


def _gbk(text: str) -> httpx.Response:
    return httpx.Response(200, content=text.encode("gbk"), headers={"content-type": "text/html; charset=GBK"})


class TestEastMoneyUsRequests:
    def test_us_quote_request_params_and_extra_row_filter(self) -> None:
        transport, seen = _mock([httpx.Response(200, json=_load_json("eastmoney_us_ulist_closed.json"))])
        provider = EastMoneyProvider(transport=transport, gate=USRequestGate(min_interval=0.0))
        quotes = asyncio.run(provider.fetch_quotes(["105.NVDA", "106.BRK_B", "107.SPY"]))
        req = seen[0]
        assert req.url.scheme == "https" and req.url.host == "push2.eastmoney.com" and req.url.path == "/api/qt/ulist.np/get"
        assert req.url.params.keys() == set("secids fields fltt invt".split())
        assert req.url.params["secids"] == "105.NVDA,106.BRK_B,107.SPY"
        assert req.url.params["fltt"] == "2" and req.url.params["invt"] == "2"
        assert set(req.url.params["fields"].split(",")) == {"f2", "f3", "f5", "f6", "f12", "f13", "f14", "f15", "f16", "f17", "f18", "f124"}
        assert req.headers["referer"] == "https://quote.eastmoney.com/"
        assert set(quotes) == {"105.NVDA", "106.BRK_B", "107.SPY"}  # 上游多给的 QQQ/TLT 被过滤

    def test_us_quote_accepts_alias_and_canonicalizes_request(self) -> None:
        transport, seen = _mock([httpx.Response(200, json=_load_json("eastmoney_us_ulist_closed.json"))])
        provider = EastMoneyProvider(transport=transport, gate=USRequestGate(min_interval=0.0))
        quotes = asyncio.run(provider.fetch_quotes(["106.BRK.B"]))
        assert seen[0].url.params["secids"] == "106.BRK_B" and set(quotes) == {"106.BRK_B"}

    def test_us_quote_mixed_batch_rejected(self) -> None:
        provider = EastMoneyProvider(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})), gate=USRequestGate())
        with pytest.raises(ProviderError, match="non-us"):
            asyncio.run(provider.fetch_quotes(["105.NVDA", "1.600519"]))

    def test_us_kline_request_params(self) -> None:
        transport, seen = _mock([httpx.Response(200, json=_load_json("eastmoney_kline_us_brk_b_closed.json"))])
        provider = EastMoneyProvider(transport=transport, gate=USRequestGate(min_interval=0.0))
        bars = asyncio.run(provider.fetch_klines("106.BRK_B", lmt=30))
        req = seen[0]
        assert req.url.host == "push2his.eastmoney.com" and req.url.path == "/api/qt/stock/kline/get"
        assert req.url.params["secid"] == "106.BRK_B" and req.url.params["klt"] == "101" and req.url.params["fqt"] == "1"
        assert req.url.params["lmt"] == "30" and req.url.params["end"] == "20500101"
        assert len(bars) == 30

    def test_us_kline_errors_non_retryable(self) -> None:
        transport, _ = _mock([httpx.Response(200, json=_load_json("eastmoney_kline_us_brk_dot_b_fail_closed.json"))])
        provider = EastMoneyProvider(transport=transport, gate=USRequestGate(min_interval=0.0))
        with pytest.raises(ProviderError) as exc:
            asyncio.run(provider.fetch_klines("106.BRK_B", lmt=30))
        assert exc.value.retryable is False

    def test_suggest_request_params(self) -> None:
        transport, seen = _mock([httpx.Response(200, json=_load_json("eastmoney_us_suggest_brk_b.json"))])
        provider = EastMoneyProvider(transport=transport, gate=USRequestGate(min_interval=0.0))
        result = asyncio.run(provider.fetch_suggest("BRK_B"))
        req = seen[0]
        assert req.url.host == "searchapi.eastmoney.com" and req.url.params["input"] == "BRK_B"
        assert req.url.params["type"] == "14" and req.url.params["count"] == "10"
        assert result[0].secid == "106.BRK_B"

    def test_error_classification(self) -> None:
        cases = [
            (httpx.Response(429, headers={"retry-after": "120"}), False, False, 120.0),
            (httpx.Response(503), True, True, None),
            (httpx.Response(404), False, True, None),
            (httpx.ReadTimeout("t"), True, True, None),
            (httpx.ConnectError("c"), True, True, None),
            (httpx.RemoteProtocolError("server disconnected"), True, True, None),
        ]
        for resp, retryable, counted, retry_after in cases:
            transport, _ = _mock([resp])
            provider = EastMoneyProvider(transport=transport, gate=USRequestGate(min_interval=0.0))
            with pytest.raises(ProviderError) as exc:
                asyncio.run(provider.fetch_quotes(["105.NVDA"]))
            assert exc.value.retryable is retryable, resp
            assert exc.value.counts_toward_breaker is counted, resp
            assert exc.value.retry_after == retry_after, resp
        # 429 开 endpoint 冷却：同 endpoint 下一请求直接本地失败，不触网
        transport, seen = _mock([httpx.Response(429, headers={"retry-after": "120"}), httpx.Response(200, json=_load_json("eastmoney_us_suggest_nvda.json"))])
        provider = EastMoneyProvider(transport=transport, gate=USRequestGate(min_interval=0.0))
        with pytest.raises(ProviderError, match="429"):
            asyncio.run(provider.fetch_quotes(["105.NVDA"]))
        assert provider.gate.cooldown_remaining("push2.eastmoney.com") > 100
        with pytest.raises(ProviderError, match="cooling"):
            asyncio.run(provider.fetch_quotes(["107.SPY"]))
        assert len(seen) == 1
        # searchapi 是另一个 endpoint：不受 push2 冷却影响
        asyncio.run(provider.fetch_suggest("NVDA"))
        assert len(seen) == 2
        # 非 JSON 正文
        transport, _ = _mock([httpx.Response(200, text="<html>")])
        provider = EastMoneyProvider(transport=transport, gate=USRequestGate(min_interval=0.0))
        with pytest.raises(ProviderError, match="non-json"):
            asyncio.run(provider.fetch_quotes(["105.NVDA"]))

    def test_legacy_quote_path_not_gated(self) -> None:
        transport, seen = _mock([httpx.Response(200, json=_load_json("eastmoney_ulist.json"))])
        gate = USRequestGate(min_interval=0.0)
        gate.mark_cooldown("push2.eastmoney.com", 60)
        provider = EastMoneyProvider(transport=transport, gate=gate)
        quotes = asyncio.run(provider.fetch_quotes(["1.600519", "116.00700"]))
        assert "1.600519" in quotes and len(seen) == 1  # 旧域不经 gate


class TestTencentUsRequests:
    def test_us_quote_request_url(self) -> None:
        transport, seen = _mock([_gbk(_load_text("tencent_us_quote_closed.txt", "gbk"))])
        provider = TencentProvider(transport=transport, gate=USRequestGate(min_interval=0.0))
        quotes = asyncio.run(provider.fetch_quotes(["105.NVDA", "106.BRK_B", "107.SPY"]))
        assert str(seen[0].url) == "https://qt.gtimg.cn/q=usNVDA,usBRK.B,usSPY"
        assert set(quotes) == {"105.NVDA", "106.BRK_B", "107.SPY"}
        assert quotes["106.BRK_B"].currency == "USD"

    def test_us_kline_request_url_and_cap(self) -> None:
        transport, seen = _mock([httpx.Response(200, json=_load_json("tencent_kline_us_nvda_closed.json"))])
        provider = TencentProvider(transport=transport, gate=USRequestGate(min_interval=0.0))
        bars = asyncio.run(provider.fetch_klines("105.NVDA", lmt=6500))
        assert seen[0].url.host == "ifzq.gtimg.cn" and seen[0].url.path == "/appstock/app/usfqkline/get"
        assert list(seen[0].url.params) == ["param"]
        assert seen[0].url.params["param"] == "usNVDA.OQ,day,,,800,qfq"  # 固定 800 上限、qfq
        assert len(bars) == 30
        transport, seen = _mock([httpx.Response(200, json=_load_json("tencent_kline_us_brk_b_closed.json"))])
        provider = TencentProvider(transport=transport, gate=USRequestGate(min_interval=0.0))
        asyncio.run(provider.fetch_klines("106.BRK.B", lmt=5))
        assert seen[0].url.params["param"] == "usBRK.B.N,day,,,5,qfq"

    def test_us_kline_no_qfq_not_retryable(self) -> None:
        transport, _ = _mock([httpx.Response(200, json=_load_json("tencent_kline_us_gld_day_only_closed.json"))])
        provider = TencentProvider(transport=transport, gate=USRequestGate(min_interval=0.0))
        with pytest.raises(ProviderError) as exc:
            asyncio.run(provider.fetch_klines("107.GLD", lmt=30))
        assert exc.value.retryable is False and "qfq unsupported" in str(exc.value)

    def test_429_then_switch(self) -> None:
        transport, seen = _mock([httpx.Response(429, headers={"retry-after": "30"}), _gbk(_load_text("tencent_us_quote_closed.txt", "gbk"))])
        provider = TencentProvider(transport=transport, gate=USRequestGate(min_interval=0.0))
        with pytest.raises(ProviderError) as exc:
            asyncio.run(provider.fetch_quotes(["105.NVDA"]))
        assert exc.value.retryable is False and exc.value.counts_toward_breaker is False
        assert provider.gate.cooldown_remaining("qt.gtimg.cn") > 59  # 30 不足 60 → 取 60（含已流逝毫秒）
        # ifzq 是另一 endpoint，不受影响
        transport2, seen2 = _mock([httpx.Response(200, json=_load_json("tencent_kline_us_nvda_closed.json"))])
        provider2 = TencentProvider(transport=transport2, gate=provider.gate)
        assert len(asyncio.run(provider2.fetch_klines("105.NVDA", 5))) == 5


class TestUsHttpHelpers:
    def test_parse_retry_after(self) -> None:
        assert parse_retry_after("120") == 120.0
        assert parse_retry_after("0") == MIN_RATE_LIMIT_COOLDOWN  # 下限 60
        assert parse_retry_after("-5") == MIN_RATE_LIMIT_COOLDOWN
        assert parse_retry_after("garbage") == MIN_RATE_LIMIT_COOLDOWN
        assert parse_retry_after(None) == MIN_RATE_LIMIT_COOLDOWN
        assert parse_retry_after("", now=None) == MIN_RATE_LIMIT_COOLDOWN
        from datetime import datetime, timezone

        now = datetime(2026, 12, 30, 21, 0, tzinfo=timezone.utc)
        http_date = (now + timedelta(seconds=180)).strftime("%a, %d %b %Y %H:%M:%S GMT")
        assert parse_retry_after(http_date, now=now) == 180.0
        past = (now - timedelta(seconds=5)).strftime("%a, %d %b %Y %H:%M:%S GMT")
        assert parse_retry_after(past, now=now) == MIN_RATE_LIMIT_COOLDOWN

    def test_endpoint_key(self) -> None:
        assert endpoint_key("https://push2.eastmoney.com/api/qt/ulist.np/get") == "push2.eastmoney.com"
        assert endpoint_key("https://qt.gtimg.cn/q=usNVDA") == "qt.gtimg.cn"

    def test_gate_spacing_with_fake_clock(self) -> None:
        clock = [0.0]

        async def fake_sleep(d: float) -> None:
            clock[0] += d

        gate = USRequestGate(min_interval=0.25, max_inflight=2, max_queue_wait=2.0, clock=lambda: clock[0], sleep=fake_sleep)

        async def run() -> list[float]:
            out: list[float] = []

            async def one() -> None:
                await gate.acquire("push2.eastmoney.com", provider="eastmoney")
                out.append(clock[0])
                gate.release("push2.eastmoney.com")

            await asyncio.gather(*(one() for _ in range(6)))
            return out

        starts = asyncio.run(run())
        assert starts == [0.0, 0.25, 0.5, 0.75, 1.0, 1.25]  # 250ms 起始间隔

    def test_gate_inflight_limit_and_queue_timeout(self) -> None:
        clock = [0.0]

        async def fake_sleep(d: float) -> None:
            clock[0] += d

        gate = USRequestGate(min_interval=0.0, max_inflight=2, max_queue_wait=2.0, clock=lambda: clock[0], sleep=fake_sleep)
        holding: list[float] = []

        async def holder() -> None:
            await gate.acquire("qt.gtimg.cn", provider="tencent")
            holding.append(clock[0])

        async def run() -> None:
            await asyncio.gather(holder(), holder())
            assert gate.inflight("qt.gtimg.cn") == 2
            clock[0] = 2.5  # 排队超过 2 秒（clock 由请求耗时推进）
            with pytest.raises(ProviderError) as exc:
                await gate.acquire("qt.gtimg.cn", provider="tencent")
            assert "local rate limit" in str(exc.value) and exc.value.counts_toward_breaker is False and exc.value.retryable is False
            gate.release("qt.gtimg.cn")
            gate.release("qt.gtimg.cn")
            await gate.acquire("qt.gtimg.cn", provider="tencent")  # slot 释放后可再取
            gate.release("qt.gtimg.cn")

        asyncio.run(run())

    def test_gate_cooldown_wakes_waiters_and_blocks(self) -> None:
        gate = USRequestGate(min_interval=0.0, max_inflight=1, max_queue_wait=10.0)

        async def run() -> None:
            await gate.acquire("ifzq.gtimg.cn", provider="tencent")
            results: list[str] = []

            async def waiter() -> None:
                try:
                    await gate.acquire("ifzq.gtimg.cn", provider="tencent")
                    results.append("ok")
                except ProviderError as exc:
                    results.append(str(exc))

            task = asyncio.ensure_future(waiter())
            await asyncio.sleep(0)
            gate.mark_cooldown("ifzq.gtimg.cn", 60)  # 已排队请求发现冷却后退出
            await task
            assert len(results) == 1 and "cooling" in results[0]
            gate.release("ifzq.gtimg.cn")
            with pytest.raises(ProviderError, match="cooling"):
                await gate.acquire("ifzq.gtimg.cn", provider="tencent")

        asyncio.run(run())

    def test_gate_cancellation_releases_slot(self) -> None:
        gate = USRequestGate(min_interval=0.0, max_inflight=1, max_queue_wait=10.0)

        async def run() -> None:
            await gate.acquire("push2his.eastmoney.com", provider="eastmoney")  # 持有唯一 slot
            waiting = asyncio.ensure_future(gate.acquire("push2his.eastmoney.com", provider="eastmoney"))
            await asyncio.sleep(0)
            waiting.cancel()  # 排队中被取消：不得偷 slot
            with pytest.raises(asyncio.CancelledError):
                await waiting
            assert gate.inflight("push2his.eastmoney.com") == 1
            gate.release("push2his.eastmoney.com")
            assert gate.inflight("push2his.eastmoney.com") == 0
            await gate.acquire("push2his.eastmoney.com", provider="eastmoney")  # slot 回收后可再取
            gate.release("push2his.eastmoney.com")

        asyncio.run(run())
        asyncio.run(run())  # 跨事件循环复用同一 gate


class TestUsIntradayRealPackets:
    """阶段 2 补采：2026-12-31 美东 11:12（常规时段盘中）两源真实原包（见 us_capture_notes.md §6）。"""

    def test_intraday_ulist_and_tencent_quote(self) -> None:
        quotes = parse_quote_payload(_load_json("eastmoney_us_ulist_open.json"), isolate_bad_rows=True)
        nvda = quotes["105.NVDA"]
        assert nvda.price == pytest.approx(134.95) and nvda.open == pytest.approx(135.455)  # 盘中 open 三位小数
        assert nvda.market_time.isoformat() == "2026-12-31T11:12:55-05:00"
        assert us_market_open(nvda.market_time) is True  # 盘中：TTL 走 quote_ttl_open
        tx = parse_tencent_quotes(_load_text("tencent_us_quote_open.txt", "gbk"), {"105.NVDA": "usNVDA", "107.SPY": "usSPY"})
        tx_nvda = tx["105.NVDA"]
        assert tx_nvda.market_time.isoformat() == "2026-12-31T11:12:40-05:00"  # 比东财早 15s
        assert tx_nvda.price == pytest.approx(135.01) and tx_nvda.open == pytest.approx(135.45)
        assert tx_nvda.volume == pytest.approx(43632293) and tx_nvda.amount == pytest.approx(5919710241.0)  # 股数 / 美元，不乘 10000
        # 盘中两源价差为真实时间差（0.06），量级一致
        assert abs(cast(float, tx_nvda.price) - cast(float, nvda.price)) < 0.1
        assert abs(cast(float, tx_nvda.volume) - cast(float, nvda.volume)) / cast(float, nvda.volume) < 0.005
        spy = tx["107.SPY"]
        assert spy.price == pytest.approx(722.06) and spy.high == pytest.approx(729.18) == quotes["107.SPY"].high

    def test_intraday_tencent_kline_carries_unfinished_today_bar(self) -> None:
        for name, secid, close, open_ in (("tencent_kline_us_nvda_open.json", "105.NVDA", 134.95, 135.45), ("tencent_kline_us_spy_open.json", "107.SPY", 721.96, 728.30)):
            bars = parse_tencent_klines(_load_json(name), secid, 5)
            assert [b.trade_date for b in bars] == ["2026-12-24", "2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31"]
            assert (bars[-1].close, bars[-1].open) == (close, open_) and bars[-1].amount == 0.0
            assert us_kline_finalized(datetime(2026, 12, 31, 16, 12, tzinfo=timezone.utc), "2026-12-31") is False  # 盘中未定稿
            assert us_kline_finalized(datetime(2026, 12, 31, 21, 5, tzinfo=timezone.utc), "2026-12-31") is True

    def test_intraday_eastmoney_kline_carries_unfinished_today_bar(self) -> None:
        em_nvda = parse_us_kline_payload(_load_json("eastmoney_kline_us_nvda_open.json"), "105.NVDA")
        em_spy = parse_us_kline_payload(_load_json("eastmoney_kline_us_spy_open.json"), "107.SPY")
        for bars, secid in ((em_nvda, "105.NVDA"), (em_spy, "107.SPY")):
            assert len(bars) == 5 and bars[-1].trade_date == "2026-12-31"
            assert all(b.secid == secid for b in bars)
            assert bars[-1].amount > 0 and bars[-1].volume > 0  # 盘中 bar 带实时量额
        last = em_nvda[-1]
        # 盘中 bar：开 135.455（三位小数）、收 135.025 为采集时刻的实时价
        assert (last.open, last.close, last.high, last.low) == (135.455, 135.025, 136.64, 134.82)
        assert last.volume == 45046516.0 and last.amount == 6110588672.0
        assert em_spy[-1].close == 721.88 and em_spy[-1].open == 728.34
        # 两源盘中日 K 同一交易日集合；当日 bar 数值因采集时点不同而不同（真实盘中漂移）
        tx_nvda = parse_tencent_klines(_load_json("tencent_kline_us_nvda_open.json"), "105.NVDA", 5)
        assert [b.trade_date for b in tx_nvda] == [b.trade_date for b in em_nvda]
        assert tx_nvda[-1].close == 134.95 != last.close == 135.025
        # 盘中已完成的昨日（12-30）bar 两源一致
        assert (tx_nvda[-2].close, em_nvda[-2].close) == (136.67, 136.67)


# ---------------------------------------------------------------------------
# news#37 阶段 2（盲审 P1-1 / P1-5 / P2-1 / P2-3 回归）
# ---------------------------------------------------------------------------


def _mutated_ulist(**changes: object) -> dict[str, Any]:
    import copy

    payload = copy.deepcopy(cast(dict[str, Any], _load_json("eastmoney_us_ulist_closed.json")))
    row = next(r for r in cast(list[dict[str, Any]], payload["data"]["diff"]) if r["f12"] == "NVDA")
    row.update(changes)
    return payload


def _mutated_open_ulist(**changes: object) -> dict[str, Any]:
    """真实盘中 ulist（NVDA + SPY），只改 NVDA 行。"""
    import copy

    payload = copy.deepcopy(cast(dict[str, Any], _load_json("eastmoney_us_ulist_open.json")))
    row = next(r for r in cast(list[dict[str, Any]], payload["data"]["diff"]) if r["f12"] == "NVDA")
    row.update(changes)
    return payload


class TestEastMoneyMalformedPackets:
    def test_out_of_range_timestamp_row_is_isolated_not_fatal(self) -> None:
        payload = _mutated_ulist(f124=10 ** 30)
        quotes = parse_quote_payload(payload, isolate_bad_rows=True)
        assert set(quotes) == {"107.SPY", "105.QQQ", "106.BRK_B", "105.TLT"}  # 只隔离 NVDA 行
        with pytest.raises(ValueError, match="bad field value"):
            parse_quote_payload(payload)  # 旧域严格：整包失败，且不是 OverflowError 冒出
        negative = _mutated_ulist(f124=-(10 ** 30))
        assert "105.NVDA" not in parse_quote_payload(negative, isolate_bad_rows=True)
        # 全部行都坏时间 → 源失败
        import copy

        all_bad = copy.deepcopy(payload)
        for r in cast(list[dict[str, Any]], all_bad["data"]["diff"]):
            r["f124"] = 10 ** 30
        with pytest.raises(ValueError, match="all 5 rows malformed"):
            parse_quote_payload(all_bad, isolate_bad_rows=True)

    @pytest.mark.parametrize(
        "fn",
        [
            lambda: parse_quote_payload(cast(Any, [])),
            lambda: parse_quote_payload(cast(Any, "x")),
            lambda: parse_quote_payload({"rc": 0, "data": []}),
            lambda: parse_us_kline_payload(cast(Any, []), "105.NVDA"),
            lambda: parse_us_kline_payload(cast(Any, [1, 2, 3]), "105.NVDA"),
            lambda: parse_kline_payload(cast(Any, [])),
            lambda: parse_suggest_payload(cast(Any, [])),
        ],
    )
    def test_non_object_payloads_are_schema_errors(self, fn) -> None:
        with pytest.raises(ValueError, match="not an object|malformed"):
            fn()

    def test_provider_maps_non_object_to_non_retryable_provider_error(self) -> None:
        transport, _ = _mock([httpx.Response(200, json=[]), httpx.Response(200, json=[]), httpx.Response(200, json=[])])
        provider = EastMoneyProvider(transport=transport, gate=USRequestGate(min_interval=0.0))
        for call in (
            lambda: provider.fetch_quotes(["105.NVDA"]),
            lambda: provider.fetch_klines("105.NVDA", lmt=30),
            lambda: provider.fetch_suggest("NVDA"),
        ):
            with pytest.raises(ProviderError) as exc:
                asyncio.run(call())
            assert exc.value.retryable is False and exc.value.counts_toward_breaker is True
            assert "not an object" in str(exc.value)

    def test_provider_maps_overflow_row_to_isolation(self) -> None:
        transport, _ = _mock([httpx.Response(200, json=_mutated_ulist(f124=10 ** 30))])
        provider = EastMoneyProvider(transport=transport, gate=USRequestGate(min_interval=0.0))
        quotes = asyncio.run(provider.fetch_quotes(["105.NVDA", "107.SPY"]))
        assert set(quotes) == {"107.SPY"}  # 坏行被隔离，不冒出 OverflowError

    def test_numeric_field_overflow_isolates_only_that_row(self) -> None:
        """盲审复核 P1-2：报价字段数值溢出只丢该标的，同批正常标的保留主源；停牌占位不是坏行。"""
        payload = _mutated_open_ulist(f2=10 ** 400)  # 合法 JSON 整数，float() 溢出
        quotes = parse_quote_payload(payload, isolate_bad_rows=True)
        assert set(quotes) == {"107.SPY"} and quotes["107.SPY"].price == pytest.approx(721.92)
        for field in ("f18", "f5", "f6", "f3", "f15"):
            assert set(parse_quote_payload(_mutated_open_ulist(**{field: 10 ** 400}), isolate_bad_rows=True)) == {"107.SPY"}
        with pytest.raises(ValueError, match="bad field value"):
            parse_quote_payload(payload)  # 旧域严格：整包失败，不是 OverflowError 冒出
        # 停牌占位 "-"：行保留、字段为 None（不是坏行）
        suspended = parse_quote_payload(_mutated_open_ulist(f2="-", f18="-", f3="-"), isolate_bad_rows=True)
        assert suspended["105.NVDA"].price is None and suspended["105.NVDA"].change is None
        assert suspended["105.NVDA"].volume == pytest.approx(43719264)
        # 非有限浮点（inf/nan）同样按占位处理而不是崩溃
        weird = json.loads(json.dumps(_mutated_open_ulist(f2=1e308, f18=-1e308)).replace("1e+308", "1e400"))
        assert "105.NVDA" in parse_quote_payload(weird, isolate_bad_rows=True)

    def test_provider_keeps_healthy_rows_when_one_overflows(self) -> None:
        transport, _ = _mock([httpx.Response(200, json=_mutated_open_ulist(f2=10 ** 400))])
        provider = EastMoneyProvider(transport=transport, gate=USRequestGate(min_interval=0.0))
        quotes = asyncio.run(provider.fetch_quotes(["105.NVDA", "107.SPY"]))
        assert set(quotes) == {"107.SPY"} and quotes["107.SPY"].source == "eastmoney"

    def test_finite_inputs_with_non_finite_derived_change_isolate_row(self) -> None:
        """复核3 P2-1：有限输入相减溢出为 inf 也必须按坏行隔离，不能生成 Infinity 污染 MCP 文本。"""
        payload = _mutated_open_ulist(f2=1.7e308, f18=-1.7e308)  # 两个输入都是有限浮点
        quotes = parse_quote_payload(payload, isolate_bad_rows=True)
        assert set(quotes) == {"107.SPY"} and quotes["107.SPY"].price == pytest.approx(721.92)
        with pytest.raises(ValueError, match="derived value not finite"):
            parse_quote_payload(payload)  # 旧域：整包失败而不是输出 inf
        # 正常派生值与停牌占位（None 参与的派生为 None）不受影响
        ok = parse_quote_payload(_mutated_open_ulist(f18="-"), isolate_bad_rows=True)
        assert ok["105.NVDA"].change is None and ok["105.NVDA"].price == pytest.approx(134.95)
        real = parse_quote_payload(_load_json("eastmoney_us_ulist_open.json"), isolate_bad_rows=True)
        assert real["105.NVDA"].change == pytest.approx(round(134.95 - 136.67, 4))  # 价 - 昨收


class TestTencentNonProtocolBody:
    @pytest.mark.parametrize("body", ["<html>upstream unavailable</html>", "", "\n", "garbage without protocol", 'v_usNVDA'])
    def test_non_protocol_body_is_schema_error(self, body: str) -> None:
        with pytest.raises(ValueError, match="not protocol"):
            parse_tencent_quotes(body, {"105.NVDA": "usNVDA"})

    def test_none_match_marker_is_legitimate_empty(self) -> None:
        assert parse_tencent_quotes('v_pv_none_match="1";\n', {"105.NVDA": "usNVDA"}) == {}
        assert parse_tencent_quotes('v_pv_none_match="1";\r\n', {"105.NVDA": "usNVDA"}) == {}

    def test_legacy_ah_path_classification_unchanged(self) -> None:
        # A/H 请求遇非协议正文：原本就是 ValueError("no parsable rows")，分类与消息都不变
        with pytest.raises(ValueError, match="no parsable rows"):
            parse_tencent_quotes("<html>down</html>", {"1.600519": "sh600519"})
        with pytest.raises(ValueError, match="no parsable rows"):
            parse_tencent_quotes('v_pv_none_match="1";', {"1.600519": "sh600519", "116.00700": "hk00700"})
        # 真实 A 股包解析结果不变（CST 时间、万元成交额换算为元、无 currency 键）
        q = parse_tencent_quotes((FIXTURES / "tencent_sh.txt").read_text(encoding="utf-8"), {"1.600519": "sh600519"})["1.600519"]
        assert q.amount == pytest.approx(184922 * 10000) and q.market_time.isoformat().startswith("2026-09-21T11:24:07+08:00")
        assert q.currency is None and "currency" not in q.to_dict()

    def test_legacy_amount_unit_conversion_overflow_is_missing_not_inf(self) -> None:
        """复核3 P2-1：A 股万元换算相乘溢出按缺失处理，不输出 inf。"""
        line = next(l for l in (FIXTURES / "tencent_sh.txt").read_text(encoding="utf-8").splitlines() if l.startswith("v_"))
        fields = line.split('="')[1].rstrip('";').split("~")
        assert len(fields) > 37
        fields[37] = "1e305"  # 有限输入，×10000 溢出为 inf
        rebuilt = line.split('="')[0] + '="' + "~".join(fields) + '";'
        q = parse_tencent_quotes(rebuilt, {"1.600519": "sh600519"})["1.600519"]
        assert q.amount is None and q.price == pytest.approx(1251.89)

    def test_provider_maps_html_to_non_retryable_error_and_breaker_counts(self, tmp_path: Path) -> None:
        transport, _ = _mock([_gbk("<html>upstream unavailable</html>")])
        provider = TencentProvider(transport=transport, gate=USRequestGate(min_interval=0.0))
        with pytest.raises(ProviderError) as exc:
            asyncio.run(provider.fetch_quotes(["105.NVDA"]))
        assert exc.value.retryable is False and "not protocol" in str(exc.value)
        # 经 QuoteService：不再被记为源成功，无快照 → sources_unavailable；有快照 → stale
        from tests.unit.test_marketdata_quotes import FlippableProvider

        store = MarketStore(tmp_path / "tencent-html.db")
        store.replace_instruments([Instrument("105.NVDA", "NVDA", 105, "英伟达", None, "stock")])
        legacy_p, legacy_b = FlippableProvider("p"), FlippableProvider("b")
        service = QuoteService(
            store, [legacy_p, legacy_b],
            MarketDataSettings(quote_ttl_open=0.0, quote_ttl_closed=0.0, retries_per_source=0),
            us_providers=[provider],
        )
        with pytest.raises(AllSourcesUnavailable):
            asyncio.run(service.get_quotes(["NVDA"]))
        assert service._us_breakers["tencent"].is_open() is False  # 单次失败不熔断，但已计入


class TestUsGetTotalBudget:
    @pytest.mark.skipif(not hasattr(asyncio, "start_server"), reason="needs asyncio TCP server")
    def test_slow_drip_response_is_cut_by_total_deadline(self) -> None:
        async def drip(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 12\r\nConnection: close\r\n\r\n")
            await writer.drain()
            for _ in range(12):  # 每 25ms 一个字节：分阶段读超时（.15s）永远不触发
                writer.write(b"x")
                await writer.drain()
                await asyncio.sleep(0.025)
            writer.close()
            await writer.wait_closed()

        async def run() -> tuple[float, ProviderError, int]:
            gate = USRequestGate(min_interval=0.0)
            async with await asyncio.start_server(drip, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                async with httpx.AsyncClient(trust_env=False) as client:
                    started = asyncio.get_running_loop().time()
                    with pytest.raises(ProviderError) as exc:
                        await us_get(client, gate, f"http://127.0.0.1:{port}", provider="p", timeout=0.15)
                    return asyncio.get_running_loop().time() - started, exc.value, gate.inflight("127.0.0.1")

        elapsed, exc, inflight = asyncio.run(run())
        assert exc.retryable is True and "total budget" in str(exc)
        assert elapsed < 0.35  # 取得槽后整次请求受 timeout 总时限约束（旧实现约 0.43s 才返回 200）
        assert inflight == 0  # 槽位已释放

    def test_queue_wait_budget_is_separate_from_request_deadline(self) -> None:
        # 排队预算在 gate 内；排队成功后请求仍享有完整 timeout
        gate = USRequestGate(min_interval=0.0, max_inflight=1, max_queue_wait=5.0)
        transport, _ = _mock([httpx.Response(200, json={"ok": True})])
        async def holder() -> None:
            await gate.acquire("push2.eastmoney.com", provider="eastmoney")

        async def run() -> httpx.Response:
            hold = asyncio.ensure_future(holder())
            await asyncio.sleep(0)
            task = asyncio.ensure_future(
                us_get(httpx.AsyncClient(transport=transport), gate, "https://push2.eastmoney.com/x", provider="eastmoney", timeout=0.5)
            )
            await asyncio.sleep(0.05)
            gate.release("push2.eastmoney.com")
            resp = await task
            await hold
            return resp

        resp = asyncio.run(run())
        assert resp.status_code == 200


class TestGateWaiterHandoff:
    def test_woken_waiter_cancelled_hands_slot_to_next(self) -> None:
        gate = USRequestGate(min_interval=0.0, max_inflight=1, max_queue_wait=0.1)
        acquired: list[str] = []

        async def run() -> None:
            await gate.acquire("probe", provider="test")
            first = asyncio.ensure_future(gate.acquire("probe", provider="test"))
            second = asyncio.ensure_future(gate.acquire("probe", provider="test"))
            await asyncio.sleep(0)
            gate.release("probe")  # 唤醒 first
            first.cancel()  # first 恢复执行前被取消：slot 必须转交给 second
            with pytest.raises(asyncio.CancelledError):
                await first
            await asyncio.wait_for(second, 1.0)  # 旧实现：inflight=0 却排队到 0.1s 超时
            acquired.append("second")
            assert gate.inflight("probe") == 1
            gate.release("probe")

        asyncio.run(run())
        assert acquired == ["second"]

    def test_woken_waiter_cannot_be_beaten_by_ready_newcomer(self) -> None:
        """复核3 P1-1：唤醒即登记有主 的预留槽——已就绪的新请求不得抢占，只能排在其后。"""
        gate = USRequestGate(min_interval=0.0, max_inflight=1, max_queue_wait=1.0)
        order: list[str] = []

        async def run() -> None:
            await gate.acquire("probe", provider="holder")
            first = asyncio.ensure_future(gate.acquire("probe", provider="first"))
            await asyncio.sleep(0)
            gate.release("probe")  # 唤醒 first（预留 1 槽，尚未恢复）
            state = gate._endpoints["probe"]  # type: ignore[attr-defined]
            assert state.reserved == 1 and gate.inflight("probe") == 0
            late = asyncio.ensure_future(gate.acquire("probe", provider="late"))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not late.done()  # late 已运行：只能排队，抢不走 first 的预留槽
            assert state.reserved == 0 and gate.inflight("probe") == 1  # first 已把预留转为在途
            await asyncio.wait_for(first, 1.0)
            order.append("first")
            assert state.reserved == 0 and gate.inflight("probe") == 1  # 预留已转为在途
            assert not late.done()
            gate.release("probe")
            await asyncio.wait_for(late, 1.0)
            order.append("late")
            gate.release("probe")

        asyncio.run(run())
        assert order == ["first", "late"]

    def test_ready_newcomers_cannot_take_slots_reserved_for_older_waiters(self) -> None:
        """复核3 P1-1 原场景：两旧等待者已排队，两新请求已进就绪队列，再同时释放两槽。"""
        gate = USRequestGate(min_interval=0.0, max_inflight=2, max_queue_wait=0.1)
        observed: list[tuple[str, int]] = []
        release_new = asyncio.Event()

        async def older(index: int) -> None:
            try:
                await gate.acquire("probe", provider="old")
            except ProviderError:
                observed.append(("old-timeout", index))
                return
            observed.append(("old-acquired", index))
            gate.release("probe")

        async def newcomer(index: int) -> None:
            await gate.acquire("probe", provider="new")
            try:
                observed.append(("new-acquired", index))
                await release_new.wait()
            finally:
                gate.release("probe")

        async def run() -> None:
            await gate.acquire("probe", provider="holder")
            await gate.acquire("probe", provider="holder")
            old = [asyncio.ensure_future(older(i)) for i in range(2)]
            await asyncio.sleep(0)  # 两个旧等待者已排队
            new = [asyncio.ensure_future(newcomer(i)) for i in range(2)]  # 新请求先入就绪队列
            gate.release("probe")
            gate.release("probe")  # 再同时释放两槽：两个旧等待者各得一个预留槽
            state = gate._endpoints["probe"]  # type: ignore[attr-defined]
            assert state.reserved == 2 and state.inflight == 0
            await asyncio.wait_for(asyncio.gather(*old), 1.0)
            release_new.set()
            await asyncio.wait_for(asyncio.gather(*new), 1.0)
            assert state.reserved == 0 and state.inflight == 0 and not state.waiters

        asyncio.run(run())
        assert observed == [
            ("old-acquired", 0), ("old-acquired", 1), ("new-acquired", 0), ("new-acquired", 1),
        ]

    def test_cancelled_or_timed_out_woken_waiter_returns_reservation(self) -> None:
        """被唤醒后取消 / 超时的等待者：预留槽归还并转交下一项，不遗留占位。"""
        gate = USRequestGate(min_interval=0.0, max_inflight=2, max_queue_wait=0.5)
        outcomes: list[object] = []

        async def run() -> None:
            await gate.acquire("probe", provider="holder")
            await gate.acquire("probe", provider="holder")
            tasks = [asyncio.ensure_future(gate.acquire("probe", provider=f"w{i}")) for i in range(3)]
            await asyncio.sleep(0)
            gate.release("probe")
            gate.release("probe")  # w0、w1 各得预留
            tasks[0].cancel()  # w0 在承接前被取消：其预留转交 w2
            outcomes.extend(await asyncio.gather(*tasks, return_exceptions=True))
            state = gate._endpoints["probe"]  # type: ignore[attr-defined]
            assert gate.inflight("probe") == 2 and state.reserved == 0
            gate.release("probe")
            gate.release("probe")
            assert gate.inflight("probe") == 0 and not state.waiters

        asyncio.run(run())
        assert [type(o).__name__ for o in outcomes] == ["CancelledError", "NoneType", "NoneType"]

    def test_cooldown_broadcast_requeue_keeps_single_deadline(self) -> None:
        """冷却广播唤醒（无预留）后冷却已解除但槽仍被占：以同一 deadline 重排而不是重算。"""
        clock = [0.0]
        gate = USRequestGate(min_interval=0.0, max_inflight=1, max_queue_wait=0.3, clock=lambda: clock[0])

        async def run() -> None:
            await gate.acquire("probe", provider="holder")
            queued = asyncio.ensure_future(gate.acquire("probe", provider="queued"))
            await asyncio.sleep(0)
            clock[0] = 0.25
            gate.mark_cooldown("probe", 60)  # 广播唤醒 queued（无预留）
            clock[0] = 61.0  # 恢复前冷却已解除，但 holder 仍占槽
            started = asyncio.get_running_loop().time()
            with pytest.raises(ProviderError) as exc:
                await asyncio.wait_for(queued, 1.0)
            assert "queue wait exceeded" in str(exc.value)
            assert asyncio.get_running_loop().time() - started < 0.2  # 剩余预算按原 deadline（已为 0）而不是再等 0.3s
            gate.release("probe")

        asyncio.run(run())

    def test_two_slots_three_waiters_normal_handoff_all_acquire(self) -> None:
        """盲审复核 P1-1：多槽同时释放、无人取消时，正常排队者依序承接空槽，不空转到超时。"""
        gate = USRequestGate(min_interval=0.0, max_inflight=2, max_queue_wait=0.15)
        acquired: list[int] = []
        hold = asyncio.Event()

        async def contender(index: int) -> str:
            try:
                await gate.acquire("probe", provider="p")
            except ProviderError:
                return "local limit"
            try:
                acquired.append(index)
                await hold.wait()  # 持有直到测试放行，中间断言不依赖调度快慢
                return "acquired"
            finally:
                gate.release("probe")

        async def run() -> None:
            await gate.acquire("probe", provider="holder")
            await gate.acquire("probe", provider="holder")
            waiters = [asyncio.ensure_future(contender(i)) for i in range(3)]
            await asyncio.sleep(0)
            gate.release("probe")  # 只释放一个槽
            await asyncio.sleep(0.02)
            assert acquired == [0]  # 队首已承接空槽，其余仍在排队（而不是三个都睡到排队超时）
            assert gate.inflight("probe") == 2 and not waiters[1].done()
            hold.set()  # 放行后串行交接：0 → 1 → 2 依序取得
            results = await asyncio.gather(*waiters)
            assert results == ["acquired"] * 3
            gate.release("probe")

        asyncio.run(run())
        assert acquired == [0, 1, 2]
        assert gate.inflight("probe") == 0 and not gate._endpoints["probe"].waiters  # type: ignore[attr-defined]

    def test_both_slots_released_together_hand_two_waiters(self) -> None:
        gate = USRequestGate(min_interval=0.0, max_inflight=2, max_queue_wait=0.5)
        order: list[str] = []

        async def holder() -> None:
            await gate.acquire("probe", provider="h")

        hold = asyncio.Event()

        async def waiter(tag: str) -> None:
            await gate.acquire("probe", provider=tag)
            order.append(tag)
            await hold.wait()  # 持有直到测试放行，避免释放事件干扰交接断言
            gate.release("probe")

        async def run() -> None:
            h1, h2 = asyncio.ensure_future(holder()), asyncio.ensure_future(holder())
            await asyncio.gather(h1, h2)
            w1, w2, w3 = (asyncio.ensure_future(waiter(t)) for t in ("w1", "w2", "w3"))
            await asyncio.sleep(0)
            gate.release("probe")
            gate.release("probe")  # 两槽同时释放 → 两个等待者各承接一个
            await asyncio.sleep(0.01)
            assert order == ["w1", "w2"] and gate.inflight("probe") == 2
            assert not w3.done()  # 第三个仍排队：两槽已被承接，没有超发
            hold.set()
            await asyncio.wait_for(asyncio.gather(w1, w2), 1.0)
            await asyncio.wait_for(w3, 1.0)
            gate.release("probe")

        asyncio.run(run())
        assert order == ["w1", "w2", "w3"]

    def test_new_arrival_queues_behind_woken_waiter(self) -> None:
        """新请求尊重队列顺序：有排队者（含已被唤醒尚未恢复的队首）时排到队尾，不抢空槽。"""
        gate = USRequestGate(min_interval=0.0, max_inflight=1, max_queue_wait=1.0)
        order: list[str] = []

        async def run() -> None:
            await gate.acquire("probe", provider="holder")
            first = asyncio.ensure_future(gate.acquire("probe", provider="first"))
            await asyncio.sleep(0)
            gate.release("probe")  # 唤醒 first（尚未恢复）
            late = asyncio.ensure_future(gate.acquire("probe", provider="late"))
            await asyncio.sleep(0)
            await asyncio.wait_for(first, 1.0)
            order.append("first")
            assert gate.inflight("probe") == 1 and not late.done()  # late 排队而非抢槽
            gate.release("probe")
            await asyncio.wait_for(late, 1.0)
            order.append("late")
            gate.release("probe")

        asyncio.run(run())
        assert order == ["first", "late"]

    def test_queue_timeout_and_cancellation_leave_no_placeholder(self) -> None:
        """排队超时 / 取消的 waiter 不遗留占位：槽位与队列干净，后续请求立即取得槽。"""
        gate = USRequestGate(min_interval=0.0, max_inflight=1, max_queue_wait=0.05)

        async def run() -> None:
            await gate.acquire("probe", provider="holder")
            timed_out = [asyncio.ensure_future(gate.acquire("probe", provider="t")) for _ in range(2)]
            cancelled = asyncio.ensure_future(gate.acquire("probe", provider="c"))
            await asyncio.sleep(0)
            cancelled.cancel()  # 排队中取消（在超时之前）
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            assert gate.inflight("probe") == 1  # 取消不偷 slot
            outcomes = await asyncio.gather(*timed_out, return_exceptions=True)
            assert all(isinstance(o, ProviderError) and "queue wait exceeded" in str(o) for o in outcomes)
            gate.release("probe")
            state = gate._endpoints["probe"]  # type: ignore[attr-defined]
            assert gate.inflight("probe") == 0 and state.reserved == 0 and not state.waiters and not state.reserved_futs
            await asyncio.wait_for(gate.acquire("probe", provider="fresh"), 0.5)  # 立即可得
            gate.release("probe")
            assert gate.inflight("probe") == 0

        asyncio.run(run())
        asyncio.run(run())
