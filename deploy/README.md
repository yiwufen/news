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

### Migrating without downtime for old images

Existing deployments can keep every legacy name. New images read the first nonblank value in each row, preferring the left column. Conflicting nonblank credentials, URLs or embedding/reranking models produce a warning with the variable names only. The existing offline model and token settings still override the global defaults intentionally.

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

Migrate one complete role at a time. Keep old and new values equal while older images or long-running workers remain in use. Verify the endpoint, key and model belong together before switching providers. Each role needs its own explicit credential even when sharing a vendor. Renaming variables alone leaves vectors unchanged. A different embedding space requires a matching index rebuild with `knowledge-cli index-vectors --rebuild`. Roll back by restoring legacy names and the previous image and matching index. Older images ignore the additive health table.

### Selecting the deployment file

The default remains `/home/deployer/knowledge/.env`. The app Compose file uses `ENV_FILE` for both MCP and Admin, falling back to `$KNOWLEDGE_DIR/.env`. The same MCP service supplies the one-off ingestion and fetch containers. `deploy.sh` exports the absolute selected path and passes it to Compose interpolation. Admin reads `ADMIN_TOKEN` and `JWT_SECRET` directly from that service file. Put them there if previously supplied only by the launching shell. Empty shell interpolation can no longer erase them.

For a custom file, set the same absolute `ENV_FILE` in all three systemd units via their environment or drop-ins. Set `KNOWLEDGE_DIR` in the file to the host directory containing `data/` for non-default mounts. Updated unit templates require manual installation. Direct Compose commands need **both** the exported variable for service injection and `--env-file` for interpolation. Keep deployment files outside the Git checkout and use syntax compatible with both Bash and Compose.

```sh
export ENV_FILE=/absolute/path/to/staging.env
docker compose --env-file "$ENV_FILE" config --quiet
```

### Responding to a stalled ingestion worker

Open **Admin → Dashboard** or **Processing**. Both poll the authenticated `GET /api/v1/pipeline/status` every minute. The existing `offline.running` describes the process. Check `offline.state`, `severity` and `alerts` for processing health. For example, a running worker with `state=tripped`, five failures and `last_reason=embedding:auth_401` has stopped processing.

* For 401/403, verify the affected role's endpoint, key and access. For 429, check quota and rate limits. The last observation and its UTC timestamp come from real worker calls. A later successful call updates that role. An unobserved role is unknown. Polling never calls a provider or sends notifications.
* After repairing a tripped dependency, have an authorized operator restart **knowledge-ingestion** with the correct image and configuration. Verify a new heartbeat, advancing success time and declining backlog. A successful probe or Admin document rerun cannot reset the worker. A restart starts a new observation window and does not by itself confirm recovery.
* For stale or unknown data, check the worker, shared database mount, permissions and version. The continuous `_run_offline` loop is the sole publisher. One transactional row in `offline_pipeline_health` holds up to 12 completed runs plus a heartbeat at run boundaries, status changes and document boundaries about every 30 seconds. A newer worker supersedes older writes. A failed write creates an empty `<db>.offline-unavailable` marker until a successful write. If storage cannot accept either write, rely on heartbeat expiry. Long individual calls can also trigger expiry. Older workers without telemetry display unknown.
* Backlog covers all articles eligible for default incremental processing, independent of a manual time slice. It includes never-attempted, failed, pending and partial articles. Only matching `success` rows leave the queue, including zero-unit documents. `oldest_pending_age` measures seconds since ingestion. `last_success_at` comes from the latest matching success in the current log. SQLite timestamps are UTC. Document aggregates are cached for up to a minute. `units_per_run` averages saved units over the displayed window, including halted cycles. Unknown measurements are null.
* Default alerts flag a heartbeat older than 1,800 seconds (`PIPELINE_STALE_SECONDS`), pending work at least six hours old without a success for six hours (`PIPELINE_STALL_HOURS`), three consecutive backlog increases, and three consecutive enhancement failures (`PIPELINE_FAIL_FAST_THRESHOLD`). These positive integer settings affect Admin only. The worker still trips at five. Empty queues never trigger a no-progress alert.

No cost-free, model-specific credential and quota probe is established for these compatible APIs. Immediate rotation verification remains a follow-up. Require a documented safe vendor operation, explicit admin authorization, bounded timeout and rate limiting, sanitized results and no ingestion or breaker changes.
