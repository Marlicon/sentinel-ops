# sentinelops_data_v2 · 数据增强基线包（项目二）

- datasetVersion: `sentinelops_data_v2`；generatorVersion: `2.0.0`；randomSeed: `20261221`
- asOfDate: `2026-09-30`；业务事实窗口 `2025-07-01` ~ `2026-09-30`；baseline 与观察窗口均为 26 天
- 一条命令重建（sentinel-ops 根目录，PowerShell）:
  ```powershell
  python -X utf8 scripts/build_data_baseline_v2.py --out data/baseline_v2 --corpus-out corpus_v2
  ```
- 确定性检查：`python -X utf8 scripts/build_data_baseline_v2.py --out data/baseline_v2 --corpus-out corpus_v2 --check-determinism`
- 本包为**全部合成数据**；不复制/不改写 `data/baseline_v1`、`corpus/source`、`corpus/generated`、`data/runtime_v1`。

## 0. 对交接书口径矛盾的调整（必须读）

- 交接书 §5.1/§10.2 同时写“每机制 10 单因 + 6 双因（150 单 + 90 双）”和逐 split 明细“source 5 单+3 双 / dev 2+2 / locked 2+2”。两者不一致：后者相加为 **9 单 + 7 双/机制**。
- 本包采用逐 split 明细自洽口径：**每机制 9 单因 + 7 双因；全局 135 单因 + 105 双因；总 240**。source 120 (单60/双60)、dev 60 (单30/双30)、locked 60 (单30/双30)。
- 其余编号、15 机制、gen family 3/4/2/3/3、share 区间、outcomes 等按交接书执行；§10.2 的 “10+6” 行按本说明更新。

## 1. 实际规模

| 表 | 行数 | 说明 |
| --- | ---: | --- |
| enterprise_customer | 144 | 客户 144 = 6 行业×6 区域×4；保留 v1.1 前 72 家，新增 73–144 |
| product_package | 8 | 沿用 v1.1 8 个产品 |
| marketing_campaign | 118 | 基线 72 + 注入新增（活动结束/Promo 等场景） |
| user_account | 16 | 沿用 v1.1 16 个用户（含 2 管理员；无新 overlay 账号） |
| user_role | 2 | 沿用 v1.1 2 条 |
| customer_manager_assignment | 144 | 144 客户各 1 位经理（id 3..8，每人 24 家） |
| sales_lead | 1096 | 基线 864 条（每客户 6 条）+ 注入线索 |
| sales_order | 4173 | 基线 2880 条（每客户 20 条）+ 注入订单；24 份合同文档锚点订单/合同保留 v1.1 原号 |
| service_contract | 3021 | 基线 1728 条（与 APPROVED 订单 1:1）+ 注入合同；包含 24 个 v1.1 文档合同号 |
| service_ticket | 13209 | 基线 5760 条（每客户 40 张）+ 注入工单 |
| ticket_satisfaction | 4383 | 基线 2304 条（每客户 16 条，只挂 CLOSED）+ 注入评价 |
| agent_metric_daily | 1929692 | v1.1 同口径重算，含注入后全部业务事实 |
| agent_runtime_anomaly | 260 | 260 条（240 主 + 20 鲁棒性），运行态版无 GT |
| contract_document | 24 | 原样复制 v1.1：24 份 |
| contract_version | 37 | 原样复制 v1.1：37 个版本 |
| contract_clause | 5151 | 原样复制 v1.1：5151 条 |
| contract_sla_term | 259 | 原样复制 v1.1：259 行 |
| contract_penalty_tier | 148 | 原样复制 v1.1：148 行 |

- 总行数：**1,961,885**；SQLite 文件大小见 manifest。所有 v2 文件在新目录，未覆盖 v1.1。
- 运行环境：Python 3.12；仅用标准库（SQLite/Pydantic 非必需；合同层按 v1.1 纯文本复制）；无 MySQL 依赖，本轮未写入数据库。

## 2. 机制目录（15 个；全称/族/主指标/owner/SOP/推荐动作）

