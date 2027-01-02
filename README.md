<h1 align="center">Financial Knowledge Retrieval Foundation</h1>

<p align="center">
  <strong>将原始金融新闻转化为可检索、可溯源、可组合的知识图谱</strong><br/>
  <sub>面向 AI Agent 的金融知识检索底座 — MCP Server + Hybrid Retrieval + GraphRAG</sub>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.13+-3776AB?logo=python&logoColor=white" alt="Python" />
  <img src="https://img.shields.io/badge/Vector-FAISS-008CC1?logo=vector&logoColor=white" alt="Vector DB" />
  <img src="https://img.shields.io/badge/Graph-Neo4j-008CC1?logo=neo4j&logoColor=white" alt="Graph DB" />
  <img src="https://img.shields.io/badge/Search-Hybrid_(BM25_%2B_Dense_%2B_Graph)-FF6F00" alt="Hybrid Search" />
  <img src="https://img.shields.io/badge/LLM-Anthropic_Claude-191919?logo=anthropic&logoColor=white" alt="LLM" />
  <img src="https://img.shields.io/badge/Protocol-MCP_Streamable_HTTP-6A1B9A" alt="MCP" />
</p>

<p align="center">
  <em>Transform raw financial news into searchable, traceable, composable knowledge — for AI agents.</em>
</p>

---

从新闻、公告等原始文档抽取可回溯的知识单元（KnowledgeUnit），归一实体、合并事件簇，再通过 MCP 向 Agent 提供证据、关系和行情。调用方负责分析和判断。

