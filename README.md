# SentinelOps · 政企服务运营异常诊断与经验增强 Agent

SentinelOps 是一个可本地运行的 **Agent 服务层 + Vue 控制台**参考项目：指标异常出现时，回答“为什么、依据是什么、
上次类似问题怎么处理有效”，并把诊断结果落到人工审批的整改草案与可治理的经验回流库。

> 合成数据演示 / 工程评测项目，**不是生产系统**。所有指标、合同、工单、订单、outcomes 与评测题均为合成数据，
> 不代表任何真实客户或经营事实。

配套仓库 **Enterprise Ops Platform**（项目一）提供业务数据、指标查询与身份接口；SentinelOps 的 `lite` 模式可完全
离线运行，`full` 模式通过项目一的真实 API 读取数据并走统一认证。两个仓库可独立启动。

## 一眼看懂

**解决什么问题**：指标异常时，“为什么、依据是什么、上次类似问题怎么处理有效”要能追溯，而不是只给一句结论。
SentinelOps 把证据检索、归因、可人工审批的整改草案、可回滚的经验卡放进一条可审计的 Agent 链路，并用离线评测
和真实前后端 E2E 证明关键行为。

```text
Vue 3 + TS 控制台（frontend/）
        │ REST / SSE（/api/v1/**、/mcp）
        ▼
FastAPI 应用（backend/app/）
  ├─ Agent 运行时：LangGraph 状态图 + agent loop + Tool Hooks + HITL interrupt/恢复
  ├─ 工具层：指标/下钻、知识/证据/合同检索、query_database、generate_report、
  │          search_experience、create_ticket_draft / 审批恢复
  ├─ 领域与治理：经验回流库、整改台账/幂等、报告快照/导出、合同库、知识版本/灰度
  ├─ 认证与安全：会话 / CSRF / RBAC / 租户范围、输入注入防护、限流 / 并发锁
  └─ 存储：SQLite 运行库 + 冻结基线 JSON/JSONL + 向量 / 块级索引
        ├─ lite / snapshot：只读 data/baseline_v2 冻结包（无需外部服务）
        └─ full / project_one：项目一 MySQL/Redis + 受限只读 sql-query（可选）
```

**3 个最硬的结果**（证据均在 `eval/`、`docs/`，都带边界）

1. **核心 E2E 7/7**：真实 Vue 前端 + 真实 FastAPI 后端（隔离库；认证/CSRF/RBAC 开启；模型与项目一登录用本地桩），
   覆盖认证/RBAC 四角色、Chat 取证→草案→人工审批（批准/拒绝/幂等/刷新持久化）、经验增量刷新→审核发布→停用→回滚；
   **7 passed，约 34s**，连续多轮一致。
2. **Text2SQL 40×2**：两轮 `result_acc` 均 **28/28（100%）**、schema link **31/31**、infra 0；边界：仅核心层，
   不含主模型工具选择与完整 Agent 链路。
3. **经验增强受控实验 v4**（dev 60 + 复用 locked 60）：**可追溯主因命中 54.2% → 73.3%（经验卡）/ 77.5%（经验卡+核验）**，
   证据充分覆盖 55.0% → 73.3%/78.3%；**单因核验 96.7%（58/60）**；label-only 84.2%→85.8%/80.0% 无显著提升；
   双因 +13.3pp（p=.185）仅方向性改善、仍弱——不是“自进化”，也不等于整体 label 准确率大幅提升。

更多实测：RAG 证据类型 any@5 **30.0%→95.0%**、全类型@5 **18.3%→70.0%**（结构化类型路由贡献，非模型变强）；
详情与边界见 `eval/` 对应报告，不能把这些数字当生产效果。

## 主要能力

- **对话式运营 Agent**：四类任务路由（knowledge / query / diagnose / compose）、工具调用循环、证据引用、
  归因草案、人工审批（HITL）与整改写回；SSE 流式、刷新恢复、停止/取消、会话搜索/分页/重命名/软删除、
  步骤详情 trace 与用量展示。
