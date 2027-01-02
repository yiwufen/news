# News 主机部署与回滚

先试跑服务请看[本地验证](../docs/local-check.md)。本手册用于维护拉取式部署。主机在 NAT 后，无公网 SSH 入口。以下 Bash 命令均在获授权的 Linux 主机执行。访问路径和数据来源见[访问手册](../docs/SSH_TUNNEL.md)。

## 发布前准备

1. 安装 Git、Bash、Python 3、Docker Engine 与 Compose v2，确认操作账号可使用 Docker。为 News 准备**专用、可丢弃的 master 检出**，不要将开发目录交给部署脚本。[更新器示例](updater/apps.example.json) 中 News 设置了 `reset_hard_before_deploy=true`，同步时会重置到远端分支并清理未跟踪文件。即使绕开更新器，[deploy.sh](../deploy.sh) 也会执行 `git reset --hard HEAD` 和 `git clean -fd`，再快进拉取 master。
2. 配置和数据放在检出之外。下例按更新器模板的目录布局，实际路径由主机维护者配置。应用 unit 和脚本默认路径与更新器示例不同。逐项对齐 `WorkingDirectory`、`ExecStart`、`ExecReload`、`ExecStop`、执行账号、Compose 项目名及更新器的 `repo_dir`、`env_file`、`deploy_env`，确保同一套服务和卷。

```bash
export KNOWLEDGE_DIR="$HOME/knowledge"
export REPO_DIR="$KNOWLEDGE_DIR/repo"
export ENV_FILE="$KNOWLEDGE_DIR/.env"
export DATA_DIR="$KNOWLEDGE_DIR/data"
cd "$REPO_DIR"
mkdir -p "$DATA_DIR"
umask 077
test -e "$ENV_FILE" || cp .env.example "$ENV_FILE"
```

