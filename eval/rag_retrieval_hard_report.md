# 块级检索难例评测报告

- 生成时间：2026-12-17T16:27:58
- split：`test`；模型：`BAAI/bge-small-zh-v1.5`；后端：`sqlite_vec`
- 用例：43 条（计分 37、no_answer 6、ambiguous 0）
- 唯一 query 比例：100.00%；无合同号过滤占比：76.74%
- 候选池中位：416 块；query-目标词面覆盖均值：0.4152

## 配置对比

| 配置 | rerank | 向量权重 | recall@1 | recall@5 | MRR@10 | 引用正确率 | 版本覆盖通过率 | forbidden top1 | 拒答率 | false answer | false refusal | rerank p95 ms | search p95 ms | tokens |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| structured_w0.3_rerank | lexical | 0.3 | 0.4324 | 0.8649 | 0.7850 | 0.6216 | 1.0000 | 0.0000 | 0.0000 | 6 | 0.0000 | 45.2 | 238.4 | 0 |
| structured_w0.3 | off | 0.3 | 0.5676 | 0.7838 | 0.8699 | 0.7027 | 1.0000 | 0.0000 | 0.0000 | 6 | 0.0000 | 0.0 | 220.1 | 0 |
| structured_w0.3_rerank_routed | lexical | 0.3 | 0.4324 | 0.9459 | 0.8012 | 0.7027 | 1.0000 | 0.0000 | 1.0000 | 0 | 0.0811 | 32.0 | 216.1 | 0 |
| structured_w0.3_cross_encoder_routed | cross_encoder | 0.3 | 0.5676 | 0.9730 | 0.8680 | 0.7838 | 1.0000 | 0.0000 | 1.0000 | 0 | 0.1081 | 10070.7 | 10414.8 | 0 |
| structured_w0.3_llm_routed | — | 0.3 | — | — | — | — | — | — | — | — | — | — | — | — |

## 分题型（基线配置）

| 题型 | 用例数 | recall@5 | MRR@10 | 引用正确率 | 文档版本正确率 |
| --- | ---: | ---: | ---: | ---: | ---: |
| cross_contract_search | 6 | 1.0000 | 1.0000 | 1.0000 | 1.0000 |
| multi_hop | 6 | 0.6667 | 1.0000 | 0.6667 | 1.0000 |
| numeric_hard_negative | 7 | 0.8571 | 0.4905 | 0.2857 | 0.2857 |
| policy_domain_disambiguation | 6 | 1.0000 | 0.7500 | 0.5000 | 1.0000 |
| table_plus_text | 4 | 1.0000 | 0.8750 | 0.7500 | 1.0000 |
| unseen_paraphrase | 8 | 0.7500 | 0.7014 | 0.6250 | 1.0000 |

## 失败分布

- multi_hop：2 条
- numeric_hard_negative：5 条
- policy_domain_disambiguation：3 条
- table_plus_text：1 条
- unseen_paraphrase：3 条

## 可读失败样例（至少 5 条）

- **hard-multihop-11**（multi_hop）：一般数据导出由谁审批，重要及以上事项的审批流程是什么？常规单次阈值又是多少？  
  期望 POL-DATA-HD/V2.0/4.3, POL-DATA-HD/V2.0/5.1；top-3 为 POL-DATA-HD/V2.0/4.3, POL-METRIC-HD/V2.0/4.3, POL-CHANGE-HD/V2.0/4.3
- **hard-numeric-12**（numeric_hard_negative）：政务行业客户合同表 7 中核心服务的恢复时间目标和恢复点目标是多少？  
  期望 CT-00017/V1.0/table:表 7 业务连续性关键指标；top-3 为 CT-00001/V1.0/14.1, CT-00007/V1.0/14.1, CT-00011/V1.0/14.1
- **hard-paraphrase-06**（unseen_paraphrase）：服务没做到位、要减服务费时，一次最多能减多少、整年加起来最多多少？  
  期望 CT-00001/V1.0/6.2；top-3 为 CT-00001/V1.0/6.5, CT-00007/V1.0/6.5, CT-00001/V1.0/5.11
- **hard-domain-02**（policy_domain_disambiguation）：生产变更与发布管理办法对变更失败与业务中断线索的报告时限是多久？  
  期望 POL-CHANGE-HD/V2.0/6.3；top-3 为 POL-CHANGE-HD/V2.0/1.1, POL-CHANGE-HD/V2.0/6.3, POL-CHANGE-HD/V2.0/7.1
- **hard-tabletext-02**（table_plus_text）：表 2 的减免阶梯有几档，可用性 98.7% 适用哪档？6.2 条里的减免金额公式怎么写？  
  期望 CT-00001/V1.0/table:表 2 服务费减免阶梯, CT-00001/V1.0/6.2；top-3 为 CT-00001/V1.0/6.7, CT-00001/V1.0/6.2, CT-00001/V1.0/table:表 2 服务费减免阶梯

## 指标定义

- **recall@k**：用例 expected 中每个引用单元都在 top-k 中有相关命中块；多跳题要求全部命中
- **mrr@10**：第一个相关命中块名次的倒数（top-10 内），多跳题取首个相关命中
- **citation_accuracy**：top-1 命中块引用正确：结构化分块要求文档/版本一致、原文区间完整落在期望条款/章节/表格区间内且定位单元一致；定长滑窗无条款定位，按窗口覆盖期望单元区间比例≥0.90 判定；多跳题另要求全部期望在 top-5 内
- **doc_version_accuracy**：top-1 命中的文档与版本正确（不要求定位到具体条款），用于区分为「找对文件但引用定位不准」
- **version_override_pass_rate**：版本覆盖题中 top-1 引用正确且未命中被覆盖旧版/新版的 forbidden 单元
- **scope_violations**：返回命中中越过租户、密级上限、生效日期或文档类型的条数（应为 0）
- **no_answer_refusal_rate**：no_answer 题中 decide_refusal 判定为证据不足/低置信的比例；门槛只看检索证据，不生成答案
- **false_answer_count**：no_answer 题中未被拒答（仍给出普通检索结果）的条数；越少越好
- **false_refusal_rate**：可答题中被同一拒答门判为低置信的比例；用于约束拒答阈值的副作用
- **query_target_overlap**：问题字符二元组在期望块正文中的覆盖率（多跳题取各期望单元均值）；越高说明题面与金标越像、越容易靠词面命中

## 口径

检索层证据不足/低置信拒答：无命中或 top-1 分块对问题的字符二元组覆盖率低于阈值（开放问句 0.2，是非问句 0.38）。只在配置 answer_gate=true 时启用；R1 基线 structured_w0.3_rerank 没有闸门，所以 false_answer_count 等于 no_answer 题数。该口径只衡量是否给出低置信提示，不等同于生成模型声称合同没有约定。

本报告的 `--split` 为 `test`；dev 用于看失败和调参，test 为锁定口径，不按 test 失败逐题改题。
