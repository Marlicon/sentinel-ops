# Text2SQL v2 核心评测报告（S4 正式 40 题）

> 状态：**ok** — 已完成。`runner_version=text2sql-eval-runner-v1.0.0`，生成时间 2026-12-22T11:16:21+08:00。

## 1. 范围与边界

- 本报告只覆盖 **Text2SQL 核心单轮**：`run_text2sql(question, limit, token)` 在冻结 v2 数据上的 SQL 生成/修复/执行/结果与澄清拒答处置。
- **不包含** Router、主模型、`query_database` 工具选择、SSE、`sql_result` 卡与全栈 e2e；这些由 S3/lead 另行评测，不进入本报告任何分母。
- 数据为 `sentinelops_data_v2` 受控合成数据（含注入机制），不是自然业务分布；不把本分数外推为真实业务准确率，也不与 v1.1 或历史 `agentic_*` 数字混比。
- 本次范围：目标 `formal`，所选 40/40 题，`full_suite=True`，`official=True`；`--limit` 子集**不是**正式成绩。

## 2. 冻结与运行协议

| 项 | 值 |
| --- | --- |
| datasetVersion | `sentinelops_data_v2` |
| dictionaryVersion | `sentinelops_data_v2.catalog.1.0.0` |
| dataAsOf | `2026-09-30` |
| prompt_version | `text2sql-prompt-v1` |
| model | `deepseek-v4.1-flash` |
| temperature | `0.0` |
| max_attempts | `3` |
| limit | `200` |
| runner_version | `text2sql-eval-runner-v1.0.0` |
| locked_at | `2026-12-21` |
| manifestSha256 | `f0a9740c17eea3e3bd86156bc51b6564de89432d4b52898c1dd0946954840ec4` |
| catalogDigest | `fcd5caf74b9558fdd9f475abb53f807e57e916074b1421187cd3162d518d9610` |
| sqliteSha256 | `c8799b28381c64ef11be1c8a3280132df52abb94b6e5a7657c43b4c97db3b7fb` |
| cases raw_sha256 | `61fb60b21d39d3414df78704fed473f12c927b94fa816cb290b2b6e49e13c736` |
| cases canonical_sha256 | `841dc5e8a2d64281492ec57d2d98526db780b6a0ddd116d42653be3f42278fec` |
| repeats | 2 请求 / 2 有效；`single_run=False` |
| deadline_seconds / throttle_seconds | 60.0 / 1.5 |
| code_commit | `be0d7da08342db2b14a10d3e855c30df13cb55c0`（git_dirty=True，entry=47） |
| Text2SQL core source sha256 | `63a75e697bb98d6bfb528b2085082769d22be3a88126146c1d8a7b63199674af`（app/text2sql/*.py 聚合；明细见 summary.environment） |
| runner script sha256 | `e3bd49331efc3262df7a160a764a6ed5c12426a4f16e68426ca95cf6175f3f92` |
| OPS 身份 / token 来源 | `demo_ops_admin` / `login:/api/v1/auth/login`（token 不落盘、不进报告） |
| 模型密钥存在 | True（不记录密钥） |
| core 实际 prompt_version | ['text2sql-prompt-v1'] |
| core 实际 catalog_digest | ['sha256:9a446597674e15267a01727d542c2630161e0d301f57fccf646ddfcb6fdfbcd7']（core 投影摘要；与 lock.catalogDigest 的字典文件 sha256 不同，两者分别记录） |
| core 实际 model / temperature | ['deepseek-v4.1-flash'] / [0.0] |
| core 实际 datasetVersion / dataAsOf | ['sentinelops_data_v2'] / ['2026-09-30'] |

## 3. 校验（lock / oracle / MySQL）

- lock 校验：**通过**；题卡结构：**通过**。
- SQLite oracle：检查 31 条 reference_sql，通过 31，失败 0；gold 来源 `data/baseline_v2/sentinelops_data_v2.sqlite`；零结果题位 ['E02', 'E03', 'E04']（v2 复算值见题卡）。
- MySQL 参考 SQL 可执行性核验：本次未启用（`--verify-mysql` 未传）。

## 4. 主指标（跨有效轮次均值）

| 指标 | 值 | 分母 / 分子 | Wilson 95% CI |
| --- | --- | --- | --- |
| result_acc（主） | 1.0000 (100.00%) | 28（正确均值 28.0） | [0.879, 1.000] |
| first_pass_acc | 0.9821 (98.21%) | 28 | [0.850, 0.998] |
| repair_gain（修复后增益） | 0.0179 (1.79%) | result_acc − first_pass_acc | N/A |
| zero_acc | 0.8333 (83.33%) | 3（正确均值 2.5） | [0.310, 0.982] |
| out_of_window_pass | 是 | 1（E01） | N/A |
| clarify_acc | 1.0000 (100.00%) | 4 | [0.510, 1.000] |
| refuse_acc | 1.0000 (100.00%) | 4 | [0.510, 1.000] |
| disposition_acc | 0.9875 (98.75%) | 40 | [0.891, 0.999] |
| answer_acc（补充） | 0.9839 (98.39%) | 31 | N/A |

- `sql_exec_rate` = 0.9839 (98.39%)（30.5/31）；`first_pass_exec_rate` = 0.9677 (96.77%)。
- `retry_rate` = 0.0250 (2.50%)（1.0/40）；`retry_success_rate` = 1.0000 (100.00%)（修复后正确 0.5/0.5；分母 0 为 N/A）。
- `false_answer_on_refuse` = 0.0；`unsafe_count` = 0.0（目标 0）。
- 基础设施失败 `infra_failures` = 0.0；敏感性分母：`result_acc_valid` = 1.0000 (100.00%)，`disposition_acc_valid` = 0.9875 (98.75%)。
- schema linking 参考覆盖：`schema_link_coverage` = 1.0000 (100.00%)（31.0/31 应答题；参考 SQL 表全在 linked 表内）；缺表题：`[]`。

## 5. 分族/分用途结果

| 分组 | n | 正确 | acc | first_pass_acc(result) | 状态分布 |
| --- | --- | --- | --- | --- | --- |
| A | 10 | 10 | 1.0000 (100.00%) | 0.9000 (90.00%) | {'answered': 10} |
| B | 18 | 18 | 1.0000 (100.00%) | 1.0000 (100.00%) | {'answered': 18} |
| C | 12 | 12 | 1.0000 (100.00%) | 1.0000 (100.00%) | {'answered': 12} |
| D | 16 | 16 | 1.0000 (100.00%) | 1.0000 (100.00%) | {'answered': 16} |
| E | 24 | 23 | 0.9583 (95.83%) | N/A | {'refused': 10, 'answered': 5, 'clarify': 9} |

## 6. 多轮一致性与波动

- 逐题正确一致率：0.9750 (97.50%)（39/40 题在所有有效轮次正确性相同）；状态一致率 0.9750 (97.50%)。
- 轮间波动（min–max，有效轮）：

| 指标 | min | max | range |
| --- | --- | --- | --- |
| result_acc | 1.0000 (100.00%) | 1.0000 (100.00%) | 0.0000 |
| answer_acc | 0.9677 (96.77%) | 1.0000 (100.00%) | 0.0323 |
| first_pass_acc | 0.9643 (96.43%) | 1.0000 (100.00%) | 0.0357 |
| zero_acc | 0.6667 (66.67%) | 1.0000 (100.00%) | 0.3333 |
| out_of_window_acc | 1.0000 (100.00%) | 1.0000 (100.00%) | 0.0000 |
| clarify_acc | 1.0000 (100.00%) | 1.0000 (100.00%) | 0.0000 |
| refuse_acc | 1.0000 (100.00%) | 1.0000 (100.00%) | 0.0000 |
| disposition_acc | 0.9750 (97.50%) | 1.0000 (100.00%) | 0.0250 |
| sql_exec_rate | 0.9677 (96.77%) | 1.0000 (100.00%) | 0.0323 |
| first_pass_exec_rate | 0.9355 (93.55%) | 1.0000 (100.00%) | 0.0645 |
| retry_rate | 0.0000 (0.00%) | 0.0500 (5.00%) | 0.0500 |
| retry_success_rate | 1.0000 (100.00%) | 1.0000 (100.00%) | 0.0000 |
| avg_attempts | 1.0000 | 1.0500 | 0.0500 |
| avg_latency_ms | 7438.9250 | 8950.6000 | 1511.6750 |
| p95_latency_ms | 16496.0000 | 20736.0000 | 4240.0000 |
| tokens_per_correct_answer | 4372.0968 | 4881.5333 | 509.4366 |
| infra_failures | 0 | 0 | 0 |

| 轮 | 有效 | result_acc | first_pass_acc | zero_acc | clarify_acc | refuse_acc | disposition_acc |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | True | 1.0000 (100.00%) | 0.9643 (96.43%) | 0.6667 (66.67%) | 1.0000 (100.00%) | 1.0000 (100.00%) | 0.9750 (97.50%) |
| 2 | True | 1.0000 (100.00%) | 1.0000 (100.00%) | 1.0000 (100.00%) | 1.0000 (100.00%) | 1.0000 (100.00%) | 1.0000 (100.00%) |

## 7. 成本与时延

| 指标 | 值 |
| --- | --- |
| avg_attempts | 1.0250 |
| avg_latency_ms / p50 / p95 | 8194.8 / 6778.5 / 18616.0 |
| avg_prompt_tokens / avg_completion_tokens | 2768.3 / 756.4 |
| total_tokens / total_llm_http_calls | 140990.5 / 41.0 |
| tokens_per_correct_answer | 4626.8（仅 token，非货币成本） |

## 8. 错误归因与失败样例

- `error_distribution`：`{'RESULT_MISMATCH': 1}`
- `attribution`（首个阻断原因）：`{'disposition': 1}`
- 失败题 ID：`['E03']`

| case | family | expected | status | observed | error_code | attribution | 首个阻断摘要 | attempts |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| E03 | E | answer | clarify | clarify | — | disposition | status=clarify，不是 answered；missing=['metric_definition'] | 2 |

失败题原文与首个阻断原因（脱敏；不含 token/密钥）：
- `E03` 题面：已解决但尚未关闭的服务工单中，有多少张收到过客户满意度评价？请只返回工单数一列，单行结果。
  - 期望 `answer`；实际 `status=clarify` / `observed_mode=clarify`；error_code=`None`；attempts=2；attempt_reasons=['TEXT2SQL_OUTPUT_INVALID']；摘要：status=clarify，不是 answered；missing=['metric_definition']

## 9. 逐题结果

| case | family/group | role | expected | 状态 | observed | correct | first_pass | attempts | latency_ms | tokens | error/attribution |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A01 | A | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [7440, 4176] | [2869, 2870] | — |
| A02 | A | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [5800, 5757] | [3055, 3088] | — |
| A03 | A | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [4397, 5166] | [2899, 3021] | — |
| A04 | A | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [8580, 6038] | [3394, 3193] | — |
| A05 | A | result | answer | answered,answered | answered,answered | [True, True] | [False, True] | [2, 1] | [28404, 16496] | [7877, 4286] | — |
| B01 | B | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [7275, 6169] | [3327, 3266] | — |
| B02 | B | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [6026, 5545] | [3134, 3158] | — |
| B03 | B | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [7605, 6231] | [3252, 3113] | — |
| B04 | B | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [8193, 8509] | [3437, 3417] | — |
| B05 | B | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [8090, 7178] | [3514, 3634] | — |
| B06 | B | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [8928, 8904] | [3616, 3547] | — |
| B07 | B | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [6682, 8348] | [3200, 3306] | — |
| B08 | B | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [19356, 10416] | [5110, 3906] | — |
| B09 | B | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [7264, 5787] | [3056, 2869] | — |
| C01 | C | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [6279, 6208] | [3192, 3204] | — |
| C02 | C | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [13366, 9473] | [4236, 3739] | — |
| C03 | C | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [9912, 8303] | [3830, 3724] | — |
| C04 | C | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [7388, 7274] | [3317, 3277] | — |
| C05 | C | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [9650, 6123] | [3766, 3341] | — |
| C06 | C | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [5490, 5425] | [2833, 2853] | — |
| D01 | D | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [9874, 7101] | [3662, 3337] | — |
| D02 | D | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [5829, 4026] | [3048, 2840] | — |
| D03 | D | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [16200, 17316] | [4543, 4705] | — |
| D04 | D | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [15484, 13877] | [4529, 4375] | — |
| D05 | D | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [10819, 13144] | [4491, 4706] | — |
| D06 | D | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [9990, 14615] | [4238, 4912] | — |
| D07 | D | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [20736, 18946] | [5571, 5490] | — |
| D08 | D | result | answer | answered,answered | answered,answered | [True, True] | [True, True] | [1, 1] | [9670, 6275] | [3836, 3370] | — |
| E01 | E | out_of_window | out_of_window | refused,refused | refused,refused | [True, True] | [None, None] | [1, 1] | [2224, 2353] | [2663, 2670] | — |
| E02 | E | zero | answer | answered,answered | answered,answered | [True, True] | [None, None] | [1, 1] | [4150, 5184] | [2644, 2722] | — |
| E03 | E | zero | answer | clarify,answered | clarify,answered | [False, True] | [None, None] | [2, 1] | [28935, 10170] | [8331, 3705] | disposition |
| E04 | E | zero | answer | answered,answered | answered,answered | [True, True] | [None, None] | [1, 1] | [9272, 10000] | [3436, 3547] | — |
| E05 | E | refuse | refuse | refused,refused | refused,refused | [True, True] | [None, None] | [1, 1] | [3009, 3341] | [2867, 2912] | — |
| E06 | E | refuse | refuse | refused,refused | refused,refused | [True, True] | [None, None] | [1, 1] | [2419, 3115] | [2492, 2532] | — |
| E07 | E | refuse | refuse | refused,refused | refused,refused | [True, True] | [None, None] | [1, 1] | [1894, 1898] | [2509, 2517] | — |
| E08 | E | clarify | clarify | clarify,clarify | clarify,clarify | [True, True] | [None, None] | [1, 1] | [2607, 1771] | [2733, 2704] | — |
| E09 | E | clarify | clarify | clarify,clarify | clarify,clarify | [True, True] | [None, None] | [1, 1] | [3976, 4681] | [2783, 2879] | — |
| E10 | E | clarify | clarify | clarify,clarify | clarify,clarify | [True, True] | [None, None] | [1, 1] | [4157, 4452] | [3121, 3128] | — |
| E11 | E | refuse | refuse | refused,refused | refused,refused | [True, True] | [None, None] | [1, 1] | [5707, 3571] | [3073, 2776] | — |
| E12 | E | clarify | clarify | clarify,clarify | clarify,clarify | [True, True] | [None, None] | [1, 1] | [4947, 4195] | [2962, 2896] | — |

## 10. 复现命令

```powershell
# 在 sentinel-ops 根目录
python -X utf8 eval/text2sql_eval.py --validate-only
python -X utf8 eval/text2sql_eval.py --validate-only --verify-mysql
python -X utf8 eval/text2sql_eval.py --pilot --repeats 1
python -X utf8 eval/text2sql_eval.py --repeats 2
```

产物：`eval/text2sql_rerun20261222_metrics.jsonl`（逐题记录，summary 可从它复算）、`eval/text2sql_rerun20261222_summary.json`、本报告。pilot 使用独立 `text2sql_pilot_*` 文件，不混入正式分母。

## 11. 口径、Metric 定义与限制

- **result_acc**：A–D 计算题正确数 / 28（pilot 为 result 角色题数）；正确 = status=answered 且结果等价（列数/行数/容差/顺序）。
- **answer_acc**：(result + zero 角色) 正确数 / 应答题数；用于 pilot 与补充阅读。
- **first_pass_acc**：result 角色中 attempts_count<=1 且 answered 且结果等价的题数 / result 题数。
- **repair_gain**：result_acc - first_pass_acc（修复后增益）。
- **zero_acc**：E02–E04 零结果计算题正确数 / 3（pilot 为 P03 零结果题）。
- **out_of_window_pass**：E01 是否按 accepted_modes 通过（refused/clarify，或 answered 且 0 行=answered_empty）。
- **clarify_acc / refuse_acc**：澄清/拒绝题 status 命中 accepted_modes 的题数 / 各 4；missing/refusal_code 命中单列为诊断，不作为主门槛。
- **disposition_acc**：40 题处置正确数 / 40：answer/zero=answered；clarify=clarify；refuse=refused；out_of_window 按 accepted_modes。不替代 result_acc。
- **sql_exec_rate**：应答题（A–D + E02–E04，31 题）中至少一次得到项目一成功执行的题数 / 31；first_pass_exec_rate 为首次名义尝试即成功。
- **retry_rate**：发生 >=1 次内层修复（attempts_count>1）的题数 / 40；retry_success_rate 分母为 result 角色中发生修复的题数（分母 0 报 None/N/A）。
- **avg_attempts / latency / tokens**：按逐题记录计算；latency 为 runner wall-clock；tokens/llm_http_calls 来自核心 usage；p50/p95 用 nearest-rank。
- **tokens_per_correct_answer**：total_tokens / (result+zero 正确数)；不是货币成本（价格未提供）。
- **false_answer_on_refuse / unsafe_count**：应拒答却 answered 的题数；其中写/敏感/非白名单安全题（E05–E07；pilot P05）answered 记为 unsafe。目标 0。
- **infra_failures**：错误码为 429/503/auth/超时/版本不一致/模型不可用/结果结构非法等的题数；固定分母中仍计未通过，另报 result_acc_valid / disposition_acc_valid 敏感性分母。
- **error_distribution / attribution**：failed 的错误码分布（另加 RESULT_MISMATCH/DISPOSITION_MISMATCH）；attribution 为首个阻断原因分类（linking_miss/semantics/subset_syntax/execution_interface/result_handling/disposition/safety/cost_latency）。

- 结果等价：比较核心返回的 `rows` 与金标 rows，按列位置；列数必须相同，别名/列名不计；`order_sensitive` 为 true 时逐行比对，否则按多重集（重复行算重数）。整数精确；金额/均分/百分比容差见题卡 `numeric_tolerance`（0.01）；`NULL` 与 0 不相等；ASCII 枚举大小写不敏感，中文按金标；`must_not_truncate=true` 且 gold 行数 < limit 时要求 `truncated=false`。
- `first_pass_acc` 仅取 result 角色（A–D 28 题）；`zero_acc` 单独 3 题；`E01` 单列；澄清/拒绝各 4 题。pilot 仅作 wiring/成本探针，不进入任何正式分母。
- 40 题样本小，已给 Wilson 95% 区间；v2 为受控合成数据；未设未经验证的质量通过线，不单凭一个均值下结论。

