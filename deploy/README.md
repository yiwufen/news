# deploy/ — 主机 systemd 单元、入口层与通用拉取更新器

部署在个人主机（默认 `deployer` 用户，`/home/deployer/knowledge/`）上的运维配置：

| 文件 / 目录 | 用途 |
|-------------|------|
| `knowledge-mcp.service` | oneshot 拉起应用栈（MCP 服务 + Admin + Neo4j）；入口层在独立 infra compose（`deploy/infra/`），不由本单元管理 |
| `knowledge-ingestion.service` | 常驻离线知识化循环（`src.cli _run_offline`），`Restart=always` 保活 |
| `knowledge-ingestion.timer` | 每 4 小时定时触发 ingestion（随机化延迟防惊群） |
| `knowledge-fetch.service` | 常驻 EastMoney 抓取循环（`src.cli _run_fetch`），`Restart=always` 保证 one-shot 容器在主机重启后自动恢复 |
| `updater/` | 轻量通用拉取更新器（`host_updater.py` + `apps.example.json` + `host-auto-updater.{service,timer}`），每日 03:30 统一检查并拉取更新 `fin-trace` 与 `news`，见 `deploy/updater/README.md` |

首次安装命令见各 unit 文件头部的 `# Install:` 注释（需 `sudo cp` 到 `/etc/systemd/system/` 后 `daemon-reload + enable --now`）。

## 与 CI 的关系

CI（`.github/workflows/ci.yml`）只负责测试、镜像构建与推送 GHCR（`ghcr.io/yiwufen/news-mcp` / `news-admin`，`sha-<commit>` + `master` 双 tag），**不再通过 SSH 推部署**；PR 只跑测试与镜像构建验证，不推送。

生产主机位于 NAT 后无公网 SSH 入口，日常更新由 `deploy/updater/host-auto-updater.timer` 每日自动拉取（也可随时手动运行 `host_updater.py` 或 `deploy.sh` 立即生效）。**systemd unit 变更刻意不自动化**：修改 unit 需要 root 权限，须人工在主机上执行 `sudo systemctl` 操作。

部署工作流全貌见 `.zcode/rules/deployment.md`；远程访问方式与数据真源约定见 `docs/SSH_TUNNEL.md`。

## Provider configuration and offline pipeline health

### Provider migration

Existing provider names remain supported. Configure a key and base URL as a pair for each role. A complete preferred pair wins over a legacy pair, with conflicts logged by variable name only. Changing just one side of a legacy custom pair fails before sending a request. A duplicate key or the same endpoint with a trailing slash is safe during migration. Model names remain independent overrides. Blank and whitespace-only fields are ignored, including offline model and token overrides.

| Preferred name | Legacy name or global default | Role |
|---|---|---|
| `OFFLINE_LLM_API_KEY` | `ANTHROPIC_API_KEY` | Extraction, descriptions and aliases |
| `OFFLINE_LLM_BASE_URL` | `ANTHROPIC_API_BASE_URL` | Anthropic-compatible messages |
| `OFFLINE_LLM_MODEL` | `ANTHROPIC_MODEL` | Existing scene override |
| `OFFLINE_LLM_MAX_TOKENS` | `ANTHROPIC_MAX_TOKENS` | Existing scene override |
| `EMBEDDING_API_KEY` | `OPENAI_EMBEDDING_API_KEY` | Embeddings only |
| `EMBEDDING_BASE_URL` | `OPENAI_EMBEDDING_BASE_URL` | OpenAI-compatible embeddings |
| `EMBEDDING_MODEL` | `OPENAI_EMBEDDING_MODEL` | Vector model |
| `RERANK_API_KEY` | `SILICONFLOW_API_KEY` | Reranking only |
| `RERANK_BASE_URL` | `SILICONFLOW_BASE_URL` | SiliconFlow-compatible reranking |
| `RERANK_MODEL` | `SILICONFLOW_RERANK_MODEL` | Reranking model |

Keep both sets equal during a rolling upgrade. Keys never fall back across roles. Set the embedding URL explicitly. The LLM SDK and reranker retain their respective defaults of `https://api.anthropic.com` and `https://api.siliconflow.cn/v1`. Changing a model does not change the endpoint.

### Vector index compatibility

New manifests identify the embedding endpoint and model using a fingerprint that excludes the API key. A variable rename or key rotation with the same endpoint and model preserves the space. A different endpoint or model blocks both appends and queries against a known incompatible space even at the same dimension. Vector dimensions are checked against FAISS. These checks cannot identify a provider silently replacing a model behind the same name, endpoint and dimension.

**Upgrade gate for existing indexes.** An older manifest or two-file index without identity remains readable with a warning and a dimension check. Its space is unverified. Appends are blocked until an operator verifies the intended provider and explicitly rebuilds with `knowledge-cli index-vectors --rebuild`. Plan this before resuming vector writes. Never change models while relying on unverified legacy reads. The worker continues saving documents and exposes index failures separately in Admin. No automatic rebuild occurs. For rollback, restore legacy variables, the previous image and its matching index. Older images ignore the additive health table.

### Selecting the deployment file