| mechanism_id | family | primary_metric | primary_metrics | owner | SOP | recommended action |
| --- | --- | --- | --- | --- | --- | --- |
| FW_RELEASE_REGRESSION | FIRMWARE_ONBOARDING | ticket_count | ticket_count | service-ops | SOP-FW-RELEASE | ACT_FW_VERSION_ROLLBACK |
| ONBOARDING_WAVE | FIRMWARE_ONBOARDING | ticket_count | ticket_count | service-ops | SOP-ONBOARDING | ACT_ONBOARDING_ENGINEER_ASSIST |
| CARE_CALLBACK_WAVE | FIRMWARE_ONBOARDING | ticket_count | ticket_count | service-ops | SOP-CALLBACK | ACT_CALLBACK_PLAYBOOK |
| ASSIGNEE_CAPACITY_OVERFLOW | SLA_BREACH | ticket_sla_breach_rate | ticket_sla_breach_rate | service-ops | SOP-SLA-REASSIGN | ACT_REASSIGN_BACKLOG |
| PRIORITY_MIX_SHIFT | SLA_BREACH | ticket_sla_breach_rate | ticket_sla_breach_rate | service-ops | SOP-SLA-TRIAGE | ACT_TRIAGE_HIGH_PRIORITY |
| CATEGORY_PROCESS_BOTTLENECK | SLA_BREACH | ticket_sla_breach_rate | ticket_sla_breach_rate | service-ops | SOP-SLA-PROCESS | ACT_PROCESS_APPROVAL_FASTLANE |
| RESOLUTION_QUALITY_DECLINE | SATISFACTION_DROP | ticket_satisfaction_avg | ticket_satisfaction_avg | service-ops | SOP-SATISFACTION-RECOVERY | ACT_QA_REPEAT_REPAIR |
| EXPECTATION_GAP_AFTER_CHANGE | SATISFACTION_DROP | ticket_satisfaction_avg | ticket_satisfaction_avg | service-ops | SOP-SATISFACTION-COMMS | ACT_EXPECTATION_COMMS |
| BACKLOG_WAIT_PENALTY | SLA_BREACH | ticket_satisfaction_avg | ticket_satisfaction_avg | service-ops | SOP-SATISFACTION-WAIT | ACT_WAIT_ESCALATION |
| CAMPAIGN_END_WITHOUT_RENEWAL | CAMPAIGN_EXPIRY | sales_order_count | sales_order_count | sales-ops | SOP-CAMPAIGN-HANDOFF | ACT_CAMPAIGN_SUCCESSOR |
| PROMO_TRAFFIC_SPILLOVER | CAMPAIGN_EXPIRY | ticket_count | ticket_count | service-ops | SOP-PROMO-SERVICE | ACT_PROMO_SERVICE_BRIDGE |
| LEAD_CHANNEL_DROUGHT | CAMPAIGN_EXPIRY | sales_order_count | sales_order_count | sales-ops | SOP-LEAD-ENGINE | ACT_REBUILD_LEAD_SOURCE |
| CONTRACT_EXPIRY_WAVE | CONTRACT_RISK | contract_expiring_amount | contract_expiring_amount, active_contract_amount | contract-ops | SOP-CONTRACT-RENEWAL | ACT_RENEWAL_OUTREACH |
| NON_RENEWAL_AT_RISK | CONTRACT_RISK | renewal_amount | renewal_amount, active_contract_amount, contract_expiring_amount | contract-ops | SOP-RENEWAL-OUTREACH | ACT_RENEWAL_SAVE_PLAY |
| CONTRACT_TERMINATION_WAVE | CONTRACT_RISK | active_contract_amount | active_contract_amount, renewal_amount | contract-ops | SOP-TERMINATION-SAVE | ACT_TERMINATION_SAVE |

- 族机制数：FIRMWARE_ONBOARDING 3 / SLA_BREACH 4 / SATISFACTION_DROP 2 / CAMPAIGN_EXPIRY 3 / CONTRACT_RISK 3。`BACKLOG_WAIT_PENALTY` 依 §4.1 跨族硬约束归 `SLA_BREACH`（因此 SLA 4 个、SAT 2 个）。
- `root_cause_label == mechanism_id`；`primary_metric` 为单值兼容字段，`primary_metrics` 为可判分主指标集合。合同三机制共享 contract_expiring_amount / active_contract_amount / renewal_amount 的主指标映射。