3. 按[配置表](../README.md#自行部署)替换占位值。Compose 内图地址用 `bolt://neo4j:7687`。在选定的 `.env` 中也写入实际的 `KNOWLEDGE_DIR` 绝对路径，便于独立启动的 unit 解析挂载。Compose 使用 `--env-file` 做变量替换，服务另从 `KNOWLEDGE_DIR` 下的 **.env** 读取配置并挂载同目录的 `data/`。未设该变量时依次取 `NEWS_DEPLOY_ENV_DIR` 和 [Compose 默认目录](../docker-compose.yml)。部署脚本把前者设为 `ENV_FILE` 所在目录。单独修改 `DATA_DIR` 只影响建目录步骤。
4. 先排除调用进程中的同名配置覆盖。调用环境和文件若同时提供不同的 `ADMIN_TOKEN` 或 `JWT_SECRET`（含空串冲突），脚本在拉取前拒绝部署。用 Compose 解析 dotenv，不要 `source` 该文件。不要公开完整 `config`、环境、日志或令牌。
5. 确认两个外部网络都存在，缺哪个才创建哪个。检查 GHCR 两个包的读取权限。私有包需部署账号登录，更新器探测还需确认其自身具备读取条件。拉取超时检查 Docker daemon 网络与代理。

```bash
docker network inspect knowledge-net >/dev/null || docker network create knowledge-net
docker network inspect edge-net >/dev/null || docker network create edge-net
docker compose --env-file "$ENV_FILE" config --quiet
docker compose --env-file "$ENV_FILE" config --images
```

## 更新方式

[CI](../.github/workflows/ci.yml) 对 PR 运行类型检查、测试与构建。master push 或在 master 手动触发的发布构建会向 GHCR 推送 `yiwufen/news-mcp`、`yiwufen/news-admin` 的 `sha-<完整提交号>` 和浮动 `master` 标签。**CI 成功只证明该次构建通过，在主机验收后才能确认上线。**

- 日常使用[通用更新器](updater/README.md)，定时器默认在主机本地 03:30 后随机延迟最多 10 分钟。只维护 News 时禁用示例中的其他应用。先用下面的命令预检，确认后去掉 `--dry-run` 手动触发。目标是 `origin/master` 最新 SHA。任一镜像缺失会跳过更新。已选同版本时也会检查持久化配置和实际容器，检查失败需人工处理。
- 人工指定发布或回滚时，先记录上一个已验证的完整标签、镜像 ID、仓库 digest、Compose 项目与配置路径，确认两个旧镜像仍可获取。冻结 News 自动更新并确认在途任务已经结束。更新器默认检查 `$REPO_DIR/.deploy-hold`，若另设 `hold_file` 按实际配置执行。直接执行脚本不受更新器文件锁和冻结标记保护。

```bash
python3 deploy/updater/host_updater.py --config "$HOME/ops/updater-apps.json" --app news --dry-run
systemctl status host-auto-updater.service
journalctl -u host-auto-updater.service -n 60 --no-pager
```

下例仅用于人工操作。在上述目录和环境变量下，先将 `RELEASE_SHA` 设置为目标版本的完整提交号，确认其两份镜像与预期 digest 一致。

```bash
touch "$REPO_DIR/.deploy-hold"
# 确认没有在途更新后继续
tag="sha-${RELEASE_SHA:?请指定已验证的完整提交号}"
IMAGE_TAG="$tag" bash "$REPO_DIR/deploy.sh"
```

## 核实运行版本

1. 显式传入的 `IMAGE_TAG` 优先。未显式指定时，通过 Compose 解析两项服务，要求标签一致，未配置时默认 `master`。脚本同步检出，重试拉取目标镜像，再执行 `up -d --no-build mcp admin`。
2. [就绪检查](verify-release.sh) 要求两个角色各有且仅有一个非一次性容器，状态为 running、Docker 健康为 healthy、运行镜像 ID 与本地目标标签的镜像 ID 一致。连续两次观察的容器 ID、镜像 ID 和启动时间必须稳定。部署最多尝试 24 轮，轮间等待 5 秒。
3. 两个角色就绪后，只有显式指定标签的部署才交给[版本写入器](persist-release-pin.py)。它在私有临时副本末尾按需追加最终赋值，去掉 shell 标签覆盖后校验两项镜像，重查就绪状态和原文件身份，再原子替换并复验。保留原权限、属主、无关内容和稳定的符号链接。部署期间不要切换文件或链接目标。
4. 更新器在脚本成功后再次调用 `--persisted`。人工验收也应执行下列检查。检查器会在运行态验证前后核对有效配置。Docker 探针主要测监听端口，仍需从授权入口验证 MCP 初始化与工具发现、Admin 登录与实际业务。

```bash
bash deploy/verify-release.sh --persisted "$tag" "$REPO_DIR" "$ENV_FILE"
docker inspect -f '{{.Name}} {{.Image}} {{.State.Status}} {{.State.Health.Status}}' knowledge-mcp knowledge-admin
docker image inspect -f '{{.Id}} {{json .RepoDigests}}' \
  "ghcr.io/yiwufen/news-mcp:$tag" "ghcr.io/yiwufen/news-admin:$tag"
```

## 失败恢复与回滚

| 失败位置 | 应对 |
| --- | --- |
| 配置预检、拉取 | 拉取失败会在重建前停止。检查凭据来源、镜像是否齐备及 daemon 网络 |
| 重建、就绪验证 | 旧标签保留，正在运行的一个或两个角色可能已变化。检查各自的镜像 ID、健康状态和近期日志 |
| 写入中断、超时、同标签核验失败 | 原子替换前中断保留旧标签，替换后报错可能已经写入新标签。用 `--persisted` 和实际容器交叉核对，不凭退出码猜测。排查目录写权限、链接变化及配置覆盖 |

没有自动回滚。需要回退时保持冻结，按上面的人工命令把 `RELEASE_SHA` 换成之前验证过的提交号，重新部署并复验。此操作回退应用镜像，部署检出仍同步 master，不恢复数据库和卷。先确认数据格式兼容性。若配置和运行态仍不一致，修复原因后显式重试，勿提前解除冻结。

## 离线任务单独验收

[抓取](knowledge-fetch.service)与[知识化](knowledge-ingestion.service)分别使用 `docker compose run --rm mcp` 启动 `_run_fetch` 和 `_run_offline` 常驻循环，由 systemd 保活。前者访问外部来源，后者可能产生模型费用和图谱写入。按需安装适配本机路径的 unit，执行 `daemon-reload` 并启用相应服务。常驻处理无需另启 [ingestion timer](knowledge-ingestion.timer)。[应用栈 unit](knowledge-mcp.service) 管理 Compose 启停，不能代替发布校验。unit 变更需人工安装。

```bash
systemctl status knowledge-fetch.service knowledge-ingestion.service
journalctl -u knowledge-fetch.service -u knowledge-ingestion.service -n 60 --no-pager
docker ps --filter label=com.docker.compose.oneoff=True --format '{{.ID}} {{.Image}} {{.Command}}'
```

- 用 `docker inspect -f '{{.Name}} {{.Image}} {{json .Config.Cmd}}' 容器ID` 对照实际任务与 MCP 目标镜像 ID。已运行的任务不会因写入标签自动切换，新启动时才读取配置。需要切换时由维护者协调重启相应 unit，重查镜像。
- 分别核对抓取日志和新文档入库、知识化心跳和成功处理数。有待处理任务时确认积压下降。共享日志新鲜、容器存活均不能证明两条链路各自有进展。通过 Admin 的 `/api/v1/pipeline/status` 排查熔断与停滞，见[离线健康诊断](../docs/offline-pipeline-health.md)。
- 记录目标版本、实际验证时间、两个在线角色及相关离线任务结果。所有受影响项通过且允许恢复自动升级时，才移除本次创建的冻结标记。回滚后仍需保持旧版本时继续冻结。
