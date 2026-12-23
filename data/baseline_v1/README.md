# sentinelops_data_v1.1 数据基线包（2026-12-21 新文本合同刷新）

- `datasetVersion`: `sentinelops_data_v1.1`
- `asOfDate`: `2026-09-30`（业务事实窗口 `2025-07-01`～`2026-09-30`）
- `randomSeed`: `20261218` · `generatorVersion`: `1.1.0`
- 生成入口：`python scripts/build_data_baseline_v1.py --out data/baseline_v1`

## 1. 内容

| 对象 | 行数 | 说明 |
| --- | ---: | --- |
| enterprise_customer | 72 | 保留旧 24 家 id/名称/行业/区域 + 新增 48 家；6 行业×6 区域每格 2 家 |
| product_package | 8 | 沿用 8 个产品编码；8 个产品均有订单与合同 |
| marketing_campaign | 54 | 6 区域 × 9；三类/三态齐全 |
| sales_lead | 216 | 每企业 3 条，五态齐全 |
| sales_order | 864 | 每企业 12 笔；四态齐全；APPROVED 560 (64.8%) |
| service_contract | 560 | 与 560 个 APPROVED 订单严格 1:1；三种状态齐全 |
| service_ticket | 1728 | 每企业 24 张；四态/四类/四档齐全；SLA 超期率 21.05% |
| ticket_satisfaction | 720 | 只挂 CLOSED；720/936 = 76.9%；1–5 分齐全 |
| contract_document | 24 | 24 份主合同文档（10 份锚点 + 14 份新增；全部按新文本重渲染） |
| contract_version | 37 | 24 MAIN + 13 SUPPLEMENT = 37 个版本 |
| contract_clause | 5151 | 24 主 × 200 款 + 13 补 × 27 款 = 5151 条（全部新文本） |
| contract_sla_term | 259 | 37 版本 × 7 个 term_code = 259 行（每版生效快照） |
| contract_penalty_tier | 148 | 37 版本 × 4 档 = 148 行 |
| agent_metric_daily | 308422 | 10 个指标、由业务事实逐行观测（详见 §3） |
| agent_runtime_anomaly | 50 | 50 个异常案例（5 族 × 10，运行态无 ground truth） |

四角色演示账号 overlay 不在上表：基线只有 2 个可登录 `OPS_ADMIN` 账号（`ops_admin` / `ops_admin_2`）+
14 个业务参照用户（6 经理 + 6 客服 + 2 企业管理员）；`overlay/` 另配 4 个演示账号，见 `overlay/README.md`。

## 2. 数据口径（2026-12-18 确认；合同文本 2026-12-21 更新为新文本）

1. **合同版本口径**：`contract_sla_term` / `contract_penalty_tier` 每个版本存「该版本生效日的完整有效快照」；
   补充协议显式变更覆盖前版；可用性目标变化时赔付阶梯按 `目标 / 目标-0.50 / 目标-1.00` 重算（档位比例与说明沿用主合同表 2）。
2. **指标日表粒度**：按业务事实逐行观测（计数/金额一条事实一行；SLA 超期率每张已解决/已关闭工单一行 0/1；
   满意度一条评价一行分数；线索转化率一条线索一行 0/1；有效合同额/到期合同额/积压按日存量快照）。
   既有 `/api/v1/queries` 的 SUM/AVG(value) 模板可以直接对账，不存独立随机数。
3. **指标业务口径**：`sales_order_count`/`sales_amount_by_product` 计全部四态订单；`ticket_count` 全部工单；
   `ticket_sla_breach_rate` 分母 RESOLVED/CLOSED、按 `resolved_at` 日期归属；`ticket_satisfaction_avg` 按评价时间；
   `ticket_backlog_count` 按终态回推未关闭存量（CLOSED 在 resolved_at 日退出，RESOLVED 仍计）；
   `active_contract_amount` = 统计日处于有效期且非 TERMINATED 的合同金额；
   `contract_expiring_amount` = 统计日有效且 `end_date` 在 (d, d+30天] 的合同金额；
   `renewal_amount` = 同一企业原合同 `end_date` 后 30 天内生效的新合同金额（按新合同 start_date）；
   `lead_conversion_rate` = WON / 全部线索（按线索创建日）。
4. **演示账号**：本轮同时生成并导入 4 个四角色演示账号 overlay，不计入基线行数/hash。

## 3. 文件布局

- `sentinelops_data_v1.sqlite` —— 全量冻结包（18 张表，SQLite 只读副本，供离线评测/数据字典核对）
- `catalog/data_dictionary.json` —— D3 schema catalog：表/列/类型/说明/枚举/单位/样例/关系/`text2sql_allowed`/函数白名单/常见误用
- `catalog/metric_catalog.json` —— 10 个指标的目录（口径、聚合、时间语义、允许维度/过滤、公式、常见误用）
- `anomaly_events.jsonl` / `runtime_anomalies.jsonl` —— 50 条异常：标注版 / 运行态版（无 ground_truth）
- `contract_files/` —— 37 份合同原文（24 主合同各 20 条 200 款 + 8 表、13 份补充协议各 6 条 27 款；全部由当前 specs/specs_v1 渲染）
- `sql/01_business_data.sql.gz`、`02_contract_data.sql.gz`、`03_agent_analytics.sql.gz` —— 项目一 `business_db` 数据导入（data-only；先执行 schema 迁移）
- `sql/04_gateway_metric_definitions.sql.gz` —— 当前网关服务 `gateway_db.metric_definition` 的 10 条 v1 定义
- `overlay/` —— 四角色演示账号（额外，不计入基线）
- `manifest.json` / `manifest.sha256` —— 固定 manifest：逐表行数/时间跨度/内容校验和、文件 sha256、账号范围、指标目录、异常、合同/工单核对事实、导入命令
- `dq_report.json` —— DQ 验收结果（详见 `scripts/verify_data_v1.py`）

## 4. 导入

在 `sentinel-ops` 根目录执行（需项目一 MySQL 容器已启动；导入会 `TRUNCATE` 11 张业务表 + 5 张合同表 + 2 张分析表并重灌，请先确保 D0 备份在 `项目/_archive/pre_v1_20261218/`）：

```powershell
python scripts/import_data_v1_to_project_one.py --pack data/baseline_v1
```

脚本依次：项目一 `sql/migration-sentinelops-data-v1-schema.sql`（新表/列/唯一键）→ 01 → 02 → 03 → gateway 04 → overlay 四角色账号。
然后在 MySQL 上执行 `python scripts/verify_data_v1_mysql.py` 做库内 DQ 复核。

## 5. 确定性

同一 seed/脚本版本两次生成必须逐字节一致：逐表内容 sha256、manifest、所有文件 sha256 一致；
可用 `python scripts/build_data_baseline_v1.py --out data/baseline_v1 --out <tmp>` 做双跑对比（脚本内置 `--check-determinism` 可选）。
本版 `sentinelops_data_v1.1` 的合同层以当前新文本为唯一原文来源（不再读取旧 `data/contracts.sqlite` 的 23 个旧锚点）；旧 v1.0 包与 pre_v1 数据只作历史归档，不进入本版合同/评测。