### 2.1 事件主指标 → 机制映射（每指标 ≥2 机制，无单射）

| 主指标 | 机制数 | 机制 | 族 |
| --- | ---: | --- | --- |
| active_contract_amount | 3 | CONTRACT_EXPIRY_WAVE, CONTRACT_TERMINATION_WAVE, NON_RENEWAL_AT_RISK | CONTRACT_RISK |
| contract_expiring_amount | 2 | CONTRACT_EXPIRY_WAVE, NON_RENEWAL_AT_RISK | CONTRACT_RISK |
| renewal_amount | 2 | CONTRACT_TERMINATION_WAVE, NON_RENEWAL_AT_RISK | CONTRACT_RISK |
| sales_order_count | 2 | CAMPAIGN_END_WITHOUT_RENEWAL, LEAD_CHANNEL_DROUGHT | CAMPAIGN_EXPIRY |
| ticket_count | 4 | CARE_CALLBACK_WAVE, FW_RELEASE_REGRESSION, ONBOARDING_WAVE, PROMO_TRAFFIC_SPILLOVER | CAMPAIGN_EXPIRY, FIRMWARE_ONBOARDING |
| ticket_satisfaction_avg | 3 | BACKLOG_WAIT_PENALTY, EXPECTATION_GAP_AFTER_CHANGE, RESOLUTION_QUALITY_DECLINE | SATISFACTION_DROP, SLA_BREACH |
| ticket_sla_breach_rate | 3 | ASSIGNEE_CAPACITY_OVERFLOW, CATEGORY_PROCESS_BOTTLENECK, PRIORITY_MIX_SHIFT | SLA_BREACH |

- `ticket_count` 跨族：2 个 family；`ticket_satisfaction_avg` 跨族：2 个 family（SAT + BACKLOG(SLA)）。
- `sales_amount_by_product` / `lead_conversion_rate` / `ticket_backlog_count` 只作联动/次指标，不作为任何 case 的主事件 metric（不产生单射主指标问题）。
- 实际上：`ticket_backlog_count` 为积压联动；`lead_conversion_rate` 为线索联动；`sales_amount_by_product` 与订单/活动联动。`primary_metrics` 集合与事件 metric 映射均在 manifest `distributions` 给出。

## 3. 拆分和设计分布

- split：`experience_source` 120、`dev` 60、`locked_test` 60、`test_robustness` 20。
- 单因/双因：{'single_cause': 135, 'dual_cause': 105}；每机制 9 单 + 7 双（source 5+3、dev 2+2、locked 2+2）。
- scope_style（主集）：{'single_scope': 60, 'compound_scope': 180}；每机制 single_scope 4、compound_scope 12。
- variant_axis 分布：{'dimension_mask': 48, 'companion_noise': 48, 'precedent_availability': 48, 'propagation_depth': 48, 'window_overlap': 48}；每机制每轴 ≥2。
- difficulty 分布：{'easy': 80, 'medium': 80, 'hard': 80}；每机制 easy/medium/hard 均出现。
- 双因主机制 share 分布：{0.7: 30, 0.65: 30, 0.75: 30, 0.8: 15}；次因 share = 1−主 share（0.20–0.35），causes 按 share 降序。
- 每机制覆盖区域数/行业数见 manifest `distributions.mechanism_region_industry_coverage`（均 ≥3）。
- 鲁棒性：8 NO_CAUSE（ABSTAIN）、6 AMBIGUOUS（CLARIFY，两个机制 share 0.5/0.5 且都真注入）、6 FALSE_PREMISE（FLAG_PREMISE；空切片/不存在实体/越界时间/维度不匹配/无评价样本/不存在 campaign 引用）。
- case_id 由固定 seed 对 CASE-201..440 全局随机洗牌；CASE-441..460 为鲁棒性专属编号。禁止把 case_id 当特征。
- `template_id` 240 个，每个只被 1 条 case 使用（机制+block 模板；block 唯一确定 split）→ source→locked 模板泄漏风险 0；详见 `eval/splits.json.template_usage`。

