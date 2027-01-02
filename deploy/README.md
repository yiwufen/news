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

## Verifying a News rollout and rollback

The deploy script verifies one healthy running container for each Compose service, Admin and MCP. Their Docker image IDs must match the requested local SHA-tagged images. The script persists an explicit `IMAGE_TAG` only after both pass. The News updater checks those same roles before reporting an already-selected pin as up to date. A missing verifier, failed inspection, wrong image or unhealthy role fails the check. Deployment and verification pass the environment file to Compose as dotenv data. Set deployment controls such as `REPO_DIR`, `ENV_FILE`, and `DATA_DIR` in the caller's environment or updater configuration. An explicit caller `IMAGE_TAG` is authoritative. Without one, both News services must resolve to the same tag through Compose. The deploy path keeps the selected dotenv directory as the data-root fallback when `KNOWLEDGE_DIR` is unset. The updater checks both the effective persisted tag and running roles before reporting an update. It requires two matching observations of both container IDs, image IDs, start times, and health. This is point-in-time evidence. A service can still change after the last observation. Validate authenticated Admin and MCP behavior separately when the change calls for it.

- Before a planned change, record the effective environment file, Compose project, actual running image IDs and registry digests, and the previous verified tag. Verify the previous images are available for rollback. Use the existing News-specific updater hold and confirm any active update has ended before working on the host.
- Compose would normally let an exported shell value override the selected dotenv file. For `ADMIN_TOKEN` and `JWT_SECRET`, deployment rejects conflicting duplicate values before pulling or recreating containers, including an exported blank over a nonblank file value. Use the selected file alone, supply the credential only in the caller, or make both sources agree. The check uses Compose's dotenv parser and reports no credential values.
- Pull and recreation failures emit stage-specific errors without raw Compose output, which can contain interpolated configuration. If pulling fails, deployment stops before recreation. If recreation or readiness fails, the previous tag stays in the environment file, but one or both service containers may already have changed. Inspect their actual images and health before deciding to retry or roll back. A failed same-tag check in the updater reports failure and leaves recovery to the operator.
- Each pin change appends a complete final assignment to a private staged copy. Compose validates the effective pin against both service images without a shell override. The script checks readiness and the selected path again just before the atomic rename that commits the pin. An unchanged symlink keeps pointing to its original target. A change detected before commit aborts. The script checks the effective selected pin and file identity again after commit. Ownership, mode and unrelated bytes are preserved. The explicit-pin deploy hands its process directly to the pin writer. The News updater cancels the supervised deployment group on timeout or when the updater CLI receives SIGTERM. A handled cancellation before the rename leaves the prior pin. Cancellation after the rename can leave the new pin in place even if the command fails. These are point-in-time checks. Keep the selected path and its targets stable throughout the deployment, and confirm the effective pin and running roles after an interruption.
- For an approved rollback, invoke the existing deploy command with the previously verified `IMAGE_TAG=sha-<commit>`. This path assumes the Admin and MCP images were verified against the intended rollback digests. Recheck both running image IDs and health, then confirm the persisted pin. If the pin cannot be written, reconcile it explicitly before resuming the updater.
- Ingestion and fetch are independently managed. They may use the shared pin the next time they launch. Record their actual images separately and coordinate any required restart through their existing owner and service controls. For ingestion, confirm ordinary processing advances after an approved restart. Release the updater hold only after the affected roles have passed their own checks.

Refs #43.
