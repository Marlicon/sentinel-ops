# SentinelOps

一个面向政企服务运营的异常诊断 Agent 服务 + Vue 控制台。指标出现异常时，它围绕“为什么、依据是什么、上次类似问题怎么处理有效”组织证据、给出归因和带引用的结论，再生成需要人工批准的整改草案；审批结果和经验卡会进入经验库，供后续诊断参考。另包含 Text2SQL、报告导出、合同与知识维护等模块。

配套仓库：[Enterprise Ops Platform](https://github.com/Marlicon/enterprise-ops-platform)（项目一，提供业务数据、指标查询和身份接口）。`lite` 模式只读本地数据包，可以单独运行；`full` 模式连项目一的 API 和登录。

仓库里的指标、合同、工单、订单、outcomes 和评测题全部是合成数据。这个项目是演示和评测用途，不是生产系统。

## 架构

```text
Vue 3 + TypeScript 控制台
      │ REST / SSE（/api/v1/**、/mcp）
      ▼
FastAPI 应用（backend/app/）
  ├─ Agent 运行时：LangGraph 状态图 + agent loop + Tool Hooks + HITL interrupt/恢复
  ├─ 工具：指标/下钻、知识/证据/合同检索、query_database、generate_report、
  │        search_experience、create_ticket_draft / 审批恢复
  ├─ 领域与治理：经验回流库、整改台账/幂等、报告快照/导出、合同库、知识版本/灰度
  ├─ 认证与安全：会话、CSRF、RBAC、租户范围、输入注入检测、限流/并发锁
  └─ 存储：SQLite 运行库 + 冻结基线 JSON/JSONL + 向量/块级索引
      ├─ lite / snapshot：只读 data/baseline_v2 冻结包，不需要外部服务
      └─ full / project_one：项目一 MySQL/Redis + 受限只读 sql-query
```

主要目录：

| 目录 | 内容 |
|---|---|
| `backend/app/` | FastAPI 应用、Agent、工具、检索、治理、报告、安全 |
| `frontend/` | Vue 3 + Vite 控制台（Chat、经验回流、整改、报告、合同、知识、影响面） |
| `data/` | 冻结基线/评测 JSON、小型数据文件；大数据库和运行派生资产不随 Git 分发 |
| `corpus_v2/` | v2 证据/案例语料与向量索引 |
| `eval/` | 离线评测结果、受控实验产物与报告 |
| `e2e/` | Playwright 浏览器 E2E（隔离后端/前端 + 本地桩） |
| `scripts/` | 数据、经验卡、备份、校验、刷新脚本 |

## 实测结果

下面是这个仓库里可复现的几组结果，报告都在 `eval/` 和 `docs/`。它们属于离线评测或受控实验，不能直接当成线上效果。

- **浏览器 E2E：7 passed，约 34 秒**。真实 Vue 前端 + 真实 FastAPI 后端，隔离数据库，认证、CSRF、RBAC 都开启；模型调用和项目一登录用本地桩替代。覆盖四角色认证/权限、Chat 取证→草案→人工审批（批准/拒绝/幂等/刷新持久化）、经验库增量刷新→审核发布→停用→回滚。连续多次运行一致，详见 [e2e/README.md](e2e/README.md)。
- **Text2SQL 40×2**：两轮 `result_acc` 均为 28/28，schema link 31/31，infra 0。注意这里测的是 Text2SQL 核心层，不含主模型选择工具和完整 Agent 调用链，详见 `eval/text2sql_rerun20261222_report.md`。
- **经验增强受控实验 v4**（dev 60 + 复用的 locked 60）：可追溯主因命中从 54.2% 提升到 73.3%（经验卡）和 77.5%（经验卡 + 证据计数核验），证据充分覆盖率从 55.0% 升到 73.3%/78.3%；单因核验达到 96.7%（58/60）。同时有两点边界：label-only 没有显著提升（84.2% → 85.8%/80.0%），双因只提升 13.3pp 且不显著（p=0.185）。这不是模型权重更新，也不是在线自进化。完整口径见 [结果](docs/项目二_经验增强受控实验_v4结果_20261222.md) 和 [预注册](docs/项目二_经验增强受控实验_v4预注册与口径_20261222.md)。
- **RAG 证据检索**：证据类型 any@5 从 30.0% 到 95.0%，全类型@5 从 18.3% 到 70.0%。这部分增益主要来自结构化证据类型路由，不是向量模型本身变强，详见 `eval/rag_cards_v2_optimized_report.md`。

另外还有经验回流 60×2 的旧实验（阴性：无经验 4/60 vs 有经验 0/60），以及正式 RAG/Text2SQL 评测报告，均保留在 `eval/` 中，没有改数。

## 功能

- **对话式运营 Agent**：四类任务路由（knowledge / query / diagnose / compose）、工具调用循环、证据引用、归因草案、人工审批（HITL）和整改写回。支持 SSE 流式输出、刷新恢复、停止/取消、会话搜索/分页/重命名/软删除、步骤详情与用量展示。
- **证据与 RAG**：v2 卡片与证据语料、BM25 + 向量混合检索、证据原文回查、按指标做证据类型路由、引用门禁。数据基线 v2 约 196 万行、260 条异常、15 个机制、37 个合同版本。
- **Text2SQL**：`query_database` 只在 `full + project_one + OPS_ADMIN` 下开放；包含 catalog/schema linking、sqlglot 预检、项目一受限只读 `sql-query` 调用和 SQL 工件卡，另有 40 题离线评测集。
- **经验回流**：从历史处置 outcomes 确定性生成和刷新 15 张机制经验卡。`/experience` 支持草稿审核、编辑、发布、停用、回滚，带版本、内容哈希和使用留痕。批量增量刷新只写草稿，不自动发布。
- **报告与合同**：月度/单异常报告快照、证据覆盖门禁、Markdown/DOCX 导出；合同上传解析、OCR 回退、条款定位、人工校对、版本和赔付计算。
- **治理与安全**：会话认证、四角色 RBAC、CSRF、Prompt 注入检测、流控与并发锁、不可逆操作审批；MCP 只读工具面支持 stdio 和 Streamable HTTP。

## 快速开始（lite）

需要 Python 3.11+、Node 22+。Docker 只在 full 模式或容器化运行时需要。

### 1. 大文件资产

为了控制仓库体积，以下文件不放在 Git 里：

| 目标路径 | 说明 |
|---|---|
| `data/baseline_v2/sentinelops_data_v2.sqlite` | v2 冻结 SQLite，约 398 MB，指标/异常/业务快照的只读来源 |
| `data/runtime_v2/` | 合同库、合同原文件、块级/向量索引等派生资产 |
| `data/experience/experience.sqlite` | 15 张已发布经验卡的治理库种子，E2E 需要 |

这些资产发布在这个仓库的 [data-v2 Release](https://github.com/Marlicon/sentinel-ops/releases/tag/data-v2)。下载方式：

```powershell
python -X utf8 scripts/fetch_public_data.py --base-url "https://github.com/Marlicon/sentinel-ops/releases/download/data-v2"
```

也可以把 `base-url` 换成存有三个文件的本地目录，具体见 [docs/DATA.md](docs/DATA.md)。没有放数据资产时应用仍能启动，但依赖冻结数据的接口和测试会显式报错或跳过，不会用假数据代替。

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

在线 Agent、报告等功能需要在 `.env` 里配置 `SENTINEL_LLM_API_KEY`（OpenAI 兼容接口）。没有 key 时不会退回规则假答案，而是明确返回 `LLM_NOT_CONFIGURED`。其余配置见 `.env.example`。

### 3. full 模式（可选）

在项目一目录启动单应用（默认 `:8080`），然后在 `.env` 里设置：

```dotenv
SENTINEL_MODE=full
SENTINEL_DATA_SOURCE=project_one
SENTINEL_PROJECT_ONE_BASE_URL=http://127.0.0.1:8080
SENTINEL_AUTH_REQUIRED=true
```

再执行 `make full`。演示账号口令均为 `demo-only`：`demo_ops_admin`（OPS_ADMIN）、`demo_manager`（CUSTOMER_MANAGER）、`demo_enterprise_admin`（ENTERPRISE_ADMIN）、`demo_service_agent`（SERVICE_AGENT），只用于本地合成数据。

## 测试

```powershell
# 后端：单元与契约测试（CI 会先下载 data-v2 资产再跑全量）
cd backend && python -m pytest -q

# 前端：类型检查、单测、构建
cd frontend && npm run typecheck && npm run test -- --run && npm run build

# 浏览器 E2E（7 个用例，需要 data-v2 资产）
cd e2e && npm install && npm test

# 代码检查
cd backend && python -m ruff check app tests
```

E2E 用临时数据库、真实后端和真实前端，只把项目一登录和 OpenAI 兼容模型换成本地确定性桩；不消耗模型额度，也不连真实项目一。说明见 [e2e/README.md](e2e/README.md) 和 [E2E 补测记录](docs/项目二_E2E核心链路补测记录_20261223.md)。

## 设计边界

- 所有数据是合成数据，不要往仓库或运行环境里放真实客户、员工信息。
- 经验卡由离线批量脚本生成，经人工审核后发布；模型权重不变，没有在线自动学习，也没有自动发布。
- 单机 SQLite 和单进程运行时，没有多 worker 分布式锁/流控，也没有线上流量灰度；备份和保留策略需要按实际部署自己处理。
- 受控实验和离线评测不等于真实业务效果；双因主/次因判别、真实场景泛化都还不够。
- 缺模型 key、缺数据或模型调用失败时，系统会明确失败或跳过，不生成假结论、假报告。
- 旧 v1 数据资产不在公开树中，当前只支持 v2；历史 v1 结果保留在 `eval/` 并标注了口径。
- E2E 尚未覆盖：真实项目一 full 联调（MySQL/Redis）、报告 DOCX/Markdown 导出、整改/合同/知识页面、MCP 真实客户端、模型超时/断流恢复与多 worker 场景。

## 文档

- [E2E 补测记录](docs/项目二_E2E核心链路补测记录_20261223.md) · [e2e/README.md](e2e/README.md)
- [经验增强受控实验 v4 结果](docs/项目二_经验增强受控实验_v4结果_20261222.md) · [预注册](docs/项目二_经验增强受控实验_v4预注册与口径_20261222.md) · [结果汇总](eval/exp_enhance_v4_summary.md)
- [数据与资产准备](docs/DATA.md) · [文档索引](docs/README.md)

## 许可与安全

代码采用 [MIT License](LICENSE)。合成数据和评测产物如无额外说明，随仓库按 MIT 提供，引用请注明来源。安全问题请按 [SECURITY.md](SECURITY.md) 私下反馈。
