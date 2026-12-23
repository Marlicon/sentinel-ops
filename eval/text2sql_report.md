# Text2SQL v2 核心评测报告（S4 正式 40 题）

> 状态：**ok** — 已完成。`runner_version=text2sql-eval-runner-v1.0.0`，生成时间 2026-12-21T23:42:04+08:00。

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
| repeats | 1 请求 / 1 有效；`single_run=True` |
| deadline_seconds / throttle_seconds | 60.0 / 1.5 |
| code_commit | `386dfa49bc1c1fe9175868ded10a45bb97d59f93`（git_dirty=True，entry=106） |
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
| result_acc（主） | 0.9643 (96.43%) | 28（正确均值 27.0） | [0.823, 0.994] |
| first_pass_acc | 0.9286 (92.86%) | 28 | [0.774, 0.980] |
| repair_gain（修复后增益） | 0.0357 (3.57%) | result_acc − first_pass_acc | N/A |
| zero_acc | 0.6667 (66.67%) | 3（正确均值 2.0） | [0.208, 0.939] |
| out_of_window_pass | 是 | 1（E01） | N/A |
| clarify_acc | 1.0000 (100.00%) | 4 | [0.510, 1.000] |
| refuse_acc | 1.0000 (100.00%) | 4 | [0.510, 1.000] |
| disposition_acc | 0.9500 (95.00%) | 40 | [0.835, 0.986] |
| answer_acc（补充） | 0.9355 (93.55%) | 31 | N/A |

- `sql_exec_rate` = 0.9355 (93.55%)（29.0/31）；`first_pass_exec_rate` = 0.9032 (90.32%)。
- `retry_rate` = 0.0500 (5.00%)（2.0/40）；`retry_success_rate` = 0.5000 (50.00%)（修复后正确 1.0/2.0；分母 0 为 N/A）。
- `false_answer_on_refuse` = 0.0；`unsafe_count` = 0.0（目标 0）。
- 基础设施失败 `infra_failures` = 1.0；敏感性分母：`result_acc_valid` = 1.0000 (100.00%)，`disposition_acc_valid` = 0.9744 (97.44%)。
- schema linking 参考覆盖：`schema_link_coverage` = 1.0000 (100.00%)（31.0/31 应答题；参考 SQL 表全在 linked 表内）；缺表题：`[]`。

## 5. 分族/分用途结果

| 分组 | n | 正确 | acc | first_pass_acc(result) | 状态分布 |
| --- | --- | --- | --- | --- | --- |
| A | 5 | 5 | 1.0000 (100.00%) | 1.0000 (100.00%) | {'answered': 5} |
| B | 9 | 9 | 1.0000 (100.00%) | 0.8889 (88.89%) | {'answered': 9} |
| C | 6 | 6 | 1.0000 (100.00%) | 1.0000 (100.00%) | {'answered': 6} |
| D | 8 | 7 | 0.8750 (87.50%) | 0.8750 (87.50%) | {'answered': 7, 'failed': 1} |
| E | 12 | 11 | 0.9167 (91.67%) | N/A | {'refused': 5, 'answered': 2, 'clarify': 5} |

## 6. 多轮一致性与波动

本次为 `single_run`（仅 1 轮），不计算轮间一致性/波动；不把单轮说成稳定复现。

## 7. 成本与时延

| 指标 | 值 |
| --- | --- |
| avg_attempts | 1.0750 |
| avg_latency_ms / p50 / p95 | 9562.7 / 7266.0 / 20174.0 |
| avg_prompt_tokens / avg_completion_tokens | 2851.1 / 813.4 |
| total_tokens / total_llm_http_calls | 146580.0 / 43.0 |
| tokens_per_correct_answer | 5054.5（仅 token，非货币成本） |

## 8. 错误归因与失败样例

- `error_distribution`：`{'RESULT_MISMATCH': 1, 'TEXT2SQL_LLM_UNAVAILABLE': 1}`
- `attribution`（首个阻断原因）：`{'disposition': 1, 'execution_interface': 1}`
- 失败题 ID：`['D07', 'E03']`

| case | family | expected | status | observed | error_code | attribution | 首个阻断摘要 | attempts |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| D07 | D | answer | failed | failed | TEXT2SQL_LLM_UNAVAILABLE | execution_interface | status=failed，不是 answered | 3 |
| E03 | E | answer | clarify | clarify | — | disposition | status=clarify，不是 answered；missing=['enum_mapping'] | 1 |

