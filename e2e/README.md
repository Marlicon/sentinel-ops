# SentinelOps 核心链路浏览器 E2E（E1–E3）

2026-12-23 新增的**可重复执行** Playwright 套件：在真实前端 + 真实 FastAPI 后端上跑
**认证/RBAC、Chat HITL 审批写回、经验治理闭环** 三条高风险链路；模型和项目一登录用
本地回环桩替换，保证确定性、不烧真模型额度、不依赖真实项目一。

> 这不是旧的一次性浏览器 UX 抽检（`eval/browser_ux_e2e_20261222.json`，30 项只覆盖 Chat 列表/步骤/证据/报告卡）；
> 本套件落在仓库 `e2e/`，可重复回归，并覆盖写操作/权限/发布回滚。

## 覆盖范围（7 个测试）

| 编号 | 文件 | 验证点 |
|---|---|---|
| E1 | `tests/auth-rbac.spec.ts` | 未登录访问 `/chat` 被重定向 `/login`；错误口令报错不登录；OPS 登录后可见管理入口、进入 `/experience`、退出后再次被拦；客户经理可用 Chat 但经验 rebuild 403 `ACCESS_DENIED`；四角色 API 矩阵仅 `OPS_ADMIN` 可 rebuild；未登录 401、Cookie 写请求缺 CSRF 403 `CSRF_FAILED` |
| E2 | `tests/chat-hitl.spec.ts` | 真实链路：Router → Agent → `fetch_evidence_doc` → `create_ticket_draft` → interrupt 待批准；审批前台账只有 `draft`、无写回；待审批时新消息 409 `APPROVAL_PENDING`；批准后 `approved`/`submitted` 各一次、状态 `SUBMITTED`、重复 resume 409 不二次提交；刷新后无待批按钮/审批锁；拒绝路径台账 `draft→rejected`、无 `approved/submitted`、状态 `REJECTED`，刷新后仍见“人工审批：已拒绝，草案作废。” |
| E3 | `tests/experience.spec.ts` | 隔离经验库先执行一次增量刷新（新 CASE-901 + 10 outcomes）→ 15 active + 1 changed draft；`/experience` 统计正确；点“重新生成草稿”只 `skipped 1 / created 0`，不覆盖 draft；待审核筛选→编辑草稿保存（active 不变）→发布 v2（旧 v1 归档、active 15）→停用（active 14/disabled 1）→回滚 v2（active 15/disabled 0）；API 历史含 `edit/publish/disable/rollback`，版本与 content_hash 可回查 |

## 哪些是真的、哪些是桩

**真实运行**：
- 前端 Vite dev server（`frontend/`，真实 Vue 页面、路由守卫、API client、CSRF、SSE 解析）；
- 后端 FastAPI 应用（`backend/app/main.py`：真实 auth 中间件/会话/CSRF/权限、真实 Chat SSE/LangGraph interrupt+checkpoint、真实审批 resume、真实 actions 台账、真实经验治理服务与 `/experience` API、真实 CSRF/认证/401 处理）；
- 隔离运行库：会话、agent_runs、checkpoint、actions、auth_sessions、agent_sessions、reports、experience 全部落在 `e2e/.tmp/run-*/`；不修改 `data/experience/experience.sqlite`、`data/actions.db`、`data/conversations.sqlite` 等开发运行数据。

**本地桩（仅跨外部系统）**：
- `mock_project_one.py`：项目一登录 `/api/v1/auth/login` 的本地回环桩；账号与项目一 demo 账号同口径（`demo_ops_admin`/`demo_manager`/`demo_enterprise_admin`/`demo_service_agent`/`ops_admin`/`ops_admin_2`，口令 `demo-only`）。**不连接真实项目一 MySQL/Redis**。
- `mock_llm.py`：OpenAI 兼容 `/v1/chat/completions` 本地回环桩；固定脚本输出 Router JSON、`fetch_evidence_doc`、`create_ticket_draft` 与最终叙述。**不调用真实模型、不消耗额度**；真实后端仍走 OpenAI SDK HTTP、真实 SSE/工具循环/证据引用校验。
- `fixtures/incoming_events.jsonl` + `incoming_outcomes.jsonl`：一次增量刷新 fixture（CASE-901/10 outcomes，来自既有 fixture；不是新增业务数据）。

## 运行

前置：Node 20+、Python 3.11+（已安装后端依赖）、Microsoft Edge（Windows 默认用 `msedge`；
其他环境可 `E2E_BROWSER_CHANNEL=chromium` 并 `npx playwright install chromium`）、
以及可用的 `data/baseline_v2`、`data/experience/experience.sqlite` 运行副本（README 运行环境）。

```powershell
cd e2e
npm install
npm test                        # 启桩/隔离后端/前端 + Playwright，7 tests
npm test -- --grep "E2"         # 只跑某条链路
npm test -- --grep "E3" --headed  # 有头调试
```

- 端口由脚本自动分配（回环），不占用固定的 8000/5173；`frontend/vite.config.ts` 支持
  `VITE_API_PROXY_TARGET`（默认仍为 `http://127.0.0.1:8000`）。
- 每次运行的临时目录：`e2e/.tmp/run-<时间>/`（`state.json`、`refresh_report.json`、`logs/`、
  `mock_llm_requests.jsonl`）；最近一次路径写在 `e2e/.tmp/last-run.txt`。
- 失败时保留 `e2e/test-results/`（截图、trace）与 `e2e/playwright-report/`；`node e2e/run.mjs` 退出码非 0 表示失败并自动打印各服务日志尾部。
- 已知环境提示：Windows 下 `npm.cmd` 通过 shell 启动会有 Node DEP0190 提示，属启动器实现提示，不影响用例。

## 明确未覆盖（后续 P1/P2）

- 真实项目一 full 模式全链路（真实 MySQL/Redis、`query_database` 工具选择、审批写回项目一、KPI/趋势/合同联动）；
- 报告生成/导出（`generate_report` → `/reports` → DOCX/Markdown 下载）；
- 整改跟踪生命周期、合同库上传/解析/赔付、知识维护版本/回滚的浏览器 E2E；
- MCP 真实 SDK 客户端、模型超时/断流/取消/恢复/并发锁、多 worker 部署、跨浏览器视觉/移动端；
- 真模型输出质量（模型输出质量继续看 `eval/` 下的评测，不用 E2E 断言自由文本）。