- **证据与 RAG**：v2 卡片/证据语料、BM25 + 向量混合检索、证据原文回查、指标/证据类型路由、引用门禁；
  数据基线 v2（约 196 万行、260 条异常、15 个机制、37 个合同版本）。
- **Text2SQL**：`query_database` 工具仅 `full + project_one + OPS_ADMIN` 开放；catalog/schema linking、
  sqlglot 预检、项目一受限只读 `sql-query` 接口、SQL 工件卡；另有离线 40 题评测集与报告。
- **经验回流**：从历史处置 outcomes 确定性生成/刷新 15 张机制经验卡；`/experience` 支持草稿审核、编辑、
  发布、停用、回滚、版本/内容哈希与使用留痕；批量增量刷新只写 draft，不自动发布、不自动改模型权重。
- **报告与合同**：月度/单异常报告快照、证据覆盖门禁、Markdown/DOCX 导出；合同上传解析、OCR 回退、
  条款原文定位、人工校对、版本与赔付计算。
- **治理与安全**：会话认证、四角色 RBAC、CSRF、Prompt 注入检测、流控与并发锁、不可逆操作审批；
  MCP 只读工具面（stdio / Streamable HTTP）。
- **可重复评测**：离线归因/RAG/Text2SQL/拒答评测、受控经验增强实验，以及核心浏览器 E2E（7 个用例）。

## 架构与目录

| 目录 | 内容 |
|---|---|
| `backend/app/` | FastAPI 应用、Agent、工具、检索、治理、报告、安全 |
| `frontend/` | Vue 3 + Vite 控制台（Chat / 经验回流 / 整改 / 报告 / 合同 / 知识 / 影响面） |
| `data/` | 冻结基线/评测 JSON、小型数据文件；大数据库与运行派生资产不随 Git 分发（见下） |
| `corpus_v2/` | v2 证据/案例语料与向量索引 |
| `eval/` | 离线评测结果、受控实验产物与报告 |
| `e2e/` | Playwright 浏览器 E2E（隔离后端/前端 + 本地桩） |
| `scripts/` | 数据/经验卡/备份/校验/刷新脚本 |

## 快速开始（lite 模式）

前置：Python 3.11+、Node 22+（可选 Docker 仅用于 full 模式）。

### 1. 获取大文件运行资产

为保持 Git 仓库轻量，以下大文件/派生资产不在 Git 中：

| 目标路径 | 说明 |
|---|---|
| `data/baseline_v2/sentinelops_data_v2.sqlite` | v2 冻结 SQLite（约 398MB），指标/异常/业务快照只读来源 |
| `data/runtime_v2/` | 由基线派生的合同库、块级/向量索引与合同文件（可按发布说明重建/下载） |
| `data/experience/experience.sqlite` | 已发布 15 张经验卡的治理库种子（E2E 需要；也可运行 `scripts/build_experience_cards.py` 后人工发布） |

从本仓库 **Releases** 下载数据资产包，按 `docs/DATA.md` 放到对应路径；或运行：

```powershell
python -X utf8 scripts/fetch_public_data.py --base-url "https://github.com/Marlicon/sentinel-ops/releases/download/data-v2"
```

> 未放置数据资产时，应用仍可启动；依赖冻结数据/运行副本的接口与测试会显式报错或跳过，不会编造数据。
> 仓库内仍保留基线轻量 JSON（如 `data/baseline_v2/eval/*`、`corpus_v2/generated/*`）供离线单测与评测。

### 2. 安装与启动

```powershell
# 后端
cd backend
python -m pip install -e ".[dev]"
cd ..

# 前端
cd frontend
npm ci
cd ..

# 复制配置（不提交 .env；key 留空则在线模型路径显式返回 LLM_NOT_CONFIGURED）
cp .env.example .env

# 终端 A：后端（lite / snapshot）
make lite          # 或 cd backend; python -m app.main
# 终端 B：前端
make dev-frontend  # http://127.0.0.1:5173
```

在线 Agent/报告等依赖模型的功能需要在 `.env` 中配置 `SENTINEL_LLM_API_KEY`（OpenAI 兼容入口）；
没有 key 时不会回落为规则假答案。模型接入参数见 `.env.example`。

