# 美股正股及主要 ETF 行情可行性评估与独立 PR 实施蓝图

> 关联议题：`yiwufen/news#32`（Phase 4 评估交付物） · 编写于 2026-12-31
> 适用范围：`src/marketdata/` 与（可选）`src/entity_master.py`

---

## 一、评估结论

- **可行性结论**：**明确可行、建议实施**。
- **推荐技术方案**：采用「**东方财富（主源）+ 腾讯财经（高稳定备源）+ 热门美股/ETF 本地种子 + `suggest` 兜底回写**」架构，零付费成本、零新增第三方依赖（复用 `httpx` + `SQLite`），与现有 `src/marketdata/` 的多源 failover、熔断冷却与显式降级机制高度同构。
- **PR 拆分决策**：**拆分至独立后续 PR 实施**（如 `feat(marketdata): support US equities and major ETFs`），不在 `news#32` Phase 4 混入美股行情代码改动，确保 Phase 4 信源升维/角色闭集/反馈回流职责纯粹、零回归风险。

---

## 二、现有 `src/marketdata/` 基线与硬约束

1. **资源与依赖约束**：单机 3.8GB 内存、低频 Agent 调用、不引入重型第三方 SDK，复用 `httpx` + 独立 `data/market.db`。
2. **显式降级原则**：遵循 [`docs/SHARED_RULES.md`](../SHARED_RULES.md)，外部源不可用时必须返回显式 `stale`/`degraded` 标记或结构化错误，禁止静默降级。
3. **单源风险约束**：东财 `push2` 在本机曾出现 TLS 指纹域名级滚动封锁，**任何新市场均不可单源依赖东财**，必须具备独立备源与熔断器。
4. **当前覆盖现状**：已支持 A 股（`0.*`/`1.*`）、港股（`116.*`）及 5 个 A/H 指数（`100.*`）；`src/entity_master.py` 已有 6 条 `CURATED_CROSS_MARKET_MASTERS`（特斯拉/英伟达/苹果/微软/台积电/华为），目前 `secid=None`。

---

## 三、候选数据源多维对比

| 候选数据源 | 类型/费用 | 正股 + ETF 覆盖 | 实时 Quote | 历史日 K（前复权） | 限流与稳定性 | 合规与接入成本 | 综合定位 |
|---|---|---|---|---|---|---|---|
| **东方财富 `push2` / `push2his` / `searchapi`** | 免费网页接口（免 Key） | ✅ 全美股正股 + 主要 ETF（`105` NASDAQ / `106` NYSE / `107` AMEX-Arca） | ✅ 批量 `ulist.np/get` | ✅ `kline/get` `fqt=1` 数年历史 | ⚠️ 无 SLA，存在 TLS 指纹滚动断连风险 | 零新依赖，与 `EastMoneyProvider` 协议同构 | **一期主源（配熔断）** |
| **腾讯财经 `qt.gtimg.cn` / `ifzq.gtimg.cn`** | 免费网页接口（免 Key） | ✅ 美股正股 + 主要 ETF（`usNVDA`/`usSPY`/`usQQQ`，Quote 无需区分交易所） | ✅ `qt.gtimg.cn/q=us...`（GBK） | ⚠️ `ifzq` 美股日 K 约 640~800 根上限，需验证交易所后缀（`.OQ`/`.N`） | ✅ 本机实测高稳定，极少封 IP | 零新依赖，复用 `TencentProvider`，需补充美股解析 fixture | **一期备源（高稳定）** |
| **Yahoo Finance v8 Chart（非官方）** | 免费非官方（免 Key） | ✅ 最全（正股 + 全量 ETF + 全球指数） | ✅ 15min 延迟/盘中 | ✅ `adjclose` 数十年全史 | ❌ 对云/NAT IP 严厉限流（429/999/crumb 漂移） | ToS 禁商用，结构易变 | 仅作可选第三备源，不建议主用 |
| **Polygon.io（Massive）** | 商业 API（免费档 / $29+/mo） | ✅ 全美股 + ETF + 官方参考数据 | 免费仅 EOD；实时需付费 | ✅ 免费 2 年 EOD；付费全史 | 免费仅 5 req/min；付费高稳定有 SLA | ✅ 官方合规、REST 规范 | **商业化/高并发首选付费源** |
| **Finnhub** | 商业 API（免费档 / $49.99+/mo） | ✅ 全美股 + ETF | ✅ 免费 60 req/min | ❌ 免费档已关闭日 K 线 | 60/min 较宽裕 | 免费仅限个人非商用 | 仅适合付费场景作 Quote 备源 |
| **Twelve Data / Stooq** | 免费受限 / 付费 | ✅ 美股 + ETF | Twelve Data 8 req/min；Stooq 仅 EOD | Twelve Data 1 年；Stooq 多无前复权 | 限流偏紧或按日封顶 | Twelve Data 免费禁商用 | 不推荐作为主方案 |

