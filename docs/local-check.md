# 从干净检出验证服务

以下示例使用本机的 8000 和 8001 端口。原生和 Compose 两套服务任选其一，切换前先停掉另一套。全程无需连接已有部署或调用付费 API。示例使用 Bash，Windows 原生也可将 Python 代码块分别保存到 `.tmp/` 下，用对应的 `uv run ... python 文件名` 执行。

## 准备隔离环境

在新检出的仓库根操作，先确认 `.env` 和 `data/` 不存在，终端未继承实际服务的环境变量。示例会保留模板说明，清空模型和图数据库的占位密钥，生成仅供本次使用的本地凭据，拒绝覆盖已有文件。

```bash
umask 077
uv sync --locked
mkdir -p .tmp
uv run python - <<'PY'
from pathlib import Path
import secrets
Path("data").mkdir(exist_ok=True)
template = Path(".env.example").read_text(encoding="utf-8")
with Path(".env").open("x", encoding="utf-8") as env:
    env.write(template.replace("your-api-key-here", "").replace("your-password-here", ""))
    for key in ("ADMIN_TOKEN", "JWT_SECRET", "MCP_API_KEY"):
        print(f"\n{key}={secrets.token_hex(32)}", file=env)
PY
```

## 原生服务

分别在两个终端的仓库根运行以下命令。显式加载环境文件，限制监听在本机回环地址。

```bash
uv run --env-file .env knowledge-cli serve --host 127.0.0.1 --port 8000
```

```bash
uv run --env-file .env uvicorn src.admin.app:create_app --factory --host 127.0.0.1 --port 8001
```

数据默认写入仓库的 `data/news.db`，指标和反馈使用同目录的独立库。自定义位置时应让 MCP 的 `--db` 和 Admin 的 `DB_PATH` 指向同一个可写文件，检查 `METRICS_DB_PATH`、`FEEDBACK_DB_PATH` 是否另有覆盖。

若需要前端，另装 Node.js 和 npm，在 `frontend/` 执行 `npm ci` 和 `npm run dev -- --host 127.0.0.1`。打开 Vite 输出的地址（通常为 `http://127.0.0.1:5173/admin/`），它将 `/api` 转发到 `localhost:8001`。若 localhost 优先解析为 IPv6，确保代理能访问 IPv4 后端。原生 FastAPI 默认只有 API，Admin 镜像另包含打包好的 SPA。

## 验证两个服务

将下面的 Python 代码保存为 `.tmp/check.py`，从第三个终端运行 `uv run --env-file .env python .tmp/check.py`。只访问本机，输出不含密码或 JWT。

```python
import asyncio, os
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

async def check():
    headers = {"Authorization": "Bearer " + os.environ["MCP_API_KEY"]}
    async with httpx.AsyncClient(headers=headers, trust_env=False) as client:
        url = "http://127.0.0.1:8000/mcp"
        async with streamable_http_client(url, http_client=client) as (rx, tx, _):
            async with ClientSession(rx, tx) as session:
                await session.initialize()
                print(sorted(t.name for t in (await session.list_tools()).tools))

    with httpx.Client(base_url="http://127.0.0.1:8001/api/v1/", trust_env=False) as api:
        print(api.get("health").raise_for_status().json())
        login = api.post("auth/login", json={
            "username": "admin", "password": os.environ["ADMIN_TOKEN"]
        }).raise_for_status()
        jwt = login.json()["access_token"]
        me = api.get("auth/me", headers={"Authorization": "Bearer " + jwt})
        print(login.status_code, me.status_code, me.raise_for_status().json()["role"])

asyncio.run(check())
```

在全新 SQLite、无 Neo4j 的原生环境实测如下。

```text
['expand_graph_detail', 'get_stock_history', 'get_stock_quotes', 'search_knowledge', 'search_stocks']
{'status': 'ok', 'db_connected': True, 'neo4j_connected': None, 'version': '0.1.0'}
200 200 admin
```

