# 主机访问和数据真源

保留此文件名供旧链接使用。当前部署位于 NAT 后，日常发布由主机主动拉取，操作在主机本地或已获授权的私有管理通道中进行。旧云主机已退役。无需在公网开放 SSH、Bolt 或应用端口。

## 服务访问

| 从哪里访问 | 地址和条件 |
| --- | --- |
| Agent 或运维浏览器 | 使用实例维护者提供的 HTTPS 域名。MCP 为 `/mcp`，Admin 为 `/admin/`，凭据见[接入说明](../README.md#连接现有服务) |
| 共享入口网络 `edge-net` | `http://knowledge-mcp:8000/mcp`、`http://knowledge-admin:8001/api/v1/health`。同网络访问仍需遵循各接口鉴权 |
| 独立入口项目 | [Cloudflared 和 Caddy](../deploy/infra/docker-compose.yml) 只加入 `edge-net`，隧道回源 `edge-caddy:80`。按实际域名配置[路由](../deploy/infra/Caddyfile)。`/health` 重写到 Admin 健康接口，不能验证 MCP |
| 内部网络 `knowledge-net` | 应用用 `bolt://neo4j:7687` 访问图数据库。Neo4j 只加入此网，默认不映射宿主机端口 |

入口项目独立于应用发布。只改 Caddyfile 后在入口项目目录核实配置并重启 `edge-caddy`。变更 Compose 或隧道凭据后，用该项目自己的环境文件重新执行 `docker compose up -d`。普通容器 restart 不会重新读取环境文件。

## Neo4j 诊断

优先在主机执行 `docker exec -it knowledge-neo4j cypher-shell -u neo4j`，交互输入密码，先检查 `RETURN 1;` 和 `MATCH (n) RETURN labels(n), count(n);`。不要将密码放入命令、截图或工单。

仅当已有获批准的内网 SSH 别名，且管理主机可路由到容器地址时，才可临时转发。先在主机查当前地址，容器重建后重新查。

```bash
docker inspect -f '{{(index .NetworkSettings.Networks "knowledge-net").IPAddress}}' knowledge-neo4j
```

在客户端设置 `MGMT_HOST` 为该别名、`GRAPH_IP` 为上一步结果，执行以下命令。打开 `http://127.0.0.1:17474`，连接 `bolt://127.0.0.1:17687`。用完按 Ctrl+C 关闭。

```bash
ssh -N -o ExitOnForwardFailure=yes \
  -L "127.0.0.1:17474:${GRAPH_IP}:7474" \
  -L "127.0.0.1:17687:${GRAPH_IP}:7687" "$MGMT_HOST"
```

## 数据真源与自检

1. 先按[运行版本核验](../deploy/README.md#核实运行版本)记录版本、挂载、观测时间和数据更新时间。主库为该实例 `/app/data/news.db`（宿主机 `KNOWLEDGE_DIR/data/`），图数据来自同一实例的 Neo4j 命名卷。指标库、反馈库与 FAISS 索引另行保存。
2. 核对实体 ID、事件簇、边覆盖率、召回以及离线进度时使用**同一环境、同一批次**的数据。不同建库过程的 ID 可能完全不同。空召回时先排除[数据源用错](design-issues/local-vs-prod-data-source.md)、卷挂错或图同步停滞。
3. 独立复现优先用仓库 fixture。确需真实数据时先确认授权与脱敏范围，在源环境用 SQLite 一致性备份机制生成快照，记录时间、来源和校验值。禁止直接复制正在写入的 WAL 主库单文件，也不要覆盖开发库或上传原始快照。图库需单独备份，记录两侧时间差。
4. 图库为空时先检查连接、卷和同步日志。增量处理可能不覆盖存量。确需重建时先备份，在隔离副本验证[同步实现](../src/knowledge_graph_sync.py)与数据规模，审批后再操作，并按同源 ID 抽查图节点与证据。