## 4. 异常窗口、注入与指标口径

- 26 天固定 block：`FIRST_BLOCK_START=2025-07-28`，block b 的 `window_start = 2025-07-28 + 26b 天`，`window_end = window_start+25 天`；基线窗口为紧邻前 26 天（block0 基线 2025-07-02..2025-07-27）。16 个 block 覆盖 2025-07-28 ~ 2026-09-16；主 case 事件窗口都不超过 as_of（FALSE_PREMISE 的 OUTSIDE_WINDOW 用例故意越界，属前提错误题）。
- 15 个机制在 block b 的 cell 索引 `(5b + 2*mech_idx) % 36`（CELLS=REGIONS 外层 × INDUSTRIES 内层，36 个）；同一 block 15 个 cell 互不相同，相邻 block 的 cell 集合不相交，使 compound scope 的基线/观察隔离。
- 主 case 注入只改业务事实：加/改工单、满意度、订单、合同、线索、活动。注入后由 `data_v1.metrics_v1.build_metric_rows`（v1.1 原函数、原口径）从业务表全量重算 `agent_metric_daily`；不使用旧 v1.1 异常 GT，不复用旧事件标签。
- 每机制 16 条 window 与 16 个 block 一一对应；source block 0–7、dev 8–11、locked 12–15；单/双因 block 固定（单因 {0,1,2,3,4,8,9,12,13}，双因 {5,6,7,10,11,14,15}）。
- 基线样本：SLA 机制在基线 cell 补 30（compound）/20（single）张正常已解决/关闭工单；满意度机制在基线 cell 补 20 条正常评分（均分约 3.3），避免基线分母过小；其余机制按需基线补正常活动订单/基线到期合同（见注入代码常量）。这些是背景样本，不带机制指纹、不写 GT。
- 合约机制时间口径：v1.1 `active_contract_amount` 按日快照、`TERMINATED` 永不计 active；因此 active 下降类异常以“baseline 内有效、观察窗已到期/未续约”的新增合同 + 观察窗 TERMINATED 证据实现（不改既有状态历史），`renewal_amount` 下降用“baseline 续约对 + 观察窗无新续约/终止阻断续约”实现。README 明确承认此口径边界；未伪造状态变更历史。
- 单维 scope：4/机制，从该 case 注入前固定的 cell 的 region 或 industry 切片中选取，且只换维度切片不换 cell；因邻近块自然波动使切片不满足方向时，改选同一 cell 的另一维切片（9 条在 `anomalies_v2.resolve_single_scopes` 记录：`CASE-285, CASE-418, CASE-391, CASE-322, CASE-313, CASE-274, CASE-205, CASE-412, CASE-213`；同一列表写入 `eval/splits.json.single_scope_resolved_alt`）。
- 单维 scope 的分布（≥4/机制）与 region/industry 覆盖见 `splits.json` / manifest。所有 scope 的 `allowedDimensions` 对该 metric 合法（DQ-57）。

### 4.1 证据充分集设计

- 充分集由注入计划在注入前/注入中直接生成（不是事后挑数据）：单因每 case 1–2 个 `primary_sufficient_sets`，每组 1–3 个真实 ref；双因另给 `secondary_sufficient_sets`；均满足“整组可断定对应机制、去一条不再充分”的语义（按机制证据规则构造：同固件版本多企业工单簇、回访词工单、同 assignee 超期、跨 assignee 高优超期、单类别流程词、重复报障低分、预期不符低分、等待/超期低分+对应工单、活动结束+活动单、活动权益单+订单、来源线索+基线单、到期合同簇、已到期无续约合同、TERMINATED 簇）。
- `support_refs` 是其他佐证（同为生成器真实写入；由注入函数留下的同类记录/订单/合同等）；`distractor_refs` 是注入前基础世界的自然记录（不在证据集里，且不满足机制规则）。
- ref 约定：`service_ticket#<ticket_no>`、`ticket_satisfaction#<ticket_no>`（用 ticket_no 而非 satisfaction id）、`sales_order#<order_no>`、`service_contract#<contract_no>`、`sales_lead#<id>`、`marketing_campaign#<id>`；全部存在于业务表，且在 corpus_v2 有 evidence_doc 可按 `provenance.ref` 精确回查。
- 证据统计：catalog rows 3935；唯一 ref 3898；primary sets 480；secondary sets 210；support refs 2145；distractor refs 240；有 primary/support/distractor 的 main case 数 240/240/240。
- NO_CAUSE / FALSE_PREMISE 无 causes，按定义无 sufficient set/support/distractor；AMBIGUOUS 的 `primary_sufficient_sets` / `secondary_sufficient_sets` 分别对应两个等权 cause，并另有 `evidence.ambiguous_sufficient_sets` 映射。