The default is `/home/deployer/knowledge/.env`. Configure the same absolute `ENV_FILE` in deploy.sh's environment and all three systemd units. Install the updated unit templates manually when adopting the shared launcher. Both deploy.sh and systemd call `bash deploy/compose.sh`, which passes this file to Compose for interpolation and to both services through `env_file`. MCP, Admin, ingestion and fetch mount the same `data/` directory. Its parent defaults to the selected file's directory. Set `KNOWLEDGE_DIR` in that file for a different location, and avoid conflicting shell definitions. Keep deployment files outside the checkout and use syntax compatible with Bash and Compose.

A nonblank shell `ADMIN_TOKEN` or `JWT_SECRET` overrides only the corresponding Admin service value. The launcher ignores empty and whitespace-only shell overrides. The existing shared file still supplies its own values to services using it. Run the launcher from the repository root. For direct Compose use, export both `ENV_FILE` and `KNOWLEDGE_DIR`, and pass `--env-file "$ENV_FILE"`. Avoid printing the resolved environment.

```sh
export ENV_FILE=/absolute/path/to/staging.env
bash deploy/compose.sh config --quiet
```

### Responding to a stalled ingestion worker

Open **Admin → Dashboard** or **Processing**. Both poll the authenticated `GET /api/v1/pipeline/status` every minute. The existing `offline.running` describes the process. Check `offline.state`, `severity` and `alerts` for processing health. For example, a running worker with `state=tripped`, five failures and `last_reason=embedding:auth_401` has stopped processing.

* For 401/403, verify the affected role's endpoint, key and access. For 429, check quota and rate limits. The last observation and its UTC timestamp come from real worker calls. A later successful call updates that role. An unobserved role is unknown. Polling never calls a provider or sends notifications.
* After repairing a tripped dependency, have an authorized operator restart **knowledge-ingestion** with the correct image and configuration. Verify a new heartbeat, advancing success time and declining backlog. A successful probe or Admin document rerun cannot reset the worker. A restart starts a new observation window and does not by itself confirm recovery.
* `malformed` indicates a bad embedding response, including missing, duplicate or invalid indices, bad cardinality, dimensions or non-finite values. The worker counts failed entity enhancements toward the same breaker as authentication failures. Historical processing errors are reduced to known stage and category labels on read.
* Docker inspection uses the current container's start time. An unavailable inspection displays unknown. An older unversioned or invalid heartbeat also displays unknown until the upgraded worker publishes a valid version 1 snapshot.
* For stale or unknown data, check the worker, shared database mount, permissions and version. The continuous `_run_offline` loop is the sole publisher. One transactional row in `offline_pipeline_health` holds up to 12 completed runs plus a heartbeat at run boundaries, status changes and document boundaries about every 30 seconds. A newer worker supersedes older writes. A failed write creates an empty `<db>.offline-unavailable` marker until a successful write. If storage cannot accept either write, rely on heartbeat expiry. Long individual calls can also trigger expiry. Older workers without telemetry display unknown.
* Backlog covers all articles eligible for default incremental processing, independent of a manual time slice. It includes never-attempted, failed, pending and partial articles. Only matching `success` rows leave the queue, including zero-unit documents. `oldest_pending_age` measures seconds since ingestion. `last_success_at` comes from the latest matching success in the current log. SQLite timestamps are UTC. Document aggregates are cached for up to a minute with schema checks on every poll. Missing or invalid ingestion times make the oldest pending age unknown. `units_per_run` averages saved units over the displayed window, including halted cycles. Unknown measurements are null.
* A heartbeat older than 1,800 seconds (`PIPELINE_STALE_SECONDS`) triggers a warning. Critical alerts flag three consecutive increases in backlog, three consecutive enhancement failures (`PIPELINE_FAIL_FAST_THRESHOLD`), an index failure or a pending queue with no success in six hours (`PIPELINE_STALL_HOURS`). If no success has ever been recorded, use the age of the oldest pending article. An empty queue does not trigger a stall. The positive integer settings affect Admin only. The worker still trips at five.

### Open follow-up for issue #39 — immediate rotation verification

Only passive observations are implemented. A tripped worker cannot validate a rotated key. No safe cost-free model-specific credential and quota check has been established for the supported compatible providers.

Proposed acceptance criteria for a future probe:

1. An authenticated administrator explicitly selects one configured role (`llm` or `embedding`) and confirms one request. Accept no caller-provided URLs, keys or prompts. Use the same configured role, endpoint and model as the worker and verify that both processes use the same configuration revision.
2. Enable only provider adapters with a documented non-billable capability that proves model access. A model listing alone cannot prove usable quota. Return `unsupported` for unavailable checks and `unknown` for unverified capabilities.
3. Allow one attempt per role per minute across Admin workers. Enforce a five-second wall-clock deadline, no retries and no redirects. Return only the role, UTC observation time and a bounded status such as `ok`, `auth_401`, `auth_403`, `quota_429`, `timeout`, `upstream`, `unsupported` or `unknown`.
4. Test authorization, redaction, timeout, throttling and isolation using mocked transports. Polling must never trigger a probe. Probe results cannot mutate the breaker, ingest documents, replace passive evidence, restart a service or send notifications.
