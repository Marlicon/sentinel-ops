# SentinelOps

面向政企服务运营的异常诊断 Agent 服务与 Vue 控制台。指标出现异常时，它围绕“为什么、依据是什么、上次类似问题怎么处理有效”组织证据、给出归因和带引用的结论，再生成人工审批的整改草案；审批结果和经验卡进入经验库，供后续诊断参考。

配套仓库：[Enterprise Ops Platform](https://github.com/Marlicon/enterprise-ops-platform)，提供业务数据、指标查询和身份接口。SentinelOps 的 `lite` 模式只读本地数据包，可以单独运行；`full` 模式连项目一的 API 和登录。

仓库内指标、合同、工单、订单、outcomes 与评测题均为合成数据。

## 功能

- **对话式运营 Agent**：四类任务路由（knowledge / query / diagnose / compose）、工具调用、证据引用、归因草案、人工审批（HITL）与整改写回；支持 SSE 流式输出、刷新恢复、停止/取消、会话搜索/分页/重命名/软删除、步骤详情与用量展示。
- **证据与 RAG**：v2 卡片与证据语料、BM25 + 向量混合检索、证据原文回查、按指标做证据类型路由、引用门禁。
- **Text2SQL**：`query_database` 面向 `full + project_one + OPS_ADMIN`；包含 catalog/schema linking、sqlglot 预检、项目一受限只读 `sql-query` 调用和 SQL 工件卡，附带 40 题评测集。
- **经验回流**：从历史处置 outcomes 确定性生成和刷新 15 张机制经验卡；`/experience` 支持草稿审核、编辑、发布、停用、回滚，带版本、内容哈希和使用记录；增量刷新生成草稿后由管理员发布。
- **报告与合同**：月度/单异常报告快照、证据覆盖门禁、Markdown/DOCX 导出；合同上传解析、OCR、条款定位、人工校对、版本与赔付计算。
- **治理与安全**：会话认证、四角色 RBAC、CSRF、Prompt 注入检测、流控与并发锁、不可逆操作审批；MCP 只读工具面支持 stdio 和 Streamable HTTP。

## 架构

```mermaid
flowchart LR
  U["浏览器 · Vue 3 + TypeScript"] -->|"REST / SSE"| A

  subgraph APP["FastAPI · backend/app"]
    direction TB
    A["API 入口<br/>会话 · CSRF · RBAC · 租户范围"]
    A --> R["任务路由<br/>knowledge / query / diagnose / compose"]
    R --> AG["Agent 运行时<br/>LangGraph · tool loop · HITL interrupt"]
    AG --> T["工具层<br/>指标 · 检索 · 证据回查 · 合同 · SQL · 报告 · 经验"]
    T --> GOV["领域与治理<br/>经验库 · 整改台账 · 报告 · 知识版本"]
    AG -->|"进入审批"| H["人工审批"]
    H -->|"批准 / 拒绝"| AG
  end

  T --> DB[("SQLite 运行库<br/>会话 · checkpoint · 台账 · 报告 · 经验")]
  GOV --> DB
  T --> DATA[("v2 冻结数据<br/>语料 · 证据 · 向量 / 块级索引")]
  AG -.->|"OpenAI 兼容 API"| LLM["LLM Provider"]
  A -.->|"full：用户 token"| P1["Enterprise Ops Platform<br/>MySQL/Redis · sql-query"]
```

| 目录 | 内容 |
|---|---|
| `backend/app/` | FastAPI 应用、Agent、工具、检索、治理、报告、安全 |
| `frontend/` | Vue 3 + Vite 控制台（Chat、经验回流、整改、报告、合同、知识、影响面） |
| `data/` | 冻结基线、评测数据，以及 Release 下载的大文件与运行派生资产 |
| `corpus_v2/` | v2 证据/案例语料与向量索引 |
| `e2e/` | Playwright 浏览器 E2E |
| `eval/` | 评测与实验脚本、结果报告 |
| `scripts/` | 数据、经验卡、备份、校验、刷新脚本 |

## 界面

以下截图使用合成数据：

### 运营总览
异常、待确认整改和关键指标总览。

![运营总览](docs/screenshots/02-dashboard.png)

### 智能助手
带着证据对话，生成可审批的整改草案。

![智能助手](docs/screenshots/01-chat-approval.png)

### 整改跟踪
确认整改方案，跟踪派单与效果复核。

![整改跟踪](docs/screenshots/04-remediation.png)

### 异常影响面
沿业务链路看影响范围、根因候选和证据。

![异常影响面](docs/screenshots/07-impact.png)

### 报告中心
生成运营报告，按证据引用导出 Word 或 Markdown。

![报告中心](docs/screenshots/05-reports.png)

### 合同库
条款定位、原文预览和人工校对。

![合同库](docs/screenshots/06-contracts.png)

### 经验回流
从处置结果沉淀经验卡，审核、发布和回滚。

![经验回流](docs/screenshots/03-experience.png)

## 快速开始（lite）

需要 Python 3.11+、Node 22+；Docker 用于 full 模式或容器化运行。

### 1. 数据文件

以下大文件通过 Release 发布：

| 目标路径 | 说明 |
|---|---|
| `data/baseline_v2/sentinelops_data_v2.sqlite` | v2 冻结 SQLite，约 398 MB |
| `data/runtime_v2/` | 合同库、合同原文件、块级/向量索引 |
| `data/experience/experience.sqlite` | 15 张已发布经验卡的治理库 |

从 [data-v2 Release](https://github.com/Marlicon/sentinel-ops/releases/tag/data-v2) 获取，或执行：

```powershell
python -X utf8 scripts/fetch_public_data.py --base-url "https://github.com/Marlicon/sentinel-ops/releases/download/data-v2"
```

也可以把 `base-url` 指向存有三个文件的本地目录，详见 [docs/DATA.md](docs/DATA.md)。

### 2. 安装与启动

```powershell
cd backend
python -m pip install -e ".[dev]"
cd ..

cd frontend
npm ci
cd ..

cp .env.example .env

# 终端 A：后端（lite / snapshot）
make lite
# 终端 B：前端
make dev-frontend   # http://127.0.0.1:5173
```

在线 Agent、报告等功能在 `.env` 中配置 `SENTINEL_LLM_API_KEY`（OpenAI 兼容接口），其余配置见 `.env.example`。

### 3. full 模式

在项目一目录启动单应用（默认 `:8080`），然后在 `.env` 中配置：

```dotenv
SENTINEL_MODE=full
SENTINEL_DATA_SOURCE=project_one
SENTINEL_PROJECT_ONE_BASE_URL=http://127.0.0.1:8080
SENTINEL_AUTH_REQUIRED=true
```

执行 `make full` 启动。演示账号口令均为 `demo-only`：`demo_ops_admin`（OPS_ADMIN）、`demo_manager`（CUSTOMER_MANAGER）、`demo_enterprise_admin`（ENTERPRISE_ADMIN）、`demo_service_agent`（SERVICE_AGENT）。

## 测试

```powershell
# 后端
cd backend && python -m pytest -q

# 前端
cd frontend && npm run typecheck && npm run test -- --run && npm run build

# 浏览器 E2E
cd e2e && npm install && npm test

# 代码检查
cd backend && python -m ruff check app tests
```

GitHub Actions 会下载 data-v2 Release 资产后跑后端测试，并跑前端检查与构建。E2E 覆盖登录与四角色权限、Chat 取证→草案→人工审批（批准/拒绝/幂等/刷新持久化）、经验库刷新→审核发布→停用→回滚，说明见 [e2e/README.md](e2e/README.md)。评测脚本与报告保存在 `eval/`、`docs/`。

## 许可与安全

代码采用 [MIT License](LICENSE)。安全问题请按 [SECURITY.md](SECURITY.md) 反馈。
