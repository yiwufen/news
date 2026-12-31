# 金融知识底座 × FinTrace 架构演进路线图

> 文档真源：`news/docs/architecture-roadmap.md` · 基线 `news@806f3ed` / `fin-trace@b446a8a` · 创建于 2026-12-26
>
> 本文是 `news`（上游知识与行情底座）与 `fin-trace`（下游多跳推理 Agent 与 V3.0 情报产品）联合演进的单一权威路线图。所有跨项目接口与底层架构改造按本路线图分阶段推进，每阶段保持**可独立上线、可回滚、零停服**。项目级基础数据契约与开发约束仍以 [`docs/SHARED_RULES.md`](./SHARED_RULES.md) 为准。

---

## 一、核心架构原则（长期守住）

1. **上下游职责边界不变**：`news` 只做可溯源的事实、图谱与行情底座，不混入用户账号/推送/推理结论；`fin-trace` 负责多跳推理、订阅投递与产品交互，不直连上游数据库也不做爬虫清洗。
2. **证据优先与显式降级**：保留 statement-level `KnowledgeUnit`（原文片段、冲突不覆盖）与 `ku_id` 强制溯源；任何外部依赖失败或缓存降级必须显式标注（`degraded` / `warnings`），禁止静默降级。
3. **契约单源、禁止下游长期打补丁**：跨项目枚举、DTO 与错误码以机器可读 Schema 为唯一真源；下游如因上游缺陷临时绕行，必须在同一轮次在上游立项清理。
4. **按真实指标触发重型迁移**：在单机 3.8GB 内存与当前流量下，先通过“削峰、异步化、版本化缓存、确定性接口”榨干单机能力；存储引擎迁移与集群化严格按阶段 5 阈值触发。

---

## 二、分阶段总览

| 阶段 | 主题 | 主要涉及仓库 | 估算 | 状态 | 核心交付与验收门禁 |
|---|---|---|---|---|---|
| **阶段 0** | 契约单源 + 可观测基线 | `news` + `fin-trace` | 2~3 日 | 已完成 | `contracts/v1/` 机器可读契约 + 双端 CI 锁死；`mcp_call_log` 迁出主库并补齐 `caller_id` / `cache_hit` / `degraded` / 分段耗时 |
| **阶段 1** | `news` 高并发加固与防雪崩 | `news` | 1~1.5 周 | 已完成 | Embedding/Reranker 在线连接池 + 429 快速熔断降级；`VectorIndex` 不可变快照；`corpus_version` 字节有界 LRU + Singleflight；分泳道并发隔离 + 多租户令牌桶限流 |
| **阶段 2** | 确定性同步平面（双平面解耦） | `news` + `fin-trace` | 1~2 周 | 已完成 | `/api/sync/v1/*` 游标增量事件与直连边端点；`fin-trace` V3.0 告别 31 天按天轮询并打通 Phase 4 间接关联；透传 `edge_role`/`edge_scope` |
| **阶段 3** | 实体主数据锚定 + 行情融通 | `news` + `fin-trace` | 2 周 | 已完成 | `Entity` 锚定 `marketdata/instruments`（补 `short_name`/`secid`）；轻量化实体搜索 `/api/sync/v1/entities/search`；`fin-trace` 接入行情工具 |
| **阶段 4** | 信源升维与抽取契约收紧 | `news` + `fin-trace` | 2~3 周 | 进行中（`news` 侧已落地） | 接入巨潮资讯（CNINFO）与港交所披露易（HKEXnews）交易所公告（带真实 `source.url` 与 `tickers`）；`entities[].role` 收敛为 7 值受控闭集；打通 `/api/sync/v1/feedback` 与 `eval/` 导出闭环；美股行情可行性评估已落档（[us-marketdata-feasibility.md](./design-issues/us-marketdata-feasibility.md)） |
| **阶段 5** | 存储收敛与水平扩展（预案） | `news` | 按需 | 预案 | 命中红线阈值后，迁至 PostgreSQL + `pgvector` + Redis、读写拆机、自建推理池、`knowledge-mcp` 无状态多副本 |

