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
