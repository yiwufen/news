# 阶段 1：MCP 服务高并发加固与防雪崩并发设计

> 归属路线图：[architecture-roadmap.md](./architecture-roadmap.md) 第四节 · 基线 `news@53456de` · 2026-12-26
>
> 本文记录阶段 1 的并发模型、状态机边界、防雪崩顺序及验收用例，分 **PR 1A（检索内核并发安全）** 与 **PR 1B（MCP 接入层护城河）** 两步交付。

---

## 一、审计定位的 4 个并发隐患

1. **`VectorIndex` 热重载空指针与撕裂读**（`src/retrieval/vector_index.py`）：`_maybe_reload_locked` 在重载前先置 `self._index = None`，读线程穿过 `embed()` 网络调用后可能撞 `NoneType` 或出现新索引配旧 `id_map`；`_save()` 先替换 `faiss.index` 再替换 `id_map.json`，与 mtime 监控顺序相反。
2. **在线推理路径无连接池 + 60s 阻塞等待**（`src/retrieval/embedding.py`、`src/retrieval/reranker.py`）：每次请求新建 `httpx.post`；遇 SiliconFlow 429 在工作线程内 `time.sleep(60)` 最多 10 轮，16 并发即可打死全站。
3. **无界排队导致僵尸任务堆积**（`src/mcp_server.py`）：全局单一 `CapacityLimiter(16)` 队列无界，突发重查询堆积内存且客户端超时后仍在后台空转。
4. **`ContinuousPipeline` 向量库路径硬编码**（`src/pipeline/continuous.py`）：`_try_create_vector_index()` 固定传 `"data/news.db"` 而非 `self._db_path`。

---

## 二、请求处理拓扑（6 道防线，顺序不可颠倒）

```text
HTTP Request (/mcp)
  1. MCPApiKeyMiddleware      — 多 Key 鉴权，将可信 caller_id 写入 scope["state"]
  2. MCPRateLimitMiddleware   — 按 caller_id 令牌桶限流；超限立即 HTTP 429 + Retry-After 并记指标
  3. MCPCallTrackingMiddleware — 记录 caller_id / cache_hit / degraded / stage_ms
  4. FastMCP Tool 参数校验     — 纯内存校验，不占任何执行池
  5. VersionedByteLRUCache    — Key=(corpus_version, tool, canonical_params)；命中零线程占用
  6. AsyncSingleflight        — 并发合并（asyncio.shield 防取消连坐）；仅 Leader 进入泳道
  7. LaneLimiter (Bulkhead)   — market / fast / standard / heavy 独立信号量 + 排队上限与超时拒绝
       └─ 检索内核：VectorIndex 不可变快照 + CachedEmbeddingProvider
                   + 共享 httpx.Client 连接池 + OnlineCircuitBreaker（429 秒熔断降级）
```

**关键原则**：
- 缓存与 Singleflight 位于泳道限流**之前**，100 并发查同一热点只占 **1 个**泳道槽位。
- 保持 `run_pipeline()` / `run_continuous()` 同步公开接口语义不变（遵守 `SHARED_RULES.md`）；在线/离线策略通过 `online=True`（由 `serve_singletons.py` 注入）彻底隔离。

---

## 三、核心原语设计

### 1. `OnlineCircuitBreaker`（`src/retrieval/resilience.py`）
- 三态线程安全状态机：`CLOSED` / `OPEN` / `HALF_OPEN`。
- **429 快速熔断**：在线路径遇 HTTP 429 **零 sleep、1 次即熔断**，冷却时间 `clamp(Retry-After, 10s, 60s)`；其他错误连续失败 `threshold=3` 进入 `OPEN`（默认 `30s`）。
- **Half-Open 单探针防惊群**：冷却到期后仅放行 **1 个**探针请求（`_probe_in_flight=True`），其余并发仍秒级降级，探针通过 `try/finally` 释放状态防泄漏。

### 2. `VectorIndex` 不可变快照 + `CachedEmbeddingProvider`
- `_VectorSnapshot(index, id_map, reverse_map, dim, mtime)` 构造完成后单次原子赋值替换 `self._snapshot`，彻底消除 `self._index = None` 窗口。
- `_save()` 改为先 `os.replace(id_map.json)`、后 `os.replace(faiss.index)`。
- `CachedEmbeddingProvider` 提供线程安全 LRU（默认 `maxsize=4096`，约 ≤ 25MB）+ 按 `(model, text)` 的 `threading.Event` Singleflight；只缓存成功向量，异常绝不缓存。

### 3. `corpus_version` + 字节有界 LRU + `AsyncSingleflight`（PR 1B）
- `kb_meta(key='corpus_version')` 在 `ContinuousPipeline.run()` 实际写盘/图同步后原子递增；serve 侧 1 秒 TTL 缓存读取 `(corpus_version, faiss_mtime)`，并叠加安全兜底 `max_ttl_s=300`。
- `VersionedByteLRUCache` 存紧凑 UTF-8 JSON `bytes`，按字节上限控内存（`max_bytes=32 MiB`、`max_entry_bytes=2 MiB`、`max_entries=1024`），读取时 `json.loads()` 天然深拷贝隔离；**含 `error` / `errors` / `warnings` / `degraded=True` 的响应绝不入缓存**。
- `AsyncSingleflight` 通过 `asyncio.shield(task)` 防止单客户端断开连坐其他等待者，`done_callback` 确保必清理 `inflight` 表。

### 4. 分泳道舱壁隔离 + 多租户令牌桶（PR 1B）
- 泳道默认配额（均支持环境变量覆盖）：
  - `market`：并发 32 / 队列 64 / 超时 3s（纯异步 IO）
  - `fast`（`expand_graph_detail`）：并发 8 / 队列 16 / 超时 5s
  - `standard`（常规 `search_knowledge`）：并发 8 / 队列 24 / 超时 10s
  - `heavy`（`TOPIC_RESEARCH` 或 `hops >= 3`）：并发 3 / 队列 6 / 超时 8s
- `MCP_API_KEYS` 支持 JSON 多 Key 映射（向后兼容单一 `MCP_API_KEY`），绑定可信 `caller_id`，超限返回 `HTTP 429 + Retry-After` 并落盘指标库。

---

## 四、交付拆分与验收用例

- **PR 1A**：`VectorIndex` 不可变快照 + `src/retrieval/resilience.py` + `embedding.py`/`reranker.py` 在线模式 + `serve_singletons.py` + `continuous.py` 路径修复 + 并发单测（用例 1~4）。
- **PR 1B**：`kb_meta.corpus_version` + `src/mcp_resilience.py` + `mcp_server.py`/`cli.py`/`mcp_middleware.py` + 并发单测（用例 5~10）+ 本地并发压测脚本。