---

## 三、阶段 0 实施清单：契约单源 + 可观测基线

> 目标：在不动业务行为的前提下，先建立跨项目契约防漂移机制与真实性能观测基线，为阶段 1~2 提供安全网。

### 3.1 跨项目契约单源（`contracts/v1/`）

- [x] 在 `news/contracts/v1/` 建立机器可读契约文件 `kg-contract.json`（JSON Schema / 规范清单），收敛为唯一真源：
  - `event_types`：32 类 canonical 英文值闭集（与 `src/schemas/enums.py` 的 `UnitType` 同源校验）
  - `intents`：6 种查询意图（`ENTITY_OVERVIEW` / `ENTITY_TIMELINE` / `RELATIONSHIP_QUERY` / `COMPARATIVE_ANALYSIS` / `EVENT_ANALYSIS` / `TOPIC_RESEARCH`）
  - `edge_roles`（`subject` / `object`）与 `edge_scopes`（`corporate` / `environment`）
  - `mcp_tools`：已暴露的 5 个 MCP 工具名与参数边界（`hops: 1..5`、`top_k: 1..100`、`time_range: YYYY-MM-DD:YYYY-MM-DD`）
  - `error_payload`：确定性错误载荷契约（`isError=false` + `{"error": "..."}`）
- [x] `news` 侧新增确定性单元测试，断言 `contracts/v1/kg-contract.json` 与代码真实定义（`UnitType`、`IntentType`、`MAX_HOPS` 等）**逐项一致**，任何漂移直接阻断 CI。
- [x] `fin-trace` 侧引入契约副本或同步校验脚本（`contracts/kg-contract.json`），新增单元测试锁定 `src/agent/tools.ts` 的 `EVENT_TYPES`、`config.example.json` 的 `feed_event_types` 均为契约子集/一致，消除人工对照。

### 3.2 MCP 可观测基线与日志库解耦

- [x] **日志库解耦**：[mcp_logger.py](../src/admin/mcp_logger.py) 默认写入独立指标库 `data/metrics.db`（支持显式传参兼容现有单测），不再与离线知识化共享 `data/news.db` 的 SQLite 写锁；`admin` 的 [mcp_stats.py](../src/admin/routers/mcp_stats.py) 同步指向同一指标库（并兼容读旧库或明确切换）。
- [x] **扩展可观测字段**（向后兼容增量列迁移）：
  - `caller_id`：调用方标识（由请求头/Key 派生，缺省 `default`，为阶段 1 多租户限流打基础）
  - `cache_hit`：`0/1`（为阶段 1 缓存命中率评估提供基线）
  - `degraded`：`0/1`（响应含降级/告警标记时记录）
  - `stage_ms`：JSON 文本，记录关键阶段耗时（如 `entity_ms` / `search_ms` / `graph_ms` / `total_ms`）
- [x] 更新 `admin` 统计查询接口，支持按 `caller_id` 与耗时分位查看近期调用，不破坏现有 `/api/v1/mcp/stats` 响应兼容。

### 3.3 阶段 0 验收门禁

- `news`：`uv run pytest` 全绿、`uv run pyright .` 0 错误。
- `fin-trace`：`npm run typecheck` 通过、`npm test` 全绿。
- 线上行为零变化：现有 MCP 工具签名、返回结构、健康检查与部署方式完全兼容。

---

## 四、阶段 1 实施清单：`news` 高并发加固与防雪崩

> 目标：在现有 3.8GB 单机上消灭线程池假死隐患，通过版本化缓存、Singleflight 与分泳道限流将抗压能力提升一个数量级。

### 4.1 在线推理路径异步化与快速熔断降级