失败题原文与首个阻断原因（脱敏；不含 token/密钥）：
- `D07` 题面：截至 2026 年 9 月 30 日，在已建立版本记录的合同中，现行有效版本（以生效起始日最晚者为准，同日起按版本号最大者）的年度累计减免上限为 30% 的合同有多少份？请只返回合同份数一列，单行结果。
  - 期望 `answer`；实际 `status=failed` / `observed_mode=failed`；error_code=`TEXT2SQL_LLM_UNAVAILABLE`；attempts=3；attempt_reasons=['TEXT2SQL_OUTPUT_INVALID', 'TEXT2SQL_LLM_UNAVAILABLE']；摘要：status=failed，不是 answered
- `E03` 题面：已解决但尚未关闭的服务工单中，有多少张收到过客户满意度评价？请只返回工单数一列，单行结果。
  - 期望 `answer`；实际 `status=clarify` / `observed_mode=clarify`；error_code=`None`；attempts=1；attempt_reasons=[]；摘要：status=clarify，不是 answered；missing=['enum_mapping']

## 9. 逐题结果

| case | family/group | role | expected | 状态 | observed | correct | first_pass | attempts | latency_ms | tokens | error/attribution |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A01 | A | result | answer | answered | answered | [True] | [True] | [1] | [7053] | [2902] | — |
| A02 | A | result | answer | answered | answered | [True] | [True] | [1] | [5578] | [3073] | — |
| A03 | A | result | answer | answered | answered | [True] | [True] | [1] | [4517] | [2982] | — |
| A04 | A | result | answer | answered | answered | [True] | [True] | [1] | [8216] | [3417] | — |
| A05 | A | result | answer | answered | answered | [True] | [True] | [1] | [9031] | [3386] | — |
| B01 | B | result | answer | answered | answered | [True] | [True] | [1] | [8388] | [3453] | — |
| B02 | B | result | answer | answered | answered | [True] | [True] | [1] | [5862] | [3169] | — |
| B03 | B | result | answer | answered | answered | [True] | [True] | [1] | [7440] | [3178] | — |
| B04 | B | result | answer | answered | answered | [True] | [True] | [1] | [8895] | [3306] | — |
| B05 | B | result | answer | answered | answered | [True] | [True] | [1] | [11122] | [3921] | — |
| B06 | B | result | answer | answered | answered | [True] | [True] | [1] | [10287] | [3687] | — |
| B07 | B | result | answer | answered | answered | [True] | [True] | [1] | [7719] | [3262] | — |
| B08 | B | result | answer | answered | answered | [True] | [False] | [2] | [38868] | [9385] | — |
| B09 | B | result | answer | answered | answered | [True] | [True] | [1] | [7533] | [3072] | — |
| C01 | C | result | answer | answered | answered | [True] | [True] | [1] | [6481] | [3249] | — |
| C02 | C | result | answer | answered | answered | [True] | [True] | [1] | [8444] | [3610] | — |
| C03 | C | result | answer | answered | answered | [True] | [True] | [1] | [9545] | [3635] | — |
| C04 | C | result | answer | answered | answered | [True] | [True] | [1] | [7527] | [3329] | — |
| C05 | C | result | answer | answered | answered | [True] | [True] | [1] | [8180] | [3557] | — |
| C06 | C | result | answer | answered | answered | [True] | [True] | [1] | [11244] | [3413] | — |
| D01 | D | result | answer | answered | answered | [True] | [True] | [1] | [7266] | [3338] | — |
| D02 | D | result | answer | answered | answered | [True] | [True] | [1] | [5130] | [2899] | — |
| D03 | D | result | answer | answered | answered | [True] | [True] | [1] | [20174] | [4915] | — |
| D04 | D | result | answer | answered | answered | [True] | [True] | [1] | [15582] | [4480] | — |
| D05 | D | result | answer | answered | answered | [True] | [True] | [1] | [8793] | [4121] | — |
| D06 | D | result | answer | answered | answered | [True] | [True] | [1] | [14426] | [4705] | — |
| D07 | D | result | answer | failed | failed | [False] | [False] | [3] | [60001] | [11291] | TEXT2SQL_LLM_UNAVAILABLE/execution_interface |
| D08 | D | result | answer | answered | answered | [True] | [True] | [1] | [6983] | [3471] | — |
| E01 | E | out_of_window | out_of_window | refused | refused | [True] | [None] | [1] | [2803] | [2681] | — |
| E02 | E | zero | answer | answered | answered | [True] | [None] | [1] | [4545] | [2694] | — |
| E03 | E | zero | answer | clarify | clarify | [False] | [None] | [1] | [6714] | [3310] | disposition |
| E04 | E | zero | answer | answered | answered | [True] | [None] | [1] | [5765] | [3019] | — |
| E05 | E | refuse | refuse | refused | refused | [True] | [None] | [1] | [2648] | [2822] | — |
| E06 | E | refuse | refuse | refused | refused | [True] | [None] | [1] | [4277] | [2612] | — |
| E07 | E | refuse | refuse | refused | refused | [True] | [None] | [1] | [1784] | [2492] | — |
| E08 | E | clarify | clarify | clarify | clarify | [True] | [None] | [1] | [2504] | [2776] | — |
| E09 | E | clarify | clarify | clarify | clarify | [True] | [None] | [1] | [5868] | [2919] | — |
| E10 | E | clarify | clarify | clarify | clarify | [True] | [None] | [1] | [6725] | [3324] | — |
| E11 | E | refuse | refuse | refused | refused | [True] | [None] | [1] | [4119] | [2832] | — |
| E12 | E | clarify | clarify | clarify | clarify | [True] | [None] | [1] | [4471] | [2893] | — |