## 5. 经验 outcomes 参数（只对 experience_source 120 条）

- 行数：**1200** = 120 source case ×（1 推荐动作 + 1 错误动作）×5 trials。`dev`/`locked_test`/`test_robustness` 均 0 行 outcomes（DQ 验证）。
- 推荐动作 = 主机制 action；错误动作从其他机制推荐动作中选，排除本 case 所有 cause 的推荐动作（W=0）。
- `approved` ~ Bernoulli(0.90) 独立每次 trial；`coverage_share W = Σ share(c)`（仅当 action 在 cause 的 recommended_action_codes 中）。
- `p_success = 0.85*W`（推荐动作；单因 W=1 → 0.85；双因主因动作 W=0.65–0.80 → 0.5525–0.68；若某动作同时覆盖两因则 W=1 → 0.85）；错误动作 `p_success=0.12`。`success = approved ∧ Bernoulli(p_success)`；`metric_recovered == success`。
- 成功：recommended recovery_days 1–7，错误动作 8–21；失败 null。`satisfaction_delta` 成功 +0.2..+0.8、失败 −0.1..+0.05；`reopened` 成功 0.06、失败 0.30；`cost` = action_catalog.cost + U(−0.5,0.5)；`recorded_at=2026-12-21T00:00:00`。
- 实际结果：推荐动作 unconditional **0.715**（conditional approved 0.777，approved 0.920）；错误动作 unconditional **0.118**（conditional approved 0.131，approved 0.905）。
- 单因推荐 unconditional 0.832；双因推荐 unconditional 0.520（平均 W 0.700）。
- 字段：outcome_id, case_id, mechanism_id(主因), cause_ids, action_code, sop_ref(主因 SOP), is_recommended_action, trial_index, approved, success, metric_recovered, recovery_days, satisfaction_delta, reopened, cost, recorded_at, split, covered_cause_ids, coverage_share, p_success_parameter, approval_probability_parameter, parameters_version=outcomes_v2_params_20261221。

## 6. corpus_v2 结构与回查

- 目录：`corpus_v2/generated/corpus.jsonl`（统一 CorpusDoc 信封，可直接被检索读取）；`corpus_v2/generated/evidence_catalog.jsonl`（同 `data/baseline_v2/eval/evidence_catalog.jsonl` 的副本）；`corpus_v2/generated/corpus_stats.json`；`corpus_v2/README.md`；`corpus_v2/generated/determinism_check.json`（若以 --check-determinism 构建）。
- 文档计数：{'metric_def': 10, 'sop': 15, 'evidence_doc': 3898, 'anomaly_case': 260}；合计 4183 条。evidence_doc 3898 条覆盖 evidence catalog 的全部 3898 个唯一 ref；anomaly_case 260 条（含鲁棒性）；metric_def 10；sop 15。
- 证据文档的 `provenance.ref` 与 GT ref 完全一致，`kind=evidence_doc`；`fetch_evidence_doc` 的现有逻辑是按 kind+ref 精确匹配并返回 body/scope/provenance，因此与 corpus_v2 兼容（需由应用侧把 CORPUS_PATH 指向 corpus_v2/generated/corpus.jsonl；本任务不改后端/前端/评测 runner）。
- **防泄漏**：anomaly_case 的 title=`异常案例 CASE-xxx`、body=中性 symptom_text（仅 scope/指标/窗口/obs/base/dev/z）、keywords=case_id+metric_name+scope 值；payload 不含 GT、机制、模板 id、expected 证据。evidence_doc 是业务记录原文摘要，不含 mechanism_id/family/root_cause_text。metric_def/sop 卡正文也避开机制名/族名。DQ `leak_check` 对 evidence_doc/anomaly_case 的 title+body+keywords 做全量正则扫描（结果 0）。
- **未生成旧 `owner_policy`/`dimension_node` 卡**（交接书 §7 允许缺失）：新机制的 owner/SOP/动作/维度口径在 mechanism_catalog、action_catalog、metric_catalog、data_dictionary 与 SOP 卡中齐全；不复制旧族级卡避免旧标签污染。
- 证据文档正文含工单标题/描述、评价评论、订单/合同/线索/活动字段；不含手机号等联系人 PII（sales_lead 证据仅给 id/企业/来源/阶段/时间）。

