# CASE-004 异常归因报告

- 报告号：`RPT-A-CASE-004-012345`
- 模板：single_attribution v1
- 统计区间：2026-11-01 至 2026-11-30
- 生成时间：2026-12-01T09:30:00（test）
- 快照指纹：`0123456789abcdef`
- 引用覆盖率：100%
- 版本：contract_store=store-4567ef89，corpus=v1，metric_catalog=cat-0123abcd，snapshot_latest_date=2026-11-30

## 1. 异常概述

CASE-004 于 2026-11-12 09:00 检出，指标 SLA 超期率，范围 华东 / 制造。

**异常概况**

| 案例号 | 指标 | 范围 | 观测值 | 基线 | 偏离倍数 | Z 分数 |
| --- | --- | --- | --- | --- | --- | --- |
| CASE-004 | SLA 超期率 | 华东 / 制造 | 12.40 | 5.30 | 2.35 | 3.10 |

**现象**

SLA 超期率连续三天高于基线

**结论**

- [事实] CASE-004 现象：SLA 超期率连续三天高于基线（依据：`anomaly#CASE-004`）

## 2. 指标证据

指标口径：超期工单数 / 工单总数；聚合方式 AVG，口径版本 v2。

**异常窗口内日值**

| 日期 | 数值 |
| --- | --- |
| 2026-11-10 | 11.20 |
| 2026-11-11 | 12.90 |
| 2026-11-12 | 12.40 |

**结论**

- [事实] SLA 超期率 在 华东 / 制造 范围偏离基线 2.35 倍。（依据：`anomaly#CASE-004`、`metric#ticket_sla_breach_rate@v2`）

## 3. 根因判定

运行时诊断根因：固件版本缺陷；责任角色：service-ops；建议 SOP：SOP-IOT-02。

**结论**

- [事实] CASE-004 运行时诊断根因为 固件版本缺陷，责任角色 service-ops。（依据：`anomaly#CASE-004`）

## 4. 合同与赔付影响

**合同履约**

| 合同号 | 客户 | 本期工单 | SLA 超期 | 未解决 |
| --- | --- | --- | --- | --- |
| HT-2026-001 | 华东智造 | 2 | 1 | 1 |

**赔付测算**

状态 NOT_CALCULATED：未提供经确认的系统不可用分钟数

**结论**

- [事实] HT-2026-001 本期工单 2 单，SLA 超期 1 单。（依据：`service_ticket#TK-1001`、`service_ticket#TK-1002`、`contract_clause#HT-2026-001/v1/8.2`）
- [待补] HT-2026-001 赔付测算状态为 NOT_CALCULATED。（依据：`contract_clause#HT-2026-001/v1/8.2`）

## 5. 整改与有效性

**关联整改单**

| 整改单 | 状态 | 根因 | 责任角色 | SLA 到期 | 有效性 |
| --- | --- | --- | --- | --- | --- |
| ACT-2026-0001 | open | 固件版本缺陷 | service-ops | 2026-11-20 09:00 | ineffective |

**结论**

- [事实] ACT-2026-0001 状态 open，有效性判定 ineffective。（依据：`rectification#ACT-2026-0001`）

## 附录：证据索引

| 引用 | 类型 | 说明 | 定位 | 已解析 |
| --- | --- | --- | --- | --- |
| `anomaly#CASE-004` | anomaly | CASE-004 SLA 超期率 2026-11-12 | 来源=data/baseline_v2/runtime_anomalies.jsonl，检出=2026-11-12T09:00:00 | 是 |
| `metric#ticket_sla_breach_rate@v2` | metric | SLA 超期率（v2） | 来源=data/baseline_v2/catalog/metric_catalog.json，版本=2 | 是 |
| `service_ticket#TK-1001` | service_ticket | TK-1001（HT-2026-001）2026-11-11 | 来源=data/baseline_v2/sentinelops_data_v2.sqlite:service_ticket，创建=2026-11-11T10:00:00 | 是 |
| `service_ticket#TK-1002` | service_ticket | TK-1002（HT-2026-001）2026-11-13 | 来源=data/baseline_v2/sentinelops_data_v2.sqlite:service_ticket，创建=2026-11-13T14:00:00 | 是 |
| `contract_clause#HT-2026-001/v1/8.2` | contract_clause | HT-2026-001 v1 第 8.2 条：服务方因自身原因导致系统不可用的，按每 30 分钟 1% 计算服务费扣减。 | 来源=data/runtime_v2/contracts.sqlite:contract_clause，页=7，版本=v1 | 是 |
| `rectification#ACT-2026-0001` | rectification | ACT-2026-0001（CASE-004）open | 来源=data/actions.db:rectification_ticket，创建=2026-11-12T12:00:00 | 是 |