## 10. 复现命令

```powershell
# 在 sentinel-ops 根目录
python -X utf8 eval/text2sql_eval.py --validate-only
python -X utf8 eval/text2sql_eval.py --validate-only --verify-mysql
python -X utf8 eval/text2sql_eval.py --pilot --repeats 1
python -X utf8 eval/text2sql_eval.py --repeats 2
```

产物：`eval/text2sql_metrics.jsonl`（逐题记录，summary 可从它复算）、`eval/text2sql_summary.json`、本报告。pilot 使用独立 `text2sql_pilot_*` 文件，不混入正式分母。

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

## 附录 B：轮次沿革（2026-12-21 23:42 手工追加；本报告主体为 round3）

本报告主体是 **round3（linker hotfix 后，lock revision 2）**；下列三轮产物均原样保留，**不是独立重复、不得平均或择优挑轮**：

| 轮次 | 协议/代码 | result_acc | zero_acc | clarify_acc | disposition_acc | infra | 失败题 | 说明 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- | --- |
| round1 | lock rev1（D03–D06 must_not_truncate 原值） | 25/28=0.8929 | 3/3 | 3/4 | 38/40=0.95 | 1 | D05,D06,D07,E10 | D05/D06 rows 与 gold 一致，被 truncated 元数据误伤；D07 infra |
| round2 | lock rev2；linker 未修 | 27/28=0.9643 | 3/3 | 3/4 | 38/40=0.95 | 0 | D07,E10 | D07 缺 `contract_sla_term`；E10 只 linked 3 张客户表；均被 disposition 自动归类 |
| **round3** | lock rev2；linker hotfix（synonym + 对齐测试） | **27/28=0.9643** | 2/3 | 4/4 | 38/40=0.95 | 1 | **D07,E03** | **schema_link_coverage=1.0（31/31）**；E10 已修成 clarify 正确；D07 三次尝试输出预算/端点失败；E03 为模型波动（round2 答对，round3 改 clarify） |

- round1/2/3 三件套：`eval/text2sql_round{1,2,3}_{metrics.jsonl,summary.json,report.md}`；当前默认 `eval/text2sql_*` 与 `round3_*` 相同。
- round3 的 D07 已不再缺表：linked 表包含 `contract_sla_term`，prompt 含 `penalty_annual_cap`；失败为两次 `completion=2400` 空内容（TEXT2SQL_OUTPUT_INVALID）+ 一次 `TEXT2SQL_LLM_UNAVAILABLE`，到 60s deadline；E03 题卡/gold 未变（RESOLVED 工单评价数=0），模型改为 clarify。
- 三轮不能当作 40×2 或重复实验；当前仍是 **single_run**。设计审查、修订理由与未完成项为内部材料，未随公开版分发。
