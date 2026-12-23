# 2026-11-01 至 2026-11-30 服务监控月报

- 报告号：`RPT-M-20261130-012345`
- 模板：monthly_service v1
- 统计区间：2026-11-01 至 2026-11-30
- 生成时间：2026-12-01T09:30:00（test）
- 快照指纹：`0123456789abcdef`
- 引用覆盖率：100%
- 版本：contract_store=store-4567ef89，corpus=v1，metric_catalog=cat-0123abcd，snapshot_latest_date=2026-11-30

## 1. 执行摘要

本期统计区间 2026-11-01 至 2026-11-30，覆盖 2 项核心指标、1 起异常事件、1 份有工单联动的合同与 1 张整改单。

**核心指标**

- **销售订单数**：3,316 笔（环比 ↑2.7%）
- **SLA 超期率**：8.87%（环比 ↓2.2%）

**结论**

- [事实] 本期 1 项指标环比上升、1 项环比下降。（依据：`metric#sales_order_count@v3`、`metric#ticket_sla_breach_rate@v2`）
- [事实] 本期识别异常事件 1 起，涉及指标 SLA 超期率。（依据：`anomaly#CASE-004`）

## 2. KPI 概览

**指标卡**

- **销售订单数**：3,316 笔（环比 ↑2.7%）
- **SLA 超期率**：8.87%（环比 ↓2.2%）

**本期与上期对比**

| 指标 | 本期 | 上期 | 环比 | 口径 |
| --- | --- | --- | --- | --- |
| 销售订单数 | 3,316 笔 | 3,230 笔 | ↑2.7% | SUM / v3 |
| SLA 超期率 | 8.87% | 9.07% | ↓2.2% | AVG / v2 |

上期为与本期等长的紧邻时间窗；聚合口径取自指标目录，与驾驶舱一致。

**结论**

- [事实] 销售订单数本期 3,316 笔，环比 ↑2.7%。（依据：`metric#sales_order_count@v3`）
- [事实] SLA 超期率本期 8.87%，环比 ↓2.2%。（依据：`metric#ticket_sla_breach_rate@v2`）

## 3. 异常事件与根因

**异常事件清单**

| 检出日期 | 案例号 | 指标 | 范围 | 偏离倍数 | 根因族 | 责任角色 |
| --- | --- | --- | --- | --- | --- | --- |
| 2026-11-12 | CASE-004 | SLA 超期率 | 华东 / 制造 | 2.35 | 固件版本缺陷 | service-ops |

**现象描述**

- CASE-004：SLA 超期率连续三天高于基线

**结论**

- [事实] CASE-004 现象：SLA 超期率连续三天高于基线（依据：`anomaly#CASE-004`）
- [事实] CASE-004 运行时诊断根因为 固件版本缺陷，责任角色 service-ops。（依据：`anomaly#CASE-004`）

## 4. 合同 SLA 履约与赔付风险

**合同履约与工单联动**

| 合同号 | 客户 | 本期工单 | SLA 超期 | 未解决 | 条款依据 |
| --- | --- | --- | --- | --- | --- |
| HT-2026-001 | 华东智造 | 2 | 1 | 1 | HT-2026-001/v1/8.2 |

**赔付测算**

本期赔付未测算：未提供经确认的系统不可用分钟数。

**结论**

- [事实] HT-2026-001（华东智造）本期工单 2 单，SLA 超期 1 单，未解决 1 单。（依据：`service_ticket#TK-1001`、`service_ticket#TK-1002`、`contract_clause#HT-2026-001/v1/8.2`）
- [待补] 1 份合同赔付金额未测算：未提供经确认的系统不可用分钟数。（依据：`contract_clause#HT-2026-001/v1/8.2`）

## 5. 整改进展

**整改单与有效性判定**

| 整改单 | 案例 | 状态 | 根因 | 责任角色 | SLA 到期 | 有效性 |
| --- | --- | --- | --- | --- | --- | --- |
| ACT-2026-0001 | CASE-004 | open | 固件版本缺陷 | service-ops | 2026-11-20 09:00 | ineffective |

有效性按结果验证、业务确认、归因一致、标注完整四道闸门判定；任一未过即判无效。

**结论**

- [事实] ACT-2026-0001（CASE-004）状态 open，有效性判定 ineffective，未通过闸门：结果验证。（依据：`rectification#ACT-2026-0001`）

## 6. 下月建议

**建议事项**

- 复核 固件版本缺陷 根因族（责任角色 service-ops）涉及的 1 起异常是否闭环。
- 对判定无效的整改单补齐未通过闸门：ACT-2026-0001。
- 补齐经确认的系统不可用分钟数后重算本期赔付，避免用 SLA 超时替代不可用时长。

**结论**

- [推断] 建议优先复核 固件版本缺陷 根因族涉及的 1 起异常。（依据：`anomaly#CASE-004`）
- [推断] 1 张整改单有效性判定未通过，需要补齐证据后重判。（依据：`rectification#ACT-2026-0001`）
- [推断] 补齐不可用时长后，可按已定位的赔付条款重算本期赔付。（依据：`contract_clause#HT-2026-001/v1/8.2`）

## 附录：证据索引

| 引用 | 类型 | 说明 | 定位 | 已解析 |
| --- | --- | --- | --- | --- |
| `metric#sales_order_count@v3` | metric | 销售订单数（v3） | 来源=data/baseline_v2/catalog/metric_catalog.json，版本=3 | 是 |
| `metric#ticket_sla_breach_rate@v2` | metric | SLA 超期率（v2） | 来源=data/baseline_v2/catalog/metric_catalog.json，版本=2 | 是 |
| `anomaly#CASE-004` | anomaly | CASE-004 SLA 超期率 2026-11-12 | 来源=data/baseline_v2/runtime_anomalies.jsonl，检出=2026-11-12T09:00:00 | 是 |
| `service_ticket#TK-1001` | service_ticket | TK-1001（HT-2026-001）2026-11-11 | 来源=data/baseline_v2/sentinelops_data_v2.sqlite:service_ticket，创建=2026-11-11T10:00:00 | 是 |
| `service_ticket#TK-1002` | service_ticket | TK-1002（HT-2026-001）2026-11-13 | 来源=data/baseline_v2/sentinelops_data_v2.sqlite:service_ticket，创建=2026-11-13T14:00:00 | 是 |
| `contract_clause#HT-2026-001/v1/8.2` | contract_clause | HT-2026-001 v1 第 8.2 条：服务方因自身原因导致系统不可用的，按每 30 分钟 1% 计算服务费扣减。 | 来源=data/runtime_v2/contracts.sqlite:contract_clause，页=7，版本=v1 | 是 |
| `rectification#ACT-2026-0001` | rectification | ACT-2026-0001（CASE-004）open | 来源=data/actions.db:rectification_ticket，创建=2026-11-12T12:00:00 | 是 |