| 需求 | 从哪里开始 |
| --- | --- |
| 已有服务地址，只想接入 Agent | [连接现有服务](#连接现有服务) |
| 在干净检出上验证 API | [本地开发](#本地开发)，无需 Docker、外部 API 密钥或生产数据 |
| 在自己的机器运行三项服务 | [自行部署](#自行部署)，维护已有主机见[发布与回滚](deploy/README.md) |
| 报告问题、提交改动或查阅设计背景 | [贡献指南](CONTRIBUTING.md) · [文档导航](docs/README.md) · [项目规范](docs/SHARED_RULES.md) |

## 连接现有服务

项目的 **Streamable HTTP** 入口为 `https://kg.yiyiyiwufeng.cn/mcp`。可用性和当前访问策略请向实例维护者确认。ZCode 连接示例如下，若要求鉴权，另在客户端私密配置中设置请求头。连接后先初始化，再调用 `tools/list`。

```json
{
  "mcpServers": {
    "knowledge": {"type": "url", "url": "https://kg.yiyiyiwufeng.cn/mcp"}
  }
}
```

同一受信任的 `edge-net` 上可使用 `http://knowledge-mcp:8000/mcp`。

- 服务端设置了 `MCP_API_KEY` 或 `MCP_API_KEYS` 时，请求需带 `Authorization: Bearer <分配的密钥>`。配置同时保护 `/mcp` 和 `/api/sync/v1`。两者均为空会关闭此鉴权，仅适用于隔离开发。
- 多调用方用 `MCP_API_KEYS` 配置 JSON 对象，例 `{"reader":{"key":"<独立密钥>","rps":2,"burst":4}}`。单密钥可并存。格式错误会导致鉴权配置加载失败。密钥只存入客户端的私密配置，Admin 凭据另行管理。
- 返回 401 时检查密钥和请求头。收到 429 时降低调用频率。工具参数和返回结构以 [MCP 注册实现](src/mcp_server.py) 和实例返回的 schema 为准。

| 工具 | 典型输入与结果 |
| --- | --- |
| `search_knowledge` | `entities` 和查询意图，返回知识单元、实体、事件簇和图谱摘要 |
| `expand_graph_detail` | 传上一步返回的 `cluster_ids`，展开节点、边与路径 |
| `search_stocks` | 用 `query` 搜索名称或代码，先从候选项中确认 `secid` |
| `get_stock_quotes` | `symbols`（最多 50 个），检查 `market_time`、`stale` 和未解析项 |
| `get_stock_history` | 单个 `symbol` 和可选起止日期，返回前复权日 K 线，每次最多 500 条 |

### 工具调用示例

**search_knowledge** — 查公司概况：

```json
{
  "entities": ["小米集团"],
  "intent": "ENTITY_OVERVIEW",
  "time_range": "2025-04-01:2026-05-26",
  "top_k": 20
}
```

**search_knowledge** — 查两公司关系：

```json
{
  "entities": ["比亚迪"],
  "target_entity": "特斯拉",
  "intent": "RELATIONSHIP_QUERY",
  "hops": 2
}
```

**search_knowledge** — 查特定事件类型：

```json
{
  "entities": ["宁德时代"],
  "intent": "EVENT_ANALYSIS",
  "event_types": ["restructuring", "investment"]
}
```

**expand_graph_detail** — 展开图谱详情：

```json
{
  "cluster_ids": ["cluster_abc123"]
}
```

> `cluster_ids` 必须来自 `search_knowledge` 返回的 `graph_data.clusters_overview[].cluster_id`。

### 查询意图一览

| Intent | 适用场景 |
|--------|---------|
| `ENTITY_OVERVIEW` | 查公司/人物概况与最新动态（默认） |
| `ENTITY_TIMELINE` | 按时间线梳理实体事件 |
| `RELATIONSHIP_QUERY` | 查两个实体间关系路径（需配合 `target_entity`） |
| `COMPARATIVE_ANALYSIS` | 多实体对比分析 |
| `EVENT_ANALYSIS` | 按事件类型筛选 |
| `TOPIC_RESEARCH` | 主题/产业链研究 |

> 风险/担保/事件影响场景不再设专用意图，改用上表意图叠加 `event_types` 过滤。
> 例如查「恒大集团的债务风险」用 `ENTITY_OVERVIEW` + `event_types=["债务违约","监管处罚/合规调查"]`；
> 查担保关系用 `RELATIONSHIP_QUERY`（图谱 expand 接口仍提供担保链/循环担保分析）。

实体名称优先使用中文，常见英文简称也能解析。知识库按离线处理进度更新，行情由独立数据源提供。留意返回的降级标记和数据时间。

## 本地开发

在独立、全新检出中安装 uv 和 Python 3.13，从仓库根目录执行。安装依赖需要网络或已预热的缓存。使用未导出同名密钥、数据库路径和代理配置的终端，避免环境变量覆盖示例。

```bash
uv sync --locked
```

按[本地验证步骤](docs/local-check.md)从 [`.env.example`](.env.example) 创建隔离的根目录 `.env` 和可写的 `data/`。两个终端分别启动 MCP 和 Admin API。

```bash
uv run --env-file .env knowledge-cli serve --host 127.0.0.1 --port 8000
uv run --env-file .env uvicorn src.admin.app:create_app --factory --host 127.0.0.1 --port 8001
```

第三个终端按[工具发现与登录检查](docs/local-check.md#验证两个服务)验证五个工具、SQLite 和受保护的 Admin 接口。新库没有新闻数据。可浏览 `http://127.0.0.1:8001/api/docs`，前端另行启动。结束后两个服务分别按 Ctrl+C。

提交前在 Linux 或 WSL 中用独立的 Linux 虚拟环境运行以下检查。Windows 原生可验证 API，完整测试和类型检查涉及 `fcntl`、`os.killpg` 等 POSIX 接口。检索改动另按[共享规范第 8 节](docs/SHARED_RULES.md)运行回归门禁。

```bash
uv run pytest
uv run pyright .
```

## 自行部署

按 [Compose 安装步骤](docs/local-check.md#使用-compose)准备独立 Docker 环境、两个外部网络 `knowledge-net` 和 `edge-net`、`KNOWLEDGE_DIR/.env` 与 `KNOWLEDGE_DIR/data/`。应用栈含 Neo4j、MCP 和内嵌前端的 Admin，默认无宿主机端口。入口代理、抓取和知识化进程单独管理，详见[运维手册](deploy/README.md)。

| 使用范围 | 必填配置或外部依赖 |
| --- | --- |
| MCP 与 Admin API 自检 | 本文示例启用 `MCP_API_KEY`、`ADMIN_TOKEN`、`JWT_SECRET`。无用户时 `ADMIN_TOKEN` 初始化 `admin` 密码，并持续作为超级管理员 Bearer 凭据。留空不会开放受保护接口。未设置 `JWT_SECRET` 时进程重启会使旧 JWT 失效 |
| Compose 和图谱 | 设置 `NEO4J_USER=neo4j`、强随机 `NEO4J_PASSWORD` 和 `NEO4J_URI=bolt://neo4j:7687`。原生开发使用可达的 Neo4j 地址。仅工具发现和 Admin 登录可跳过图服务 |
| 采集、抽取和检索 | 抓取需访问上游数据源。抽取需有效的 `ANTHROPIC_API_KEY` 和兼容服务，可调整 `ANTHROPIC_API_BASE_URL`、`ANTHROPIC_MODEL`。图同步默认开启。查已有证据需先有已建库的数据 |
| 可选检索增强 | 向量化配置 `OPENAI_EMBEDDING_API_KEY`、`OPENAI_EMBEDDING_BASE_URL`、`OPENAI_EMBEDDING_MODEL` 和 FAISS 索引。更换维度需重建索引。重排单独使用 `SILICONFLOW_API_KEY`。缺少对应配置时跳过相应增强 |
| 行情与入口 | 实时行情、历史补全及在线消歧依赖外部行情源。只在另行启用 Cloudflare Tunnel 时需要 `TUNNEL_TOKEN` |

## Architecture

```mermaid
flowchart TB
    subgraph Sources["Data Sources"]
        EM["EastMoney 7x24 Crawler"]
    end

    subgraph ETL["ETL Pipeline (LLM-Powered)"]
        direction TB
        EXT["LLM Structured Extraction<br/>RawDocument → KnowledgeUnit"]
        ENT["Entity Resolution<br/>Normalization + Dedup + Cross-lingual"]
        CLU["Event Clustering<br/>Conservative Multi-source Merge"]
    end

    subgraph Storage["Storage Layer"]
        SQL["SQLite<br/>Primary Store"]
        NEO["Neo4j<br/>Knowledge Graph"]
        LDB["FAISS<br/>Dense Vector Index"]
        FTS["FTS5<br/>BM25 Full-text Index"]
    end

    subgraph Retrieval["Hybrid Retrieval Engine"]
        direction LR
        EID["Entity-ID Lookup"]
        DENSE["Dense Retrieval<br/>Vector Similarity"]
        BM25["BM25 Full-text<br/>+ Structured Filters"]
        FUSION["Weighted Score Fusion"]
    end

    subgraph Interface["Agent Interface"]
        MCP["MCP Server<br/>Streamable HTTP"]
    end

    EM -->|"RawDocument"| EXT
    EXT -->|"KnowledgeUnit"| ENT
    ENT -->|"Entity"| CLU
    CLU -->|"EventCluster"| SQL
    ENT -->|"Entity Node"| NEO
    CLU -->|"INVOLVED_IN Edge"| NEO
    SQL --> FTS
    SQL --> LDB

    EID --> FUSION
    DENSE --> FUSION
    BM25 --> FUSION
    FUSION --> MCP
    NEO -->|"Graph Traversal"| MCP

    style Sources fill:#e1f5fe,stroke:#0288d1
    style ETL fill:#fff3e0,stroke:#ef6c00
    style Storage fill:#e8f5e9,stroke:#2e7d32
    style Retrieval fill:#fce4ec,stroke:#c62828
    style Interface fill:#f3e5f5,stroke:#6a1b9a
```

---

## Tech Stack

| Layer | Technology | Purpose |
| --- | --- | --- |
| **Agent Protocol** | MCP (Streamable HTTP) | AI Agent 标准化接入 |
| **LLM Extraction** | Anthropic Claude | 结构化知识抽取 |
| **Embedding** | OpenAI-compatible API | 语义向量化 |
| **Vector DB** | FAISS (IndexFlatIP) | Dense 向量索引 |
| **Full-text Search** | SQLite FTS5 + jieba | BM25 全文索引 |
| **Knowledge Graph** | Neo4j | 实体-事件关系图谱 |
| **Primary Store** | SQLite | 文档、知识单元、实体、事件簇存储 |
| **Runtime** | Python 3.13+, uv, Docker | 现代 Python 工具链 |

---

## Project Structure

```text
news/
├── collectors/                  # EastMoney news crawler
├── src/
│   ├── mcp_server.py            # MCP server entry point
│   ├── cli.py                   # CLI entry point (dev/debug)
│   ├── knowledge_base.py        # KnowledgeUnit Repository + FTS5
│   ├── entities.py              # Entity resolution + Repository
│   ├── event_merging.py         # EventCluster conservative merge
│   ├── knowledge_extractor.py   # LLM KnowledgeUnit extraction
│   ├── pipeline/                # Offline pipeline (run_continuous)
│   ├── admin/                   # FastAPI admin backend
│   ├── llm/                     # LLM client abstraction
│   ├── utils/                   # Shared utilities
│   ├── retrieval/               # Hybrid retrieval engine
│   │   ├── knowledge_search.py  #   Multi-path search orchestration
│   │   ├── vector_index.py      #   FAISS dense vector index
│   │   ├── embedding.py         #   OpenAI-compatible embedding
│   │   ├── scoring.py           #   Intent-aware scoring
│   │   └── indexing.py          #   Index building
│   ├── graph/                   # Neo4j connection + graph retrieval
│   ├── orchestration/           # Pipeline orchestrator
│   └── schemas/                 # StructuredQuery, IntentType
├── Dockerfile                   # Multi-stage build
├── docker-compose.yml           # App + Neo4j orchestration
└── pyproject.toml               # Dependencies
```

---

## 许可证

本仓库自有代码采用 [MIT 许可证](LICENSE)。第三方内容、行情样本、评测数据和来源文本的授权需另行核实，这些材料不随仓库自有代码按 MIT 授权。安全问题请按[安全报告流程](SECURITY.md)私下提交。
