# US 美股 fixtures 采集说明（news#37 阶段 1 采集，阶段 2 补采盘中包）

本目录下所有 `*_us_*` / `tencent_us_*` fixtures 均为 **真实上游响应的原始字节**（只读 GET，
无任何改写、裁剪或合成）。收盘包采集时间 2026-12-31 06:35:22–06:35:25 UTC（美东 2026-12-31 01:35 EST，
即 **2026-12-30 收盘后、盘前之前的休市时段**）；盘中包（`*_open.*`）采集于同日美东 11:12–11:20
常规交易时段（见 §6）。采集元数据：请求 URL、状态、字节数、耗时见
`.tmp/us_capture_meta*.json`（gitignored，已随本说明复述关键项）。

> **本机 Windows 无 IANA tzdata**（`zoneinfo_available: False`）：所有解析在采集与单测中均走
> `market_time` 的 stdlib US/Eastern 回退分支；CI Linux 有 tzdata 时走 `ZoneInfo`，单测对两分支断言相同值。

## 1. 行情（quote）

| 文件 | 端点 | 请求 | 状态 | 内容 |
|---|---|---|---|---|
| `eastmoney_us_ulist_closed.json` | `push2.eastmoney.com/api/qt/ulist.np/get` | `secids=105.NVDA,107.SPY,105.QQQ,106.BRK_B,105.TLT` `fields=f2,f3,f5,f6,f12,f13,f14,f15,f16,f17,f18,f124` `fltt=2` `invt=2` | 200 | 5 行；首次尝试 `RemoteProtocolError: Server disconnected`（已记录），重试成功后保存 |
| `tencent_us_quote_closed.txt` | `qt.gtimg.cn/q=usNVDA,usSPY,usQQQ,usBRK.B,usTLT` | — | 200, 1793 B, GBK | 5 行 `v_usNVDA`…`v_usBRK.B`（别名含点） |

关键实测值（两源一致）：NVDA 136.67 / 昨收 140.11 / 量 158078705；东财 `f124=1798664400` =
2026-12-30 16:00 EST；腾讯 field[30]=`2026-12-30 16:00:01`，BRK.B 为 `16:04:19`（盘后成交时间）。
腾讯 field[35]=`USD`；**field[36] 为成交股数**（158078705，与东财 `f5` 同值）、**field[37] 为成交额（美元）**
（NVDA 21665961235，与东财 `f6` 21680227584 同量级；A 股路径对 field[37] ×10000，美股不乘）。
腾讯 ETF 价格两位小数（SPY 高 736.98 vs 东财 736.976）。

## 2. 搜索（suggest）

`searchapi.eastmoney.com/api/suggest/get?input={q}&type=14&token=…&count=10`，全部 200。

| 文件 | input | 返回摘要（`QuoteID\|Classify\|TypeUS`） |
|---|---|---|
| `eastmoney_us_suggest_nvda.json` | NVDA | `105.NVDA\|UsStock\|1` + 9 条 `UsStock\|5`（ETF） |
| `eastmoney_us_suggest_spy.json` | SPY | `107.SPY\|UsStock\|5`, `1.600869\|AStock\|2`, 8 条 ETF |
| `eastmoney_us_suggest_jd.json` | JD | `116.09618\|HK\|3`, `116.89618\|HK\|3`, `105.JD\|UsStock\|3`(ADR), 7 条 `TWSE`(178.*) |
| `eastmoney_us_suggest_brk_b.json` | BRK_B | 仅 `106.BRK_B\|UsStock\|1`（pinyin `BKXEHSWB`） |
| `eastmoney_us_suggest_gme.json` | GME | `106.GME\|UsStock\|1`, `185.GME\|XETR`, `106.GMED`, `105.GMEX`, `155.GMET\|LSE`, `153.GMVDF\|OTCBB`, `116.08188\|HK`, `107.ARKG\|5`… |
| `eastmoney_us_suggest_uso.json` | USO | `107.USO\|UsStock\|5`(pinyin `MGYYETF`), `105.USOI`, `105.USOY`, `176.431A\|JPX`, 3 条 LSE, `105.CHRS`, `105.CTOR`, `106.FERG` |
| `eastmoney_us_suggest_brk_dot_b.json` | BRK.B | **空**（`Data:null`）—— 东财 suggest 不认 `BRK.B`，必须用 `BRK_B` |

解析白名单：`Classify=="UsStock"` 且 `TypeUS ∈ {1,3}`→stock、`5`→etf；`8/9/空`（权证/单位/OTC）、
市场 ∉ {105,106,107}、`Code` 与 `QuoteID` 代码不一致 → 全部排除；非 `UsStock` 的 Classify 若带 US
市场号也排除。A 股/港股旧分支原样保留。