---

## 四、A/H/US `secid` 兼容边界与必须处理的 6 处改造点

复用东财 `secid` 体系（`105`=NASDAQ、`106`=NYSE、`107`=AMEX/NYSE Arca）时，独立 PR 必须同步处理以下边界：

1. **符号与 A 股拼音消歧（高危）**：
   - `src/marketdata/universe.py` 当前将纯 ASCII 字母查询直接路由至 `find_by_pinyin_prefix`。
   - 改造后须改为：**先精确匹配 `find_by_symbol(q.upper())`，再合并/回退 `find_by_pinyin_prefix(q.upper())`**；短代码与 A 股拼音冲突（如 `JD`）时返回多候选显式 `ambiguous`，禁止静默误选。
   - 支持 `.US` 后缀与 `US` 前缀（如 `NVDA.US`、`SPY.US`）：先查本地 `instruments`（`market IN (105, 106, 107)`），未命中走东财 `suggest`（允许 `"UsStock"` 并识别 ETF 分类）后回写落库。
2. **代码正则与模型字段扩展**：
   - `src/marketdata/quotes.py`：`_SECID_RE` 扩展支持 `105|106|107` 及含点/下划线代码（如 `BRK.B` 规范化映射）。
   - `src/marketdata/models.py`：`Instrument.asset_type` 扩展为 `"stock" | "index" | "etf"`；`Quote` 补充可选 `currency`（`"CNY" | "HKD" | "USD"`），避免下游将美元价格误作人民币展示。
3. **美东交易时段与夏令时（DST）口径**：
   - 使用 Python 3.13 标准库 `zoneinfo.ZoneInfo("America/New_York")` 判断常规盘 `09:30–16:00 ET`（自动兼容冬/夏令时）。
   - 美股日 K 线的 `today` 判定必须采用美东日期而非 CST 日期，避免北京时间清晨误触发当日尚未开盘的 K 线补拉。
4. **本地种子与保留机制**：
   - `MarketStore.replace_instruments()` 仅清理 `market IN (0, 1)`，天然保留 `105/106/107` 记录。
   - 预置 `DEFAULT_US_INSTRUMENTS`（Top 50 热门美股正股 + Top 20 核心 ETF，如 `SPY`/`QQQ`/`VOO`/`VTI`/`IWM`/`DIA`/`SOXX`/`XLK`/`XLF`/`XLE`/`GLD`/`SLV`/`TLT`/`KWEB`/`FXI`/`ARKK`/`SMH`），实现零网络命中高频查询。
5. **独立 Failover 链路**：
   - **Quote 链**：`EastMoneyProvider (105/106/107)` → `TencentProvider (qt.gtimg.cn us{SYMBOL})` → 本地 `quote_snapshot`（`stale: true`）→ `AllSourcesUnavailable`。
   - **日 K 链**：`EastMoneyProvider (push2his fqt=1)` → `TencentProvider (ifzq usfqkline)` → 本地 `kline_daily`（`degraded: true`）→ 结构化 `error`。
   - 预留环境变量切换点，便于后续商用接入 `PolygonProvider` / `FinnhubProvider`。
6. **与 `EntityMasterIndex` 的可选联动边界**：
   - 当前 `src/entity_master.py` 的 `VALID_STOCK_SECID_RE` 仅覆盖 A/H 股（`^(0|1|116)\.\d{5,6}$`）。
   - 独立 PR 中可先让行情 MCP 工具独立支持美股；若同步将 `Entity.secid` 扩展至 `105/106/107`（覆盖 `CURATED_CROSS_MARKET_MASTERS` 中的 NVDA/TSLA/AAPL/MSFT/TSM），需在同一 PR 联动更新 `docs/SHARED_RULES.md §3.4`、`src/entity_master.py`、`src/sync_api/repository.py` 与 `scripts/anchor_entity_master.py`。

---

## 五、独立后续 PR 实施前置条件与验收清单

1. **前置抓包固化**：在美东盘中/盘后各采集一组东财与腾讯美股正股 + ETF 真实响应，校验字段精度、复权口径与 `BRK.B` 特殊符号，固化为离线测试 fixture。
2. **单测覆盖**：美股/ETF 搜索消歧（含 `JD` 碰撞）、`America/New_York` 冬夏令时交易时段与日期切换、东财 429/TLS 断连自动切腾讯备源、离线降级 `stale`/`degraded` 语义。
3. **契约与门禁**：更新 `contracts/v1/kg-contract.json`（如需新增参数或 `currency` 契约），确保 `uv run pytest`、`uv run pyright --pythonplatform Linux .` 与 `scripts/eval_guard.py` 全部通过。
