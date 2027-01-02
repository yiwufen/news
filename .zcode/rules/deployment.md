# 本地开发与主机部署

项目规则由[共享规范](../../docs/SHARED_RULES.md)维护。本页提供 ZCode 执行入口。

- 本地用 uv 和独立示例配置，按[本地验证](../../docs/local-check.md)检查 MCP 工具发现、Admin 健康和登录。Compose 需要两个外部网络，默认无宿主机映射。
- 按[主机部署与回滚](../../deploy/README.md)操作。CI 发布镜像，NAT 后的主机主动拉取。只对专用部署检出运行脚本，更新会重置和清理工作树。先核实运行镜像与健康，再持久化显式指定的版本。失败后保持冻结，分别检查实际角色和配置。
- [更新器](../../deploy/updater/README.md)的同版本检查也要核对就绪状态。抓取、知识化由独立服务运行，另验镜像和[实际进度](../../docs/offline-pipeline-health.md)。
- [主机访问与数据真源](../../docs/SSH_TUNNEL.md)说明入口网络、Neo4j 诊断和快照约束。不要从历史设计复制主机信息或部署命令。

## 检索评估与快照

日常改动在本地使用[固定回归门禁](retrieval-code.md)。真实召回评估见[检索质量评估](../../docs/eval/README.md)。子集候选池会抬高 Recall，开发库或不同来源的 ID 不能代表当前生产数据。

仅在抽取 ID 规则变化、重建库或大批目标 KU 缺失等情况下评估是否重制基线。先排除代码回归。旧版 ID 迁移曾导致几乎全部目标失配，不能通过单改阈值解决。

1. 在隔离检出准备与目标语料同源、授权可用的快照。若需重新抽样，使用 `uv run python scripts/eval_generate.py --db .tmp/source.db --output .tmp/golden.json --rule-based --target 80 --seed 42 --top-k 20`，检查样本和标签。保留现有 golden 时直接使用对应版本。
2. 运行 `uv run python scripts/snapshot_eval_pair.py --source-db .tmp/source.db --golden .tmp/golden.json --fixture .tmp/fixture.db --baseline .tmp/baseline.json`，检查提取数量和缺失的 KU。将示例路径换成实际文件。
3. 用 `uv run python scripts/eval_run.py --fixture .tmp/fixture.db --golden .tmp/golden.json --baseline .tmp/baseline.json --init-baseline` 填写指标。审查数据公开范围后再将 golden、fixture 和 baseline 放入相应版本路径，复跑门禁。三项通过哈希关联，版本变更要同步规范和评估命令。

只能用镜像环境时，挂载隔离检出到 `/repo`，避免覆盖 `/app/.venv`。用 `--entrypoint /app/.venv/bin/python` 和容器内绝对路径执行脚本，避免跨 shell 展开 PATH。长任务在主机保存日志和退出状态，传输前后校验文件大小和摘要。