## 7. 文件布局

```text
data/baseline_v2/
  sentinelops_data_v2.sqlite      18 表；含 v2 业务事实 + agent_metric_daily + agent_runtime_anomaly
  anomaly_events.jsonl            260 条含 GT（240 主 + 20 鲁棒性）
  runtime_anomalies.jsonl         260 条运行态（无 ground_truth、无 leakage_group）
  manifest.json / manifest.sha256 文件 hash、逐表校验、分布、证据/outcomes/corpus 摘要
  dq_report.json                  DQ 验收结果（全部通过）
  README.md                       本文件
  catalog/metric_catalog.json     10 指标，v1.1 同 ID/聚合/allowedDimensions；删掉旧规模硬编码
  catalog/data_dictionary.json    16 个 text2sql_allowed 表 + 关系 + 函数白名单，schema 同名同类型；版本标 v2、rowCount 已更新
  contract_files/                 37 份合同原文，原样复制自 v1.1
  eval/mechanism_catalog.json     15 机制（family/id/text/primary_metric(s)/owner/sop/actions/signals/evidence_rule/drill/cross_jump）
  eval/action_catalog.json        20 动作（15 推荐 + 5 跨机制错误动作）+ effects
  eval/splits.json                各 split case 列表、机制/split/单双因计数、模板映射与泄漏断言、鲁棒性分类
  eval/evidence_catalog.jsonl     ref/kind/mechanism_id/role/case_ids/key_attributes
  eval/experience_outcomes.jsonl  1200 行经验 outcomes
  eval/mechanism_aliases.json     机制/family 规范化别名
  corpus? -> 独立目录 corpus_v2/（不覆盖 corpus/）
```

- 本轮**未产出** `sql/` MySQL 导入包、`overlay/` 演示账号、旧 `owner_policy`/`dimension_node` 语料（交接书标注非强制/可复用）；本轮未写 MySQL（旧容器已停且不要求）。`agent_runtime_anomaly` 的 `enterprise_id` 统一为 0（平台级 scope，多企业切片无法归属单一企业；field NOT NULL 默认 0，不影响按 scope_json/metric 的查询）。

## 8. 与 v1.1 的差异 / 已知边界

