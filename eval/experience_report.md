# 经验回流有/无经验对照报告

- 生成时间：2026-12-22T00:08:48
- 状态：**ok**
- 数据集：`sentinelops_data_v2` · locked_test · 分母 60
- 数据为合成受控基准；仅代表本次固定运行与题集，不是真实业务因果结论，也不宣称统计显著。

## 四项主指标

| 指标 | 无经验 | 有经验 |
| --- | ---: | ---: |
| 主机制 top-1 命中率 | 6.67% | 0.00% |
| 证据充分集覆盖率 | 0.00% | 0.00% |
| 动作命中率（coverage，宏平均） | 6.67% | 0.00% |
| 严格动作集合一致率（诊断项） | 6.67% | 0.00% |
| 动作精确率（诊断项） | 6.67% | 0.00% |
| 错卡锚定率（诊断项；预测为返回卡但不是 primary） | 0.00% | 10.00% |
| 平均 token | 84513.90 | 92513.80 |
| 平均工具调用数 | 13.07 | 13.35 |
| 平均迭代轮数 | 7.25 | 7.13 |

判分口径：固定分母 60；有效 ATTRIBUTE 草案按 root_cause_label 精确等于主 mechanism_id 记命中；弃权/澄清/错前提/无草案计 0。证据需完整覆盖至少一组 primary sufficient set 且全部来自本轮工具实际返回；动作覆盖率为草案动作集合 ∩ expected_actions / |expected_actions| 的宏平均；成本为全分母平均。

## 验收配置

- 协议：`{"runner_sha256": "1a64329008a0bfb41ffaa53e5b5af3579826a74e91e0bb11bd8127a2982bb349", "model": "deepseek-v4.1-flash", "temperature": 1.0, "max_tokens": 3000, "max_iterations": 8, "max_tool_calls": 16, "token_budget": 120000, "prompt_version": "diagnose-v2-contract-1", "prompt_sha256": "ea68c6572510cb455665e736a45fc0b20866d495396b4a89b63b56010c3f010d", "tool_names": ["search_experience", "search_knowledge", "list_dimensions", "get_metric_definition", "drill_dimension", "query_metric", "compare_period", "fetch_evidence_doc", "search_contract_clauses", "calculate_contract_compensation", "create_ticket_draft", "get_ticket_status"], "arm_difference": "仅 ToolContext.experience_disabled（无经验=True，有经验=False）", "recovery_enabled": true, "arm_order": "alternating", "max_workers": 6}`
- active 卡：15 张；全 15 机制 active=True
- locked case 摘要：`830ed652715af4e758a83696e4d69f91ece8094b148f8fc87299e5c8364a4562`

## 失败样例（主机制命中）

- 无经验命中、有经验未命中：4 条
  - CASE-261：期望 CONTRACT_EXPIRY_WAVE；无经验 ATTRIBUTE；有经验 ABSTAIN
  - CASE-385：期望 EXPECTATION_GAP_AFTER_CHANGE；无经验 ATTRIBUTE；有经验 ABSTAIN
  - CASE-400：期望 BACKLOG_WAIT_PENALTY；无经验 ATTRIBUTE；有经验 ATTRIBUTE
  - CASE-410：期望 CATEGORY_PROCESS_BOTTLENECK；无经验 ATTRIBUTE；有经验 ABSTAIN
- 有经验命中、无经验未命中：0 条
- 两臂都命中：0 条
- 两臂都未命中：56 条
  - CASE-211：期望 CAMPAIGN_END_WITHOUT_RENEWAL；无经验 ABSTAIN；有经验 ABSTAIN
  - CASE-213：期望 CONTRACT_TERMINATION_WAVE；无经验 ABSTAIN；有经验 ABSTAIN
  - CASE-214：期望 PRIORITY_MIX_SHIFT；无经验 ABSTAIN；有经验 ABSTAIN
  - CASE-218：期望 NON_RENEWAL_AT_RISK；无经验 ABSTAIN；有经验 ABSTAIN
  - CASE-223：期望 RESOLUTION_QUALITY_DECLINE；无经验 ATTRIBUTE；有经验 ABSTAIN
  - CASE-227：期望 PRIORITY_MIX_SHIFT；无经验 ABSTAIN；有经验 ABSTAIN
  - CASE-229：期望 RESOLUTION_QUALITY_DECLINE；无经验 ABSTAIN；有经验 ABSTAIN
  - CASE-243：期望 RESOLUTION_QUALITY_DECLINE；无经验 ABSTAIN；有经验 ABSTAIN
  - CASE-244：期望 ONBOARDING_WAVE；无经验 ABSTAIN；有经验 ABSTAIN
  - CASE-251：期望 FW_RELEASE_REGRESSION；无经验 ABSTAIN；有经验 ABSTAIN
  - CASE-263：期望 NON_RENEWAL_AT_RISK；无经验 ABSTAIN；有经验 ATTRIBUTE
  - CASE-265：期望 ASSIGNEE_CAPACITY_OVERFLOW；无经验 ABSTAIN；有经验 ABSTAIN

## 边界

- locked_test 只用于验收，不参与制卡/调卡；本次未改题、未按结果追分。
- 结论只到整体方向；每机制仅 4 条，不对单个机制下强结论；无统计检验，不写“显著提升”。
- 无经验臂仅关闭经验来源；两臂同 prompt、同工具、同模型、同预算、同题、每条新上下文。

## 运行后注记（2026-12-22 00:10，lead 手工追加；不改上方机器生成数字）

- 本次是**预注册的探索性单轮**（`run_id=exp-20261221-235305-f78c08`，2026-12-22T00:08:48 完成，942.9s；并发 6、臂顺序按 case 交替；prompt hash `ea68c657…`）。`docs/项目二_经验回流60x2预注册_20261221.md` 已在运行前冻结。
- 配对结果：无经验命中、有经验未命中 4 条（CASE-261/385/400/410），反向 0 条；两臂各 7/60 生成草案，证据充分集覆盖均为 0；with_experience 的 `wrong_card_anchored_rate=10.0%`（6/60），无经验 naturally 0。精确 McNemar 双侧 p≈0.125（4 vs 0；仅描述性，样本/单轮不足以作显著性结论）。
- with_experience 的 60 张首卡中 25 张是目标机制；7 张有经验草案里 6 张首卡不是目标机制、且模型预测的是本轮返回的卡（错卡锚定）。average topcard expected 25/60；两臂都只有 3/60 题调用了超过一次 search_experience。
- **解释**：本轮没有观察到经验卡带来的提升；方向为负且出现错卡锚定，平均 token 还高 8,000（92,514 vs 84,514）。这与审查中的检索 top1=21/60（预检）、FW 初始 top3=0/4、错卡锚定风险一致。不能据此宣称“经验卡有害/无效”（单轮、无重复、无显著性、全 ATTRIBUTE、prompt/卡/预算耦合），但**没有证据支持正向提升**；不得改题/改卡/重跑挑好结果。
- 运行前 skipped 产物已保留：`eval/experience_skipped_{summary.json,report.md,metrics.jsonl}`；当前默认 `experience_*` 为本次正式完成的探索性对照（status=ok）。运行前锁定/预注册与审查记录为内部材料，未随公开版分发。
