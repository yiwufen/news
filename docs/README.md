# 文档导航

第一次使用请从[项目首页](../README.md)选择接入方式。查当前端口、命令和发布状态时优先核对对应版本的代码与配置。历史文档中的主机、指标和计划仅代表记录当时。

## 现行规范与开发

| 任务 | 入口 |
| --- | --- |
| 从干净检出启动和验证 | [原生 API、工具发现、Admin 登录和 Compose](local-check.md) |
| 查数据契约、图谱约束、开发规则及检索门禁 | [项目共享规范](SHARED_RULES.md) |
| 使用开发助手 | [Codex](../AGENTS.md) · [ZCode](../ZCODE.md) · [ZCode 专题规则](../.zcode/rules/) |
| 核对接口与配置 | [MCP 工具](../src/mcp_server.py) · [CLI](../src/cli.py) · [Admin](../src/admin/app.py) · [环境模板](../.env.example) · [图谱契约](../contracts/v1/kg-contract.json) |
| 验证检索质量 | [本地固定样本回归](../.zcode/rules/retrieval-code.md) · [快照更新](../.zcode/rules/deployment.md#检索评估与快照) · [带评审模型的检索评估](eval/README.md) |

## 运维手册

- [主机部署与回滚](../deploy/README.md)涵盖目录、镜像、运行态、版本写入、失败恢复和离线任务验收。
- [主机更新器](../deploy/updater/README.md)说明定时、单应用预检与冻结。对照 [CI](../.github/workflows/ci.yml)、[应用 Compose](../docker-compose.yml) 与[入口 Compose](../deploy/infra/docker-compose.yml)。
- [访问与数据真源](SSH_TUNNEL.md)说明受控访问、图数据库检查与快照边界。
- [离线健康诊断](offline-pipeline-health.md)用于排查进程仍在运行但处理停滞的问题。

## 历史设计与评估记录

下列材料保留问题背景和当时的方案。实施情况按对应代码和测试复核，运行命令以现行手册为准。

| 主题 | 资料 |
| --- | --- |
| 架构演进 | [阶段状态](STATUS_OVERVIEW.md) · [路线图](architecture-roadmap.md) · [改进记录](improvement_narrative.md) · [并发设计](phase-1-concurrency-design.md) · [图谱边设计](graph_edge_design.md) |
| 实体与证据 | [抽取质量](design-issues/entity-extraction-quality-report.md) · [解析分析](design-issues/entity-resolution-analysis.md) · [实施方案](design-issues/entity-resolution-impl-plan.md) · [合并后续](design-issues/entity-merge-followup.md) |
| 检索与行情 | [准确性分析](design-issues/retrieval-accuracy-analysis.md) · [数据源复盘](design-issues/local-vs-prod-data-source.md) · [行情工具](design-issues/marketdata-mcp-design.md) · [美股可行性](design-issues/us-marketdata-feasibility.md) |
| 评估与用户测试 | [评估报告](eval/REPORT_SUMMARY.md) · [校准报告](eval/calibration/REPORT.md) · [用户测试归档](user-testing/) · [仍可追查的问题线索](user-testing/findings.md) |