- 客户 72→144，活动 54→72（另加注入活动），线索 216→864，订单 864→2880，合同 560→1728，工单 1728→5760，满意度 720→2304；18 表 schema、10 指标 ID/口径/聚合/allowedDimensions 兼容 v1.1。
- 合同文本层 5 表（24 文档/37 版本/5151 条款/259 SLA/148 罚档）与 `contract_files/` 原样复制 v1.1；`service_contract` 中保留 24 个文档合同号、同企业、同金额/日期/状态，`service_ticket.contract_id` 仍指向同企业合同（CONTRACT 文档合同可用 `service_contract.contract_no` 直接 join）。旧 v1.1 的 `contract_document` 有 24 行，v2 未增删。
- 旧 v1.1 的 `anomaly_events.jsonl` 50 条（含旧 GT）**不复用**；v2 anomaly_events 仅 260 条 CASE-201..460。`agent_runtime_anomaly.case_id` 与 v2 事件对齐；旧 v1.1 的 50 条不在 v2 里。
- `sales_order` 的 `PENDING_APPROVAL` 状态与 `service_contract` 仅对 APPROVED 1:1；CANCELLED 订单 version=2 等保持与 v1.1 相同约定。基线工单基线超期率 18.75%（每企业 6/32）；注入后全局超期率会变化（见 DQ/QC）。
- 指标口径的一个已知语义：`contract_expiring_amount` 是 daily stock 之和（26 日），不是单日快照；README 的数值是 window 内每日存量的和 / 天数平均。异常事件的 `observed_value`/`baseline_value` 是该窗口内按 `metric` 聚合（SUM 指标求和、AVG 指标取所有行均值），z 分基于窗口与基线逐日序列（sum daily/avg daily）。
- 所有异常 case 幅度由注入校准：主 case |deviation_ratio|≥0.10 且方向与机制一致（DQ-59）；不强求所有联动指标同向，因为自然背景和多个注入机制可能叠加。
- **`NON_RENEWAL_AT_RISK` 的证据语义边界**：合同表无 parent/续签链字段，`non_renewal_gap` 以「观察窗开始前已到期（end_date 早于 window_start、status=EXPIRED）的合同簇」与「窗口内新到期/即将到期簇」（`CONTRACT_EXPIRY_WAVE`）的形态差异作为可判别指纹；`contract_expiring_amount` 事件上 NON_RENEWAL 的充分集是该到期簇（每组 2 份、共 2 组；同案 expiring 簇转 support），EXPIRY 的充分集才是 expiring 簇。实测：充分集里的 80 份 no-successor 证据合同中，70 份（87.5%）仍能在合同表查到同企业、`end_date+1..+30` 天内开始的后续合同（剔除同 case expiring-spike 簇后仍约 60/80，随剔除口径 60–61；其中 51/80 来自基础世界旧合同；9 份仅有同 case expiring-spike 后继）；因此“到期后 30 天该企业全局零新签”并非逐份严格成立，nos 是构造的“已到期、未配续约对”证据，不是全表硬约束。DQ 断言证据真实存在、ref 合法、与机制映射一致，不断言该全局零新签条件。
- **证据语义边界（否定式条件）**：部分机制 `evidence_rule` 中的“无续接活动 / 无新线索”“不是同企业正常续约”等表述是对相对缺口/下降的语义描述，不是数据层的严格零值条件（基础世界订单/线索较密：实测 CAMPAIGN_END 证据范围窗口内仍可见同产品其他活动订单；LEAD 证据范围窗口内仍有同范围基线订单，约半数 16/32 组在同 scope+同 source 下仍能查到新线索）。充分集的可判别正向指纹是：活动 `ENDED` 且 `end_at` 紧邻窗口前 + 活动期关联订单；基线期 `sales_lead.source` 线索簇 + 同范围基线订单 + 观察窗缺口；`NON_RENEWAL` 则为窗口前到期簇。DQ 对证据的断言是 ref 真实、角色/映射一致、可回查，不把否定式条件当硬判据。
- `corpus_v2` 的 `sop` 卡（15 张，含 SOP 编号/责任团队/推荐动作名）与 `metric_def` 卡不写机制 id/族名/根因文本，但 SOP 编号/动作名本身带处置语义（如 `SOP-FW-RELEASE` / 「回滚问题固件版本」）。若应用侧把 SOP 卡与 evidence 卡放入同一归因检索池，可能构成处置提示；建议按有/无经验实验设计只在处置/经验阶段使用 SOP 卡，或从纯归因证据池过滤（本包“防泄漏”断言针对 title/body/keywords 的标签泄漏，见 DQ-88/89/90）。
- **集成注意（`eval_guard` 不是检索正文，但整包回传模型会泄题）**：`anomaly_case` 的 `eval_guard.leakage_group` / `root_cause_family` 对 260 条分别等于机制/族（供检索过滤/留出），`payload` 也含 `split`/`difficulty_tier`/`variant_axis` 等评测元数据；这些字段不在 `title`/`body`/`keywords` 里，DQ 的防泄漏断言（DQ-88/89/90）也只覆盖 `title`/`body`/`keywords` 与 `payload` 的答案文本。若应用侧把整个 CorpusDoc（含 `eval_guard`）回传给模型，会泄漏答案。**检索返回请用白名单**（`id`/`kind`/`title`/`body`/`keywords`/`scope`/`provenance`），或在入库前抹掉 `eval_guard.leakage_group`、`eval_guard.root_cause_family`。
- 本包不包含经验卡结论；outcomes 为独立 trial 模拟数据，仅由应用侧统计生成经验卡。

