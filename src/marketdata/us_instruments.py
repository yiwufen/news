"""美股热门正股与核心 ETF 本地种子（news#37）。

任何现有/新建 market.db 在 ``MarketDataService`` 装配时都会用
``MarketStore.insert_missing_instruments``（``INSERT OR IGNORE``，单事务）
补齐这 70 条，因此即使新浪 A 股全量同步失败也能立即离线搜索美股；
后续 suggest 回写用 ``upsert_instrument`` 覆盖种子，重启时不会被
``INSERT OR IGNORE`` 再覆盖回去。A 股域全量替换只清 ``market IN (0,1)``，
美股行天然保留。

secid 与名称取自 2026-12-31 东财 ``ulist.np/get`` 实际回带
（``f12``/``f13``/``f14``）：105=NASDAQ、106=NYSE、107=东财 AMEX/NYSE
Arca 分组。乌龙交易所会导致 secid 误绑定，本清单以实际回带市场为准。
``pinyin`` 固定为 None：在线 US pinyin 可持久化，但不参与旧拼音查找。
"""

from __future__ import annotations

from src.marketdata.models import Instrument

# (secid, symbol, market, name, asset_type)
_SEED_ROWS: tuple[tuple[str, str, int, str, str], ...] = (
    # --- 105 NASDAQ stock (35) ---
    ("105.NVDA", "NVDA", 105, "英伟达", "stock"),
    ("105.TSLA", "TSLA", 105, "特斯拉", "stock"),
    ("105.AAPL", "AAPL", 105, "苹果", "stock"),
    ("105.MSFT", "MSFT", 105, "微软", "stock"),
    ("105.AMZN", "AMZN", 105, "亚马逊", "stock"),
    ("105.GOOGL", "GOOGL", 105, "谷歌-A", "stock"),
    ("105.GOOG", "GOOG", 105, "谷歌-C", "stock"),
    ("105.META", "META", 105, "Meta Platforms Inc-A", "stock"),
    ("105.AVGO", "AVGO", 105, "博通", "stock"),
    ("105.AMD", "AMD", 105, "超威半导体", "stock"),
    ("105.NFLX", "NFLX", 105, "奈飞", "stock"),
    ("105.COST", "COST", 105, "开市客", "stock"),
    ("105.ADBE", "ADBE", 105, "奥多比", "stock"),
    ("105.QCOM", "QCOM", 105, "高通", "stock"),
    ("105.INTC", "INTC", 105, "英特尔", "stock"),
    ("105.MU", "MU", 105, "美光科技", "stock"),
    ("105.AMAT", "AMAT", 105, "应用材料", "stock"),
    ("105.ASML", "ASML", 105, "阿斯麦", "stock"),
    ("105.ARM", "ARM", 105, "Arm Holdings plc ADR", "stock"),
    ("105.PLTR", "PLTR", 105, "Palantir Technologies Inc-A", "stock"),
    ("105.COIN", "COIN", 105, "Coinbase Global Inc-A", "stock"),
    ("105.MSTR", "MSTR", 105, "Strategy Inc-A", "stock"),
    ("105.SHOP", "SHOP", 105, "Shopify Inc-A", "stock"),
    ("105.CRWD", "CRWD", 105, "CrowdStrike Holdings Inc-A", "stock"),
    ("105.PANW", "PANW", 105, "派拓网络", "stock"),
    ("105.SNPS", "SNPS", 105, "新思科技", "stock"),
    ("105.CDNS", "CDNS", 105, "铿腾电子", "stock"),
    ("105.SBUX", "SBUX", 105, "星巴克", "stock"),
    ("105.PEP", "PEP", 105, "百事", "stock"),
    ("105.TMUS", "TMUS", 105, "T-Mobile US Inc", "stock"),
    ("105.GILD", "GILD", 105, "吉利德科学", "stock"),
    ("105.ABNB", "ABNB", 105, "爱彼迎", "stock"),
    ("105.WMT", "WMT", 105, "沃尔玛", "stock"),
    ("105.JD", "JD", 105, "京东", "stock"),
    ("105.PDD", "PDD", 105, "拼多多", "stock"),
    # --- 106 NYSE stock (15)；东财 2026-12-31 返回 106.UBER、105.WMT ---
    ("106.BRK_B", "BRK.B", 106, "伯克希尔哈撒韦-B", "stock"),
    ("106.JPM", "JPM", 106, "摩根大通", "stock"),
    ("106.V", "V", 106, "维萨", "stock"),
    ("106.MA", "MA", 106, "万事达", "stock"),
    ("106.UBER", "UBER", 106, "优步", "stock"),
    ("106.XOM", "XOM", 106, "埃克森美孚", "stock"),
    ("106.UNH", "UNH", 106, "联合健康", "stock"),
    ("106.JNJ", "JNJ", 106, "强生", "stock"),
    ("106.PG", "PG", 106, "宝洁", "stock"),
    ("106.KO", "KO", 106, "可口可乐", "stock"),
    ("106.DIS", "DIS", 106, "迪士尼", "stock"),
    ("106.HD", "HD", 106, "家得宝", "stock"),
    ("106.NKE", "NKE", 106, "耐克", "stock"),
    ("106.TSM", "TSM", 106, "台积电", "stock"),
    ("106.BABA", "BABA", 106, "阿里巴巴", "stock"),
    # --- 105 NASDAQ ETF (5) ---
    ("105.QQQ", "QQQ", 105, "纳斯达克100ETF-Invesco", "etf"),
    ("105.SOXX", "SOXX", 105, "半导体ETF-iShares", "etf"),
    ("105.TLT", "TLT", 105, "美国国债20年+ETF-iShares", "etf"),
    ("105.SMH", "SMH", 105, "半导体指数ETF-VanEck", "etf"),
    ("105.IEF", "IEF", 105, "美国国债7-10年ETF-iShares", "etf"),
    # --- 107 AMEX / NYSE Arca ETF (15) ---
    ("107.SPY", "SPY", 107, "标普500ETF-SPDR", "etf"),
    ("107.VOO", "VOO", 107, "标普500ETF-Vanguard", "etf"),
    ("107.VTI", "VTI", 107, "全市场指数ETF-Vanguard", "etf"),
    ("107.IWM", "IWM", 107, "罗素2000ETF-iShares", "etf"),
    ("107.DIA", "DIA", 107, "道琼斯指数ETF-SPDR", "etf"),
    ("107.XLK", "XLK", 107, "科技行业精选指数ETF-SPDR", "etf"),
    ("107.XLF", "XLF", 107, "金融ETF-SPDR", "etf"),
    ("107.XLE", "XLE", 107, "能源指数ETF-SPDR", "etf"),
    ("107.GLD", "GLD", 107, "黄金ETF-SPDR", "etf"),
    ("107.SLV", "SLV", 107, "白银ETF-iShares", "etf"),
    ("107.KWEB", "KWEB", 107, "中国海外互联网ETF-KraneShares", "etf"),
    ("107.FXI", "FXI", 107, "中国大型股ETF-iShares", "etf"),
    ("107.ARKK", "ARKK", 107, "创新ETF-ARK", "etf"),
    ("107.IVV", "IVV", 107, "标普500ETF-iShares", "etf"),
    ("107.USO", "USO", 107, "美国原油ETF", "etf"),
)

DEFAULT_US_INSTRUMENTS: tuple[Instrument, ...] = tuple(
    Instrument(
        secid=secid,
        symbol=symbol,
        market=market,
        name=name,
        pinyin=None,
        asset_type=asset_type,
    )
    for secid, symbol, market, name, asset_type in _SEED_ROWS
)

# 六个允许 ``US`` 紧凑写法直接落到种子的离线快捷拼写（实测无完整精确
# ticker 以这些名字存在）；其余 compact 写法必须先在线精确查完整代码。
US_COMPACT_SHORTCUTS: dict[str, str] = {
    "USNVDA": "105.NVDA",
    "USTSLA": "105.TSLA",
    "USSPY": "107.SPY",
    "USQQQ": "105.QQQ",
    "USTLT": "105.TLT",
    "USBRK.B": "106.BRK_B",
}

__all__ = ["DEFAULT_US_INSTRUMENTS", "US_COMPACT_SHORTCUTS"]