## 3. 日 K（kline，qfq）

东财 `push2his.eastmoney.com/api/qt/stock/kline/get?secid={secid}&klt=101&fqt=1&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57&end=20500101&lmt=30`

| 文件 | secid | 状态 | 摘要 |
|---|---|---|---|
| `eastmoney_kline_us_nvda_closed.json` | 105.NVDA | 200 | rc=0, code=NVDA, klines=30 (2026-11-17…2026-12-30), dktotal=7028 |
| `eastmoney_kline_us_spy_closed.json` | 107.SPY | 200 | rc=0, klines=30, dktotal=6536 |
| `eastmoney_kline_us_brk_b_closed.json` | 106.BRK_B | 200 | **rc=0, code=BRK_B, klines=30, dktotal=3963** —— 阶段 0B“BRK_B 主源日K 待验证”项已验证可用 |
| `eastmoney_kline_us_qqq_closed.json` | 105.QQQ | 200 | rc=0, klines=30, dktotal=6533 |
| `eastmoney_kline_us_tlt_closed.json` | 105.TLT | 200 | rc=0, klines=30, dktotal=2744 |
| `eastmoney_kline_us_brk_dot_b_fail_closed.json` | 106.BRK.B | 200 | **rc=100, data=null**（展示形态不是东财 secid，必须归一为 `106.BRK_B`） |
| `eastmoney_kline_us_nvda_split.json` | 105.NVDA, 2024-06-03…06-12 | 200 | 1 拆 10 窗口（除权日 2024-06-10）：06-07 收 120.058，06-10 收 120.960，连续无 10 倍跳变 → 确认 fqt=1 为前复权 |

行格式 7 列：`日期,开,收,高,低,量,额`（注意第 2/3 列是开/收，非开/高）。

腾讯 `ifzq.gtimg.cn/appstock/app/usfqkline/get?param={code},day,,,{n},qfq`，`code` 按市场码定后缀
（105→`.OQ`，106→`.N`，107→`.AM`），**只读 `data[精确键].qfqday`**。

| 文件 | param | 状态 | 摘要 |
|---|---|---|---|
| `tencent_kline_us_nvda_closed.json` | `usNVDA.OQ,day,,,30,qfq` | 200 | code=0, qfqday=30 |
| `tencent_kline_us_spy_closed.json` | `usSPY.AM,day,,,30,qfq` | 200 | qfqday=30 |
| `tencent_kline_us_brk_b_closed.json` | `usBRK.B.N,day,,,30,qfq` | 200 | qfqday=30 |
| `tencent_kline_us_qqq_closed.json` | `usQQQ.OQ,day,,,30,qfq` | 200 | qfqday=30 |
| `tencent_kline_us_tlt_closed.json` | `usTLT.OQ,day,,,30,qfq` | 200 | qfqday=30 |
| `tencent_kline_us_nvda_split.json` | `usNVDA.OQ,day,2024-06-07,2024-06-11,6,qfq` | 200 | qfqday=6；06-07 收 120.32，06-10 收 121.22，行尾带除权事件 dict（忽略） |

**负例（真实响应，用于锁定“禁止退至无交易所后缀/无 qfq”）：**

| 文件 | param | 摘要 | 语义 |
|---|---|---|---|
| `tencent_kline_us_gld_day_only_closed.json` | `usGLD.AM,day,,,30,qfq` | code=0, **`day`=30**（无 qfqday） | 该标的腾讯不支持前复权 → 显式不可用 |
| `tencent_kline_us_nvda_nosuffix_closed.json` | `usNVDA,day,,,30,qfq` | `usNVDA:day=2` | 无后缀键退化为残缺 `day` → 坏身份，拒绝 |
| `tencent_kline_us_nvda_wrong_suffix_closed.json` | `usNVDA.N,day,,,30,qfq` | `usNVDA.N:day=1` | 错市场后缀同理 → 坏身份，拒绝 |

**上界探测（仅记录计数，未保存文件）：** 腾讯 `usNVDA.OQ,day,,,800,qfq` → qfqday=800（上限 800）；
东财 `lmt=6500` → klines=6500, dktotal=7028（上限 6500）。两者与代码常量 `kline_max_bars` 一致。

## 4. 跨源一致性（设计依据）

- 同一交易日两源 OHLC/量级一致；NVDA 成交量腾讯为 158078705（东财同值，另实测到 float32 舍入
  314162650 vs 314162656 的样本）。
- 东财与腾讯 qfq 收盘价在 NVDA 拆分窗口附近相差约 0.26 USD（格式精度/复权基准差），**大于**
  `US_CLOSE_TOLERANCE=0.005`：因此“东财本地 + 腾讯增量”会判定需要全量重建而非盲拼，这是有意设计
  （`test_spy_etf_and_real_split_cross_check` 锁定）。