- MCP SDK 完成初始化和 `tools/list`。Admin 依次检查 `GET /api/v1/health`、初始账号登录与携带 JWT 的 `GET /api/v1/auth/me`。启用示例鉴权后，匿名请求 MCP 和 `auth/me` 均应返回 401。
- 先检查响应体。健康端点的 `status` 只反映 SQLite 连通性，未配置图密码时 `neo4j_connected` 为 null。启用图服务后应另查其值是否为 true。空库无法验证真实召回、数据看板或采集进度。
- 只在首个用户尚未创建时使用 `ADMIN_TOKEN` 初始化账号。复用已有库时应使用原账号登录，修改环境变量不会重置该密码。
- 结束时在每个服务终端按 Ctrl+C。确定只包含本次测试数据且不再需要后，可清理本检出新建的 `.env`、`data/`、`.tmp/check.py`，以及可重建的 `.venv/`、`.uv-cache/`。继续下节时保留示例配置和检查文件。

## 使用 Compose

需要 Docker Engine、Compose v2、可用的镜像源和依赖下载环境。仅在隔离且受信任的 Docker 主机试跑。[应用 Compose](../docker-compose.yml) 固定了容器名和两个外部网络名，`-p` 只能隔离项目资源的一部分。Admin 挂载 Docker socket，所获权限很高。勿复用已有服务的网络、数据或生产密钥。

1. 完成上面的环境准备，将[验证两个服务](#验证两个服务)的 Python 代码保存为 `.tmp/check.py`，供启动容器后运行。若已启动原生服务，先停止它们。以下脚本仅适用于刚生成的示例，将 Compose 配置与原生数据分离。

```bash
uv run python - <<'PY'
from pathlib import Path
import secrets
root = Path(".tmp/compose").resolve()
(root / "data").mkdir(parents=True, exist_ok=True)
config = Path(".env").read_text(encoding="utf-8")
config = config.replace("bolt://localhost:7687", "bolt://neo4j:7687")
config = config.replace("\nNEO4J_PASSWORD=\n", "\nNEO4J_PASSWORD=" + secrets.token_hex(24) + "\n")
with (root / ".env").open("x", encoding="utf-8") as env:
    env.write(config)
    print("\nIMAGE_TAG=local-check", file=env)
PY
export KNOWLEDGE_DIR="$PWD/.tmp/compose"
cat > "$KNOWLEDGE_DIR/loopback.yml" <<'YAML'
services:
  mcp:
    ports: ["127.0.0.1:8000:8000"]
  admin:
    ports: ["127.0.0.1:8001:8001"]
YAML
news_compose_local() {
  docker compose -p news-check --env-file "$KNOWLEDGE_DIR/.env" \
    -f docker-compose.yml -f "$KNOWLEDGE_DIR/loopback.yml" "$@"
}
news_compose_local config --quiet
news_compose_local config --images
news_compose_local config --networks
```

2. 应看到 `news-admin:local-check`、`news-mcp:local-check`、`neo4j:5-community` 与两个网络。只在本次专用环境创建尚不存在的网络。用相同终端继续。

```bash
docker network create knowledge-net
docker network create edge-net
news_compose_local build mcp admin
news_compose_local up -d --no-build --wait
news_compose_local ps
uv run --env-file "$KNOWLEDGE_DIR/.env" python .tmp/check.py
```

3. 在浏览器打开 `http://127.0.0.1:8001/admin/`，以 `admin` 和本次目录下的 `ADMIN_TOKEN` 登录。上面的覆盖文件只开放回环端口。正式部署不使用它。图谱数据留在 Compose 命名卷，SQLite 和本地索引位于 `$KNOWLEDGE_DIR/data`。已有 Neo4j 卷沿用首次初始化的密码。
4. 完成后用 `news_compose_local down` 停止并移除本次容器，保留数据。若确定丢弃本次测试图数据，改用 `news_compose_local down -v`。外部网络和绑定目录不会随之清除。只对本次新建且已无其他使用者的网络执行 `docker network rm knowledge-net edge-net`。确认无须保留后清理 `.tmp/compose/` 并执行 `unset KNOWLEDGE_DIR`。

`config` 检查可在无 daemon 时执行，不证明镜像能启动。三项容器都健康也不表示抓取与抽取已开始。下一步见[主机部署及离线任务验证](../deploy/README.md)。