- [x] 拆分 [embedding.py](../src/retrieval/embedding.py) 与 [reranker.py](../src/retrieval/reranker.py) 的**在线查询策略**与**离线批处理策略**：
  - 在线路径使用共享连接池（`httpx.Client` keep-alive），设置短超时（Embedding ≤ 5s，Reranker ≤ 4s）；
  - **在线路径严禁 `time.sleep(60)`**：遇 429/5xx/超时立即触发熔断器（冷却窗口可配置，Half-Open 单探针防惊群），直接降级为 BM25/结构化融合排序并在结果附 `warnings` + `degraded=true`；60s 冷却退避仅保留给离线 `index-vectors`。
- [x] `search_knowledge` 对 `ENTITY_TIMELINE`、`expand_graph_detail` 等无需语义重排的快路径确保零外部推理 API 调用。

### 4.2 `corpus_version` + 三级缓存 + Singleflight

- [x] 在 [knowledge_base.py](../src/knowledge_base.py) 引入 `kb_meta` 表维护单调递增 `corpus_version`；每次 `run_continuous()` 实际写入新数据提交时原子递增。
- [x] 在服务层新增进程内轻量缓存组件（见 [phase-1-concurrency-design.md](./phase-1-concurrency-design.md)）：
  - **字节有界结果 LRU 缓存**：Key = `(corpus_version, tool_name, canonical_params)`，参数自动规范化，默认 32 MiB 上限防 OOM，错误与降级响应绝不入缓存；
  - **Embedding 向量缓存**：`query_text -> vector`（LRU + 线程级 Singleflight，直接大幅削减外部 Embedding RPM 消耗）；
  - **Singleflight（并发合并）**：同 Key 并发请求仅放行 1 次回源，其余 `await asyncio.shield(...)` 共享同一 Future，正确处理异常传播与单请求取消不连坐。
- [x] `VectorIndex` 改为不可变快照原子替换（`_VectorSnapshot`）并修正 `_save()` 落盘顺序，消除并发重载撕裂读与空指针风险。

### 4.3 舱壁隔离（分泳道）与多租户限流

- [x] 将 [mcp_server.py](../src/mcp_server.py) 的单一无界 `CapacityLimiter(16)` 升级为四条带排队上限与超时的独立泳道信号量：
  - **行情泳道（`market`）**：纯异步 IO，默认 32 并发 / 64 队列
  - **快泳道（`fast`）**：`expand_graph_detail`，默认 8 并发 / 16 队列
  - **标准泳道（`standard`）**：常规 `search_knowledge`，默认 8 并发 / 24 队列
  - **重泳道（`heavy`）**：`TOPIC_RESEARCH` 或 `hops >= 3`，默认 3 并发 / 6 队列
- [x] 升级 `MCPApiKeyMiddleware` 支持多租户 Key 映射（`MCP_API_KEYS` JSON，向后兼容原 `MCP_API_KEY`），接入令牌桶限流（`MCPRateLimitMiddleware`），超限立即返回 `HTTP 429 + Retry-After` 并记录指标。

### 4.4 阶段 1 验收门禁

- 确定性单测覆盖：429 快速熔断降级（单请求耗时 < 5s 不卡死线程）、`corpus_version` 递增自动失效、Singleflight 并发合并（N 并发只回源 1 次）、分泳道互不饿死、多 Key 限流返回 429。
- 本机压测脚本验证：50 并发热点实体查询 + 模拟上游 429，服务不 OOM、不假死、快泳道 P95 稳定。
- 回归门禁：`uv run pytest`、`uv run pyright .`、`scripts/eval_guard.py` 全部通过。

---

## 五、阶段 2 ~ 5 轮廓与触发条件（待前序阶段完结后细化）