## 5. 未采集项（显式声明）

- 429 / TLS / 5xx / 畸形行等业务边界包为 **synthetic**（`test_marketdata_providers.py` 中以
  `httpx.MockTransport` 构造并注明），不在本目录内。
- 所有保存文件均为真实字节；无任何手工合成 fixture。
- 行尾：仓库 `core.autocrlf=true` 且无 `.gitattributes`，Windows 检出时多行文本（如
  `tencent_us_quote_closed.txt`）的 LF 可能被转为 CRLF（与目录内既有 fixtures 一致）；解析器按
  `splitlines()` 容错，Linux CI 上为原始 LF。JSON 响应均为单行压缩体，不受影响。
- 盘中包已于阶段 2 补采（见 §6）；**真实盘中经 MCP 端到端验收**（含 `USRequestGate` 限速、熔断、
  两源切换在真实网络下的表现）仍留待阶段 3 实盘窗口执行。

## 6. 盘中补采（阶段 2，2026-12-31 常规时段）

采集时间 2026-12-31 **16:12–16:20 UTC（美东 11:12–11:20 EST，常规交易时段内）**，脚本
`.tmp/capture_us_intraday.py`，元数据 `.tmp/us_capture_meta_open*.json`。全部为真实字节。

| 文件 | 端点 / 请求 | 状态 | 摘要（采集时刻实测） |
|---|---|---|---|
| `eastmoney_us_ulist_open.json` | `push2.eastmoney.com/api/qt/ulist.np/get` `secids=105.NVDA,107.SPY` | 200（首次即成功） | NVDA 134.95 开 135.455 高 136.64 低 134.82 量 43719264；`f124=1798733575` = 2026-12-31 **11:12:55 EST**（盘中） |
| `tencent_us_quote_open.txt` | `qt.gtimg.cn/q=usNVDA,usSPY` | 200, 704 B, GBK | NVDA field[30]=`2026-12-31 11:12:40` 价 135.01 量 43632293 额 5919710241 USD；SPY 11:12:39 价 722.06 |
| `eastmoney_kline_us_nvda_open.json` | `push2his.eastmoney.com/.../kline/get` `secid=105.NVDA lmt=5` | 200（经 `50.push2his.eastmoney.com` 边缘主机，见下） | klines=5（12-24…**12-31**），当日盘中 bar：开 135.455 收 **135.025** 高 136.64 低 134.82 量 45046516 额 6110588672 |
| `eastmoney_kline_us_spy_open.json` | 同上 `secid=107.SPY` | 200（apex 主机第 2 次重试成功，16:19:04 UTC） | 当日盘中 bar：开 728.34 收 **721.88** 高 729.18 低 721.79 量 11456476 额 8308334848 |
| `tencent_kline_us_nvda_open.json` | `ifzq.gtimg.cn/appstock/app/usfqkline/get` `usNVDA.OQ,day,,,5,qfq` | 200 | qfqday=5（12-24…**12-31**），当日 bar 开 135.45 收 **134.95** 高 136.64 低 134.82 |
| `tencent_kline_us_spy_open.json` | `usSPY.AM,day,,,5,qfq` | 200 | 当日 bar 开 728.30 收 **721.96** 高 729.18 低 721.91 |

观察与结论：

- **当日 bar 在盘中即出现在两源日 K 末尾**（日期 = 当天），且收盘价等于采集时刻的实时价；不同采集
  时刻数值不同（NVDA：腾讯 134.95 @11:12 → 东财 135.025 @~11:19），而前一交易日 12-30 两源一致
  （136.67）。这是 `finalized_through` 必须“只认 ET 16:05 之后写入的 bar”的直接证据
  （`TestRealIntradayPacket` / `TestFinalizeOnlyFromWrittenBars` 锁定）。
- 盘中行情两源时间戳相差 15 s（11:12:40 vs 11:12:55），价差 0.06 为真实时间差而非格式差；
  成交量差 < 0.5%。东财 `open` 三位小数（135.455），腾讯两位（135.45）。
- **`push2his.eastmoney.com` apex 主机在采集期间持续 `RemoteProtocolError: Server disconnected`**
  （NVDA 连续 30+ 次失败，含 8 s 退避；同一时刻 `push2.eastmoney.com` 与腾讯均首次成功），
  换用编号边缘主机 `50.push2his.eastmoney.com` 后立即 200；SPY 在 apex 第 2 次重试成功。
  与阶段 1 记录一致：该阻断为按主机的 TLS 指纹滚动封锁，而非按 IP——真实盘中验收（阶段 3）
  需覆盖此退化路径（重试 → 切备源）。