### 3. full 模式（可选，连接项目一）

在配套项目一仓库启动单应用（Docker Compose，默认 `:8080`），然后：

```powershell
# .env 中至少设置
# SENTINEL_MODE=full
# SENTINEL_DATA_SOURCE=project_one
# SENTINEL_PROJECT_ONE_BASE_URL=http://127.0.0.1:8080
# SENTINEL_AUTH_REQUIRED=true
make full
```

演示账号（口令 `demo-only`）：`demo_ops_admin`（OPS_ADMIN）、`demo_manager`（CUSTOMER_MANAGER）、
`demo_enterprise_admin`（ENTERPRISE_ADMIN）、`demo_service_agent`（SERVICE_AGENT）；仅用于本地合成数据演示。

## 测试与评测

```powershell
# 后端单测/契约测试（缺大文件资产时相关用例自动跳过）
cd backend && python -m pytest -q

# 前端类型检查、单测与构建
cd frontend && npm run typecheck && npm run test -- --run && npm run build

# 浏览器 E2E（7 个用例：认证/RBAC、Chat HITL 审批、经验治理；需按 docs/DATA.md 准备数据）
cd e2e && npm install && npm test

# 代码检查
cd backend && python -m ruff check app tests
```

**E2E 说明**：`e2e/` 使用隔离临时数据库、真实 FastAPI 后端 + 真实 Vite 前端，仅把“项目一登录”和
“OpenAI 兼容模型”替换为本地确定性桩；不消耗模型额度、不连接真实项目一。详见
[e2e/README.md](e2e/README.md) 与 [E2E 补测记录](docs/项目二_E2E核心链路补测记录_20261223.md)。

**离线评测**：`eval/` 保存了 RAG/Text2SQL/经验增强等评测产物与复现说明；经验增强 v4 的核心结论与边界见
[受控实验 v4 结果](docs/项目二_经验增强受控实验_v4结果_20261222.md)（主指标可追溯主因命中
54.2%→73.3%/77.5%；单因核验 96.7%；双因仅方向性 +13.3pp、未达显著；不等于 label 准确率大幅提升）。
这些是**受控离线结果**，不是生产效果。

## 设计边界与已知限制

- **合成数据**：全部数据为合成；请勿导入真实客户/员工数据。
- **非自进化**：经验生成是确定性的离线/批量刷新 + 人工审核发布；不改模型权重、不做在线自动学习或自动发布。
- **非生产级**：单机 SQLite/单进程运行时、无多 worker 分布式锁/流控、无真实流量灰度；SQLite/文件系统备份与恢复
  需要自行纳入运维；默认演示口令不能用于公网。
- **离线评测不等于真实效果**：受控实验为单轮/候选证据包给定或复用验证集；双因主/次因判别、真实业务泛化仍不足。
- **缺数据即失败/跳过**：不会在缺模型 key、缺数据或模型失败时生成假结论/假报告。
- **旧 v1 资产已移出公开树**：当前只支持 v2 基线；历史结果保留在 `eval/` 中并明确标注口径。
- **E2E 未覆盖**：真实项目一 full 联调（MySQL/Redis）、报告 DOCX/Markdown 导出、整改/合同/知识页面、
  MCP 真实客户端、模型超时/断流恢复与多 worker。

## 文档

- [E2E 补测记录](docs/项目二_E2E核心链路补测记录_20261223.md) · [e2e/README.md](e2e/README.md)
- [经验增强受控实验 v4 结果](docs/项目二_经验增强受控实验_v4结果_20261222.md) · [预注册](docs/项目二_经验增强受控实验_v4预注册与口径_20261222.md) · [结果汇总](eval/exp_enhance_v4_summary.md)
- [数据与资产准备](docs/DATA.md) · [文档索引](docs/README.md)

## 许可与安全

- 代码以 [MIT License](LICENSE) 开源；合成数据与评测产物如无额外说明随仓库按 MIT 提供，引用请注明来源。
- 安全问题请按 [SECURITY.md](SECURITY.md) 私下报告，不要在公开 Issue 贴密钥或利用细节。