### 阶段 2：确定性同步平面（双平面解耦）
- `news` 新增 `/api/sync/v1/entities/{entity_id}/events`（按 `ingested_at` + `ku_id` 游标分页）、`/api/sync/v1/events/feed`（批量增量流）、`/api/sync/v1/entities/{entity_id}/relations`（直接暴露 [graph_edge_design.md](./graph_edge_design.md) 的 4 类直连边 + `source_ku_ids`）。
- `fin-trace` 的 `IntelligenceKgGateway` 双轨切换至同步 API（31 次/公司降为 1~2 次），Phase 4 间接关联消费结构化直连边；Agent 工具透传 `edge_role`/`edge_scope`。

### 阶段 3：实体主数据锚定 + 行情融通
- `Entity` 增加 `short_name` 与 `secid`，以 [universe.py](../src/marketdata/universe.py) 的 5,564 只 A 股主数据及主要港/美股锚定种子实体，EntityResolver 改为"主数据优先链接 + 开放实体保守匹配"。
- `fin-trace` 对话外层路由器与公司档案页接入 `search_stocks` / `get_stock_quotes` / `get_stock_history`，实现"行情快路径 + K 线事件锚点"。

### 阶段 4：信源升维与抽取契约收紧
- [x] 接入交易所公告（巨潮资讯 CNINFO / 港交所披露易 HKEXnews），打通 `news_articles -> RawDocument -> KnowledgeUnit` 全链路真实 `source.url` 与精确 `tickers`。
- [x] `entities[].role` 收敛为 7 值受控闭集（`actor`/`target`/`counterparty`/`regulator`/`insider`/`mentioned_only`/`unknown`），明确区分核心当事方与 `mentioned_only`，并升级 `contracts/v1/kg-contract.json` 至 `1.3.0`。
- [x] 打通 `/api/sync/v1/feedback`（独立 `data/feedback.db`）与 `scripts/export_feedback_to_eval.py` 评估回流闭环。
- [x] 完成美股正股及主要 ETF 行情可行性评估并落档至 [`docs/design-issues/us-marketdata-feasibility.md`](./design-issues/us-marketdata-feasibility.md)（美股行情代码实现拆分至后续独立 PR）。

### 阶段 5：存储收敛与集群化（按阈值触发）
- **触发阈值（命中任一即启动）**：持续在线流量 > 30 QPS；单机 3.8GB 内存常驻 > 80%；数据量突破 20 万 KU / 10 万实体；或需要多实例高可用。
- **迁移路径**：`SQLite + FAISS + Neo4j` → `PostgreSQL + pgvector + 邻接表递归查询`；引入 Redis 共享缓存/Singleflight/限流；Ingestion 与 Serving 拆机；自建 BGE Embedding/Reranker 推理池；利用现有 `stateless_http=True` 做 `knowledge-mcp` 无状态多副本扩缩。

---

## 六、交接记录

| 日期 | 阶段 | 仓库与提交 | 关键结果 / 实测对比 | 遗留项 |
|---|---|---|---|---|
| 2026-12-26 | 路线图立项 | `news` (#25, `2107267`) | 完成 6 阶段架构演进路线图与阶段 0~1 可执行清单 | — |
| 2026-12-26 | 阶段 0 | `news` (#26, `53456de`) + `fin-trace` (#47, `91ceabf`) | 落盘 `kg-contract.json` 双端 CI 锁死；`metrics.db` 独立解耦 + `caller_id`/`cache_hit`/`degraded`/`stage_ms` 全链路打通；`news` 472 passed / `eval_guard` PASS，`fin-trace` 18 套件全绿 | — |
| 2026-12-26 | 阶段 1 | `news` (PR 1A #27 + PR 1B `feat/phase-1b-mcp-resilience`) | `VectorIndex` 不可变快照 + 在线 429 秒熔断与单探针恢复 + Embedding LRU/Singleflight + `corpus_version` 字节有界 LRU + `AsyncSingleflight` + 四泳道背压 + 多 Key 令牌桶 429；10 条并发验收用例与本地 50 并发压测全部通过 | 推进阶段 2（确定性同步平面） |
