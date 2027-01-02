# 为 News 贡献

## 选题和分支

先查 [Issues](https://github.com/yiwufen/news/issues) 和 [Pull Requests](https://github.com/yiwufen/news/pulls)，有同类问题就在原条目补充脱敏信息。使用 [Issue 表单](https://github.com/yiwufen/news/issues/new/choose) 报告缺陷、建议功能或勘误文档。较大的功能、接口和数据迁移先在 Issue 中讨论影响范围和验收标准。发现安全问题请按 [安全报告流程](SECURITY.md) 私下提交。

| 标签 | 用途 |
| --- | --- |
| `bug` | 现有行为与预期不符 |
| `enhancement` | 增加或改善功能 |
| `documentation` | 文档错误、遗漏或示例更新 |

从最新的 `master` 创建主题分支。没有仓库写权限时，先 Fork 并将上游仓库添加为 `upstream`。

```bash
git remote add upstream https://github.com/yiwufen/news.git
git fetch upstream
git switch -c docs/short-topic upstream/master
```

如果克隆的是本仓库，把例子中的 `upstream` 换成 `origin`，并跳过添加远程。可以按内容使用 `fix/`、`feat/` 或 `docs/` 等分支名。把主题分支推到有写权限的远程仓库，然后向 `yiwufen/news:master` 提交 PR。

## 准备环境与验证

阅读[项目共享规范](docs/SHARED_RULES.md)，按[从干净检出验证服务](docs/local-check.md)准备隔离环境。使用 Python 3.13 和 uv。在 Linux 或 WSL 的独立 Linux 环境中，从仓库根目录运行基础检查。

```bash
uv sync --locked --dev
uv run pytest
uv run pyright .
```

修改 Admin 前端时，按 [Admin 镜像](Dockerfile.admin) 使用 Node.js 20 和 npm，从仓库根目录执行以下命令。涉及交互时，另按[本地验证步骤](docs/local-check.md#原生服务)启动前后端并走一遍改动的路径。

```bash
cd frontend
npm ci
npm run build
```

- 检索相关改动按[共享规范的检索质量回归](docs/SHARED_RULES.md#8-测试与验收)使用固定样本验证。
- 接口、配置、命令、数据契约或部署步骤变化时，在同一个 PR 更新相应的文档和示例。文档改动至少核对链接、示例命令和渲染。
- 记录实际运行的命令、环境与结果。检查失败或因环境限制未运行时，在 PR 中留下具体项目和原因。

## 维护检查

安装 [lychee](https://github.com/lycheeverse/lychee/releases)（CI 当前使用 0.24.2），从仓库根目录检查文档相对路径和标题锚点。命令在本地检查文件，外部网址会跳过。

```bash
lychee --offline --include-fragments --files-from .github/docs-link-inputs.txt
```

按输出中的源文件和目标修正路径或锚点，注意大小写。新增现行手册时，将其加入[检查清单](.github/docs-link-inputs.txt)。两项必需 CI 对纯文档 PR 同样运行。若镜像构建失败，在失败的 Docker 步骤查看对应依赖安装或前端编译错误；PR 构建仅验证镜像，发布条件见 [CI 工作流](.github/workflows/ci.yml)。

[Dependabot 配置](.github/dependabot.yml)每周检查根目录 uv、`frontend/` 的 npm 和 GitHub Actions。每个生态最多同时打开 3 个常规版本更新 PR，补丁和次版本各自分组，主版本按依赖单独提交。各类更新共享该生态的名额。优先处理安全修复，安全更新单独计数。

合并前核对变更范围、独立评审结论和两项必需 CI。补丁检查回归结果，次版本按影响范围验证功能，主版本还需逐项核对迁移说明和调用兼容性。涉及 Admin 组件时实测页面和交互，涉及 MCP 时验证工具发现与调用。基础镜像与 Compose 镜像标签由维护者核对上游发行说明，单独修改对应 Dockerfile 或 Compose 文件并验证两个镜像构建。

锁文件检查失败时先确认依赖声明是否有意变更。Python 在根目录运行 `uv lock`，单独更新包用 `uv lock --upgrade-package <包名>`。npm 在 `frontend/` 运行 `npm install --package-lock-only`，升级依赖时用 `npm install <包名>@<版本>`。核对清单及锁文件差异后重跑上述安装、构建和基础检查。Actions 的手动升级更新工作流中的 `uses` 引用。依赖升级与自动化配置分开提交。

## 提交和评审

用 PR 模板描述关联 Issue、影响范围及验证结果。会完整解决 Issue 时写 `Closes #编号`。仅作关联或仍有后续工作时写 `Refs #编号`。涉及上线或数据时补充回滚步骤和上线后的核查项，细节见[部署与回滚](deploy/README.md)。

用户可见的改动在 PR「改动与影响范围」中写明影响对象、行为变化及迁移步骤，并更新对应使用手册。按合并 PR 查变更记录，按 master [CI 运行摘要](https://github.com/yiwufen/news/actions/workflows/ci.yml)查发布的镜像标签和提交号。主机上线结果在完成[运行版本核验](deploy/README.md#核实运行版本)后单独记录。

`master` 的 ruleset 要求通过 PR 更新，合并时主题分支须包含目标分支的最新提交，并通过 `Lint & Test`、`Build & push images` 两项 CI 检查。合并前需要解决评审讨论。GitHub 当前要求的最低人工批准数为 0，由维护者判断是否合并。

在 PR 评审记录中分别写明人工和 Agent 的审查范围、结论、待处理项及处理状态。可附对应讨论、提交或检查链接。未进行的评审写明未进行。Agent 的评审记录供维护者核查，由维护者决定如何处理。

## 贡献授权与资料

本仓库自有代码采用 [MIT 许可证](LICENSE)。请仅提交有权按 MIT 许可提供的代码，并保留适用的版权声明和归属。第三方内容、行情样本、评测数据和来源文本的授权需另行核实，这些材料不随仓库自有代码按 MIT 授权。

公开 Issue、PR 和附件只提交脱敏内容。用最小示例代替真实凭据、个人信息、未公开数据和生产日志。
