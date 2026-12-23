# 块级检索评测报告

- 生成时间：2026-12-17T16:21:39
- 模型：`BAAI/bge-small-zh-v1.5`；向量后端：`sqlite_vec`
- 用例：136 条；语料：结构化 3351 块 / 定长滑窗 1519 块

## 消融结果

| 配置 | 分块 | 向量权重 | rerank | recall@1 | recall@5 | recall@10 | MRR@10 | 引用正确率 | 文档版本正确率 | 版本覆盖通过率 | 作用域违规 |
| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| structured_w0.3 | structured | 0.3 | 关 | 0.8750 | 0.9338 | 0.9926 | 0.9201 | 0.8824 | 0.9926 | 0.8889 | 0 |
| structured_w0.0 | structured | 0.0 | 关 | 0.8824 | 0.9338 | 0.9926 | 0.9234 | 0.8897 | 0.9926 | 0.8889 | 0 |
| structured_w1.0 | structured | 1.0 | 关 | 0.9118 | 0.9853 | 0.9926 | 0.9452 | 0.9191 | 0.9926 | 0.8889 | 0 |
| structured_w0.3_rerank | structured | 0.3 | 开 | 0.9779 | 0.9926 | 0.9926 | 0.9945 | 0.9853 | 0.9926 | 1.0000 | 0 |
| fixed_w0.3 | fixed_window | 0.3 | 关 | 0.5294 | 0.5735 | 0.5735 | 0.5551 | 0.5441 | 0.9926 | 0.3333 | 0 |

## 三个问题

### 怎么切块

合同条款与表格逐条/逐表成块，制度文档按章-节-表成块，保留版本、页码、条款/章节号与原文区间；超长条款按句边界切分并记录 part。结构化分块共 3351 块（合同 1175、制度 2176），朴素定长滑窗 1519 块。引用正确率 structured=0.8824 vs fixed_window=0.5441，recall@5 0.9338 vs 0.5735。

### 什么向量库

sqlite-vec（vec0 虚表，sqlite_vec 后端）：chunk_meta 存定位与正文，vec_chunks 存向量并复制租户/密级等级/生效区间/文档类型/合同号等列，作用域条件直接写进 MATCH 查询先过滤；按 content_hash 增量同步，重复同步 embedded=0、unchanged=3351；保留 numpy+npz 离线回退。全部配置作用域违规 0 条。

### 效果怎么评

136 条用例上 recall@5=0.9338、MRR@10=0.9201、引用正确率=0.8824。消融：向量权重 0→0.3→1.0 的 recall@5 0.9338→0.9338→0.9853；词面 rerank 引用正确率 0.8824→0.9853；定长滑窗 recall@5=0.5735、文档版本正确率=0.9926、引用正确率=0.5441。

## 基线失败样例