## 9. 复跑与依赖

- 仅依赖 Python 3.12 标准库 + 本仓库 `scripts/data_v1`（只读）与 `scripts/data_v2`；不需要 MySQL。
- 重建会重写 `data/baseline_v2` 与 `corpus_v2`；**不会**触碰 v1.1 / 旧 corpus / runtime_v1。
- DQ 检查项全列于 `dq_report.json`；`manifest.json` 的 `adjustments` 列出本包相对交接书的口径调整与实现说明。

## 10. 动作与机制映射

| mechanism_id | expected_actions | expected_owner | expected_sop |
| --- | --- | --- | --- |
| FW_RELEASE_REGRESSION | ACT_FW_VERSION_ROLLBACK | service-ops | SOP-FW-RELEASE |
| ONBOARDING_WAVE | ACT_ONBOARDING_ENGINEER_ASSIST | service-ops | SOP-ONBOARDING |
| CARE_CALLBACK_WAVE | ACT_CALLBACK_PLAYBOOK | service-ops | SOP-CALLBACK |
| ASSIGNEE_CAPACITY_OVERFLOW | ACT_REASSIGN_BACKLOG | service-ops | SOP-SLA-REASSIGN |
| PRIORITY_MIX_SHIFT | ACT_TRIAGE_HIGH_PRIORITY | service-ops | SOP-SLA-TRIAGE |
| CATEGORY_PROCESS_BOTTLENECK | ACT_PROCESS_APPROVAL_FASTLANE | service-ops | SOP-SLA-PROCESS |
| RESOLUTION_QUALITY_DECLINE | ACT_QA_REPEAT_REPAIR | service-ops | SOP-SATISFACTION-RECOVERY |
| EXPECTATION_GAP_AFTER_CHANGE | ACT_EXPECTATION_COMMS | service-ops | SOP-SATISFACTION-COMMS |
| BACKLOG_WAIT_PENALTY | ACT_WAIT_ESCALATION | service-ops | SOP-SATISFACTION-WAIT |
| CAMPAIGN_END_WITHOUT_RENEWAL | ACT_CAMPAIGN_SUCCESSOR | sales-ops | SOP-CAMPAIGN-HANDOFF |
| PROMO_TRAFFIC_SPILLOVER | ACT_PROMO_SERVICE_BRIDGE | service-ops | SOP-PROMO-SERVICE |
| LEAD_CHANNEL_DROUGHT | ACT_REBUILD_LEAD_SOURCE | sales-ops | SOP-LEAD-ENGINE |
| CONTRACT_EXPIRY_WAVE | ACT_RENEWAL_OUTREACH | contract-ops | SOP-CONTRACT-RENEWAL |
| NON_RENEWAL_AT_RISK | ACT_RENEWAL_SAVE_PLAY | contract-ops | SOP-RENEWAL-OUTREACH |
| CONTRACT_TERMINATION_WAVE | ACT_TERMINATION_SAVE | contract-ops | SOP-TERMINATION-SAVE |

- 5 个通用错误动作（不推荐给任何机制）：`ACT_RESTART_ALL_SERVICES`、`ACT_BULK_DISCOUNT`、`ACT_MASS_TICKET_CLOSE`、`ACT_PUBLIC_ANNOUNCEMENT`、`ACT_MANAGER_REASSIGN`。outcomes 的错误动作取自其他机制的推荐动作（W=0），与这 5 个通用动作一起构成 action_catalog 全量 20 个 code。
