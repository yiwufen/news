# deploy/updater/ — 个人主机通用拉取更新器

面向无公网 SSH 入口的个人主机（如 NAT 后的 WSL2），替代原有的 GitHub Actions → SSH 推式部署。

> News 只在专用部署检出启用。示例会重置并清理该检出。先按[主机部署与回滚](../README.md)统一目录、账号和 unit，只保留需要的应用。手动检查 News 用 `--app news --dry-run`。

## 工作原理

1. **CI 只负责构建与推送**：各项目仓库的 GitHub Actions 通过各自的发布检查后，将镜像推到 GHCR，不再 SSH 登录服务器。
2. **主机按清单定时拉取**：`host_updater.py`（零第三方依赖，仅用系统 Python 3 标准库）读取声明式配置 `updater-apps.json`，对每个已启用的应用：
   - **`semver-tag` 策略**（`fin-trace`）：`git fetch --tags` 扫描 `origin/main` 上最新的 `vX.Y.Z` tag → 通过 GHCR Registry v2 `HEAD` 探测确认该版本镜像已通过扫描并发布、解析精确 `sha256` digest → 若比 `.env` 中当前版本更新，先 `git pull --ff-only` 同步最新部署脚本，再调用 `bash scripts/deploy.sh --tag <tag> --digest <digest>`（完整保留配置快照、健康检查与自动回滚）。
   - **`branch-sha` 策略**（`news`）：`git fetch` 获取 `origin/master` 最新 SHA → 探测 `news-mcp` 与 `news-admin` 两个 `sha-<commit>` 镜像均已在 GHCR 就绪 → 同步仓库后调用 `IMAGE_TAG=sha-<commit> bash deploy.sh`。脚本先重建并验证两项服务，之后写入版本。更新器在部署后和同版本检查时都核对持久化版本与实际运行状态。
3. **安全保护**：
   - 文件锁（`flock`）：定时触发与人工手动触发互斥，不会并发冲突。
   - 未就绪跳过：CI 仍在构建或被 Trivy 安全扫描阻断的 tag/commit 在 GHCR 返回 404 时会自动跳过，不影响线上运行。
   - 语义版本默认不降级，分支策略跟随远端分支。`.deploy-hold` 冻结：在某仓库根目录创建 `.deploy-hold`（如 `touch ~/fin-trace/.deploy-hold`）即可在紧急回滚后暂时冻结该应用的自动升级，不影响其他应用。
   - 单应用隔离：单个应用失败不会中断清单中其他应用的更新。

## 安装（一次性）

```bash
# 1. 复制配置模板到主机持久化目录（不入 git，按实际用户名/路径修改）
mkdir -p /home/ywf/ops
cp /home/ywf/knowledge/repo/deploy/updater/apps.example.json /home/ywf/ops/updater-apps.json
# 若个人主机不是 ywf 用户，修改 updater-apps.json 中的路径，
# 以及 host-auto-updater.service 中的 User/Group 与脚本路径

# 2. 先 dry-run 验证配置与 GHCR 连通性
python3 /home/ywf/knowledge/repo/deploy/updater/host_updater.py \
  --config /home/ywf/ops/updater-apps.json \
  --dry-run

# 3. 安装并启用每日定时任务（默认每天 03:30 后随机延迟最多 10 分钟执行）
sudo cp /home/ywf/knowledge/repo/deploy/updater/host-auto-updater.service /etc/systemd/system/
sudo cp /home/ywf/knowledge/repo/deploy/updater/host-auto-updater.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now host-auto-updater.timer
```

> 如个人主机访问 GitHub / GHCR 需要本地代理，建议通过 `sudo systemctl edit host-auto-updater.service` 添加 `Environment="HTTPS_PROXY=..."`，不要直接修改仓库内 unit 文件。

## 日常运维

```bash
# 随时手动触发全量更新（不用等次日定时）
sudo systemctl start host-auto-updater.service

# 只手动检查/更新单个应用
python3 /home/ywf/knowledge/repo/deploy/updater/host_updater.py \
  --config /home/ywf/ops/updater-apps.json \
  --app fin-trace

# 查看定时计划与最近执行日志
systemctl list-timers host-auto-updater.timer
journalctl -u host-auto-updater.service -n 100 --no-pager

# 紧急回滚后临时冻结某个应用的自动更新（解除时 rm 即可）
touch /home/ywf/fin-trace/.deploy-hold
```

## 接入新服务

在 `/home/ywf/ops/updater-apps.json` 的 `apps` 数组中追加一项即可，无需改动更新器代码：

- 按语义化 tag 发布的项目：设置 `"strategy": "semver-tag"`，在 `deploy_cmd` 中使用 `{tag}` 与 `{digest}` 占位符。
- 按主分支 commit 发布的项目：设置 `"strategy": "branch-sha"`，在 `deploy_env` 或 `deploy_cmd` 中使用 `{tag}` / `{sha}` / `{digest}` 占位符。