| 用例 | 类型 | recall@5 | 引用正确 | top-3 |
| --- | --- | ---: | ---: | --- |
| contract-CT-00007-multi-hop | multi_hop | 0 | 0 | CT-00007/V1.0/table:表 1 服务级别指标（SLA）, CT-00007/V1.0/4.5, CT-00007/V1.0/1.9 |
| policy-INCIDENT-HD-extra-v2 | policy_section | 0 | 0 | POL-INCIDENT-HD/V2.0/7.3, POL-CHANGE-HD/V2.0/7.3, POL-SERVICE-HD/V2.0/7.3 |
| policy-INCIDENT-HD-retention-v2 | policy_retention | 0 | 0 | POL-INCIDENT-HD/V2.0/7.3, POL-METRIC-HD/V2.0/7.3, POL-DATA-HD/V2.0/7.3 |
| policy-INCIDENT-HD-rule-v2 | policy_rule | 0 | 0 | POL-INCIDENT-HD/V2.0/5.3, POL-DATA-HD/V2.0/5.3, POL-METRIC-HD/V2.0/5.3 |
| policy-INCIDENT-HD-threshold-v1 | policy_version_override | 0 | 0 | POL-INCIDENT-HD/V1.0/7.3, POL-SERVICE-HD/V1.0/7.3, POL-ACCESS-HD/V1.0/7.3 |
| policy-INCIDENT-HD-threshold-v2 | policy_version_override | 0 | 0 | POL-INCIDENT-HD/V2.0/7.3, POL-SERVICE-HD/V2.0/7.3, POL-ACCESS-HD/V2.0/7.3 |
| policy-INCIDENT-HN-threshold-v2 | policy_threshold | 0 | 0 | POL-INCIDENT-HN/V2.0/7.3, POL-SERVICE-HN/V2.0/7.3, POL-ACCESS-HN/V2.0/7.3 |
| policy-INCIDENT-JR-threshold-v2 | policy_threshold | 0 | 0 | POL-INCIDENT-JR/V2.0/7.3, POL-SERVICE-JR/V2.0/7.3, POL-ACCESS-JR/V2.0/7.3 |
| policy-INCIDENT-ZW-threshold-v2 | policy_threshold | 0 | 0 | POL-INCIDENT-ZW/V2.0/7.3, POL-SERVICE-ZW/V2.0/7.3, POL-METRIC-ZW/V2.0/7.3 |
| contract-CT-00001-table-sla | table_lookup | 1 | 0 | CT-00001/V1.0/1.1, CT-00001/V1.0/table:表 1 服务级别指标（SLA）, CT-00001/V1.0/1.2 |
| contract-CT-00007-table-sla | table_lookup | 1 | 0 | CT-00007/V1.0/1.1, CT-00007/V1.0/table:表 1 服务级别指标（SLA）, CT-00007/V1.0/1.2 |
| contract-CT-00011-table-sla | table_lookup | 1 | 0 | CT-00011/V1.0/1.1, CT-00011/V1.0/table:表 1 服务级别指标（SLA）, CT-00011/V1.0/4.14 |
| contract-CT-00015-table-sla | table_lookup | 1 | 0 | CT-00015/V1.0/1.1, CT-00015/V1.0/table:表 1 服务级别指标（SLA）, CT-00015/V1.0/1.2 |
| contract-CT-00017-table-sla | table_lookup | 1 | 0 | CT-00017/V1.0/1.1, CT-00017/V1.0/table:表 1 服务级别指标（SLA）, CT-00017/V1.0/1.9 |
| policy-ACCESS-HD-extra-v2 | policy_section | 1 | 0 | POL-CHANGE-HD/V2.0/7.2, POL-SERVICE-HD/V2.0/7.2, POL-INCIDENT-HD/V2.0/7.2 |
| policy-VENDOR-HD-rule-v2 | policy_rule | 1 | 0 | POL-VENDOR-HD/V2.0/2.2, POL-VENDOR-HD/V2.0/5.2, POL-VENDOR-HD/V2.0/1.3 |

## 指标定义

- **recall@k**：用例 expected 中每个引用单元都在 top-k 中有相关命中块；多跳题要求全部命中
- **mrr@10**：第一个相关命中块名次的倒数（top-10 内），多跳题取首个相关命中
- **citation_accuracy**：top-1 命中块引用正确：结构化分块要求文档/版本一致、原文区间完整落在期望条款/章节/表格区间内且定位单元一致；定长滑窗无条款定位，按窗口覆盖期望单元区间比例≥0.90 判定；多跳题另要求全部期望在 top-5 内
- **doc_version_accuracy**：top-1 命中的文档与版本正确（不要求定位到具体条款），用于区分为「找对文件但引用定位不准」
- **version_override_pass_rate**：版本覆盖题中 top-1 引用正确且未命中被覆盖旧版/新版的 forbidden 单元
- **scope_violations**：返回命中中越过租户、密级上限、生效日期或文档类型的条数（应为 0）
