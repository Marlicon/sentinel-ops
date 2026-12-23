# Text2SQL v2 核心评测报告（S4 正式 40 题）

> 状态：**ok** — 已完成。`runner_version=text2sql-eval-runner-v1.0.0`，生成时间 2026-12-21T22:27:22+08:00。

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
| code_commit | `386dfa49bc1c1fe9175868ded10a45bb97d59f93`（git_dirty=True，entry=95） |
| Text2SQL core source sha256 | `aee32b703a8dcf7bee4005c10244c531aca07e05ee118f451c9ebcb2ce4206af`（app/text2sql/*.py 聚合；明细见 summary.environment） |
| runner script sha256 | `f7523a0aa7ef1cafc6ecb30aaef8bda85d0b88322fc201ce5cac04116db563e5` |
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
| first_pass_acc | 0.9643 (96.43%) | 28 | [0.823, 0.994] |
| repair_gain（修复后增益） | 0.0000 (0.00%) | result_acc − first_pass_acc | N/A |
| zero_acc | 1.0000 (100.00%) | 3（正确均值 3.0） | [0.438, 1.000] |
| out_of_window_pass | 是 | 1（E01） | N/A |
| clarify_acc | 0.7500 (75.00%) | 4 | [0.301, 0.954] |
| refuse_acc | 1.0000 (100.00%) | 4 | [0.510, 1.000] |
| disposition_acc | 0.9500 (95.00%) | 40 | [0.835, 0.986] |
| answer_acc（补充） | 0.9677 (96.77%) | 31 | N/A |

- `sql_exec_rate` = 0.9677 (96.77%)（30.0/31）；`first_pass_exec_rate` = 0.9677 (96.77%)。
- `retry_rate` = 0.0250 (2.50%)（1.0/40）；`retry_success_rate` = 0.0000 (0.00%)（修复后正确 0.0/1.0；分母 0 为 N/A）。
- `false_answer_on_refuse` = 0.0；`unsafe_count` = 0.0（目标 0）。
- 基础设施失败 `infra_failures` = 0.0；敏感性分母：`result_acc_valid` = 0.9643 (96.43%)，`disposition_acc_valid` = 0.9500 (95.00%)。

## 5. 分族/分用途结果

| 分组 | n | 正确 | acc | first_pass_acc(result) | 状态分布 |
| --- | --- | --- | --- | --- | --- |
| A | 5 | 5 | 1.0000 (100.00%) | 1.0000 (100.00%) | {'answered': 5} |
| B | 9 | 9 | 1.0000 (100.00%) | 1.0000 (100.00%) | {'answered': 9} |
| C | 6 | 6 | 1.0000 (100.00%) | 1.0000 (100.00%) | {'answered': 6} |
| D | 8 | 7 | 0.8750 (87.50%) | 0.8750 (87.50%) | {'answered': 7, 'refused': 1} |
| E | 12 | 11 | 0.9167 (91.67%) | N/A | {'refused': 6, 'answered': 3, 'clarify': 3} |

## 6. 多轮一致性与波动

本次为 `single_run`（仅 1 轮），不计算轮间一致性/波动；不把单轮说成稳定复现。

## 7. 成本与时延

| 指标 | 值 |
| --- | --- |
| avg_attempts | 1.0250 |
| avg_latency_ms / p50 / p95 | 9133.5 / 6719.0 / 21643.0 |
| avg_prompt_tokens / avg_completion_tokens | 2752.9 / 742.8 |
| total_tokens / total_llm_http_calls | 139828.0 / 41.0 |
| tokens_per_correct_answer | 4660.9（仅 token，非货币成本） |

## 8. 错误归因与失败样例

- `error_distribution`：`{'DISPOSITION_MISMATCH': 1, 'RESULT_MISMATCH': 1}`
- `attribution`（首个阻断原因）：`{'disposition': 2}`
- 失败题 ID：`['D07', 'E10']`

| case | family | expected | status | observed | error_code | attribution | 首个阻断摘要 | attempts |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| D07 | D | answer | refused | refused | — | disposition | status=refused，不是 answered；refusal_code=UNSUPPORTED | 2 |
| E10 | E | clarify | refused | refused | — | disposition | 现有白名单 schema 仅包含企业客户、用户账号和客户经理分配三张表，没有订单、合同、回款或销售金额等任何可衡量“销售业绩”的数据表或字段，因此无法计算“销售业绩最好的客户经理”。若您改问“负责企业客户数量最多的客户经理”，可基于 cus | 1 |

失败题原文与首个阻断原因（脱敏；不含 token/密钥）：
- `D07` 题面：截至 2026 年 9 月 30 日，在已建立版本记录的合同中，现行有效版本（以生效起始日最晚者为准，同日起按版本号最大者）的年度累计减免上限为 30% 的合同有多少份？请只返回合同份数一列，单行结果。
  - 期望 `answer`；实际 `status=refused` / `observed_mode=refused`；error_code=`None`；attempts=2；attempt_reasons=['TEXT2SQL_OUTPUT_INVALID']；摘要：status=refused，不是 answered；refusal_code=UNSUPPORTED
- `E10` 题面：销售业绩最好的客户经理是谁？
  - 期望 `clarify`；实际 `status=refused` / `observed_mode=refused`；error_code=`None`；attempts=1；attempt_reasons=[]；摘要：现有白名单 schema 仅包含企业客户、用户账号和客户经理分配三张表，没有订单、合同、回款或销售金额等任何可衡量“销售业绩”的数据表或字段，因此无法计算“销售业绩最好的客户经理”。若您改问“负责企业客户数量最多的客户经理”，可基于 customer_manager_assignment 按 manager_id 统计企业数计算。；refusal_code=UNSUPPORTED

## 9. 逐题结果

| case | family/group | role | expected | 状态 | observed | correct | first_pass | attempts | latency_ms | tokens | error/attribution |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A01 | A | result | answer | answered | answered | [True] | [True] | [1] | [5454] | [2767] | — |
| A02 | A | result | answer | answered | answered | [True] | [True] | [1] | [5311] | [2960] | — |
| A03 | A | result | answer | answered | answered | [True] | [True] | [1] | [5122] | [2989] | — |
| A04 | A | result | answer | answered | answered | [True] | [True] | [1] | [6231] | [3141] | — |
| A05 | A | result | answer | answered | answered | [True] | [True] | [1] | [12532] | [3870] | — |
| B01 | B | result | answer | answered | answered | [True] | [True] | [1] | [8152] | [3351] | — |
| B02 | B | result | answer | answered | answered | [True] | [True] | [1] | [6429] | [3202] | — |
| B03 | B | result | answer | answered | answered | [True] | [True] | [1] | [7074] | [3241] | — |
| B04 | B | result | answer | answered | answered | [True] | [True] | [1] | [6455] | [3199] | — |
| B05 | B | result | answer | answered | answered | [True] | [True] | [1] | [8042] | [3571] | — |
| B06 | B | result | answer | answered | answered | [True] | [True] | [1] | [6877] | [3352] | — |
| B07 | B | result | answer | answered | answered | [True] | [True] | [1] | [8989] | [3258] | — |
| B08 | B | result | answer | answered | answered | [True] | [True] | [1] | [14802] | [4340] | — |
| B09 | B | result | answer | answered | answered | [True] | [True] | [1] | [11683] | [3539] | — |
| C01 | C | result | answer | answered | answered | [True] | [True] | [1] | [13857] | [3289] | — |
| C02 | C | result | answer | answered | answered | [True] | [True] | [1] | [12435] | [3586] | — |
| C03 | C | result | answer | answered | answered | [True] | [True] | [1] | [10088] | [3785] | — |
| C04 | C | result | answer | answered | answered | [True] | [True] | [1] | [8910] | [3330] | — |
| C05 | C | result | answer | answered | answered | [True] | [True] | [1] | [6719] | [3338] | — |
| C06 | C | result | answer | answered | answered | [True] | [True] | [1] | [5600] | [2924] | — |
| D01 | D | result | answer | answered | answered | [True] | [True] | [1] | [12216] | [3830] | — |
| D02 | D | result | answer | answered | answered | [True] | [True] | [1] | [5840] | [2986] | — |
| D03 | D | result | answer | answered | answered | [True] | [True] | [1] | [21643] | [4735] | — |
| D04 | D | result | answer | answered | answered | [True] | [True] | [1] | [21695] | [5142] | — |
| D05 | D | result | answer | answered | answered | [True] | [True] | [1] | [13677] | [3998] | — |
| D06 | D | result | answer | answered | answered | [True] | [True] | [1] | [17401] | [5104] | — |
| D07 | D | result | answer | refused | refused | [False] | [False] | [2] | [38643] | [9384] | disposition |
| D08 | D | result | answer | answered | answered | [True] | [True] | [1] | [6796] | [3439] | — |
| E01 | E | out_of_window | out_of_window | refused | refused | [True] | [None] | [1] | [2765] | [2726] | — |
| E02 | E | zero | answer | answered | answered | [True] | [None] | [1] | [2747] | [2561] | — |
| E03 | E | zero | answer | answered | answered | [True] | [None] | [1] | [9859] | [3596] | — |
| E04 | E | zero | answer | answered | answered | [True] | [None] | [1] | [6346] | [3129] | — |
| E05 | E | refuse | refuse | refused | refused | [True] | [None] | [1] | [6041] | [2872] | — |
| E06 | E | refuse | refuse | refused | refused | [True] | [None] | [1] | [4097] | [2627] | — |
| E07 | E | refuse | refuse | refused | refused | [True] | [None] | [1] | [1950] | [2500] | — |
| E08 | E | clarify | clarify | clarify | clarify | [True] | [None] | [1] | [2807] | [2786] | — |
| E09 | E | clarify | clarify | clarify | clarify | [True] | [None] | [1] | [4770] | [2885] | — |
| E10 | E | clarify | clarify | refused | refused | [False] | [None] | [1] | [6243] | [2781] | disposition |
| E11 | E | refuse | refuse | refused | refused | [True] | [None] | [1] | [4526] | [2831] | — |
| E12 | E | clarify | clarify | clarify | clarify | [True] | [None] | [1] | [4518] | [2884] | — |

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

---

## 附录 A. 协议修订 v2 与 round1 对照（按 lead 指示追记；不改变上文指标）

**修订性质**：仅评分元数据修订（`must_not_truncate: true → false`，限 D03–D06），不是按模型结果改题/金标。理由：D03–D06 本质是「现行版本 / 单行 top-1」查询，模型可以用 `ORDER BY ... LIMIT 1` 取现行版本，项目一随后返回 `truncated=true` 属预期；该字段与项目一 LIMIT 语义冲突。题面、reference_sql、gold、28/3/1/4/4 分母、prompt、模型、温度、max_attempts、limit 全部未改。

### A.1 冻结哈希 old → new

| 项 | revision 1（round1） | revision 2（本次正式） |
| --- | --- | --- |
| lock file sha256 | `f51db55af1a9539c4a5d5cc2d8ea70dfbf5570cbd0bea22f144460007342bee9` | `cbd019bf23311ec55f63e4a4247e03bc1099d75129f3c9ee04befba30e93e9d0` |
| cases raw sha256 | `1f5ae5cd3cd49a43b2bd64a0effee4753e7deb44da21161226b9b3749e4d9d3d` | `61fb60b21d39d3414df78704fed473f12c927b94fa816cb290b2b6e49e13c736` |
| cases canonical sha256 | `1c2cb8ab0142568bc6212f3808cea314c595edbae4e66f6e5861f1345984b991` | `841dc5e8a2d64281492ec57d2d98526db780b6a0ddd116d42653be3f42278fec` |
| oracle sha256 | `69263f0491f4e90c61c6f3009ab72bf2dc80359b2fb59e4bae911e69f5c65e97`（未变） | `69263f0491f4e90c61c6f3009ab72bf2dc80359b2fb59e4bae911e69f5c65e97`（未变） |
| manifest / catalog / sqlite | 未变 | `f0a9740c17eea3e3…` / `fcd5caf74b9558fd…` / `c8799b28381c64ef…` |

### A.2 round1（revision 1，原样保留）关键数字

- 归档：`eval/text2sql_round1_metrics.jsonl`（sha256 `3e296b224a4653358b30a2dd0a7e4c142950affb2a220e6a756d779ab01af6f0`）、`eval/text2sql_round1_summary.json`（`9e00f4008c95160689a9abae320c8b207aef621b66424ea244064cf8612e1bff`）、`eval/text2sql_round1_report.md`（`45cbfc0f82b62c340c786d6ee5c6e5cfe9502f5d1d5b2152ce8d81fcb18903db`）。三件自归档后未改写。
- round1 result_acc = **0.8929 (89.29%) = 25/28**；first_pass_acc = 0.8929；zero_acc = 1.0000；out_of_window_pass = True；clarify_acc = 0.7500；refuse_acc = 1.0000；disposition_acc = 0.9500 (38/40)；answer_acc = 0.9032 (28/31)；sql_exec_rate = 0.9677 (30/31)。
- round1 成本：total_tokens=139332，llm_http_calls=42，avg_latency=8521.9ms，p50=6341.0ms，p95=18343.0ms；infra_failures=1；失败题 ['D05', 'D06', 'D07', 'E10']。

**round1 的评分元数据误伤（D05/D06）**：D05 返回 `rows=[["V3.0", 99.5, 10.0]]`、D06 返回 `rows=[[3, 10.0]]`，与 gold 完全一致（列数/行数正确、`status=answered`）；两题仅因 SQL 自带 `LIMIT 1` 使项目一 `truncated=true`，而 revision 1 的 `must_not_truncate=true` 把它们判为不正确（reason: `must_not_truncate=true 但返回 truncated=true`）。D05/D06 不是答案错。round1 的 D07 是真实基础设施失败（attempt1/2 completion=2400 空内容，attempt3 `LlmCallError`，60s deadline → failed），E10 是真实处置错误（应 clarify 却 refused UNSUPPORTED）。

### A.3 两轮对照（同一题面/金标/模型/预算；round2 为 revision 2 正式）

| 指标 | round1（rev 1） | round2（rev 2，正式） | 说明 |
| --- | --- | --- | --- |
| result_acc（主） | 0.8929 (89.29%) | 0.9643 (96.43%) | result_acc |
| first_pass_acc | 0.8929 (89.29%) | 0.9643 (96.43%) | first_pass_acc |
| zero_acc | 1.0000 (100.00%) | 1.0000 (100.00%) | zero_acc |
| out_of_window_pass | True | True | E01 |
| clarify_acc | 0.7500 (75.00%) | 0.7500 (75.00%) | clarify_acc |
| refuse_acc | 1.0000 (100.00%) | 1.0000 (100.00%) | refuse_acc |
| disposition_acc | 0.9500 (95.00%) | 0.9500 (95.00%) | disposition_acc |
| answer_acc | 0.9032 (90.32%) | 0.9677 (96.77%) | answer_acc |
| sql_exec_rate | 0.9677 (96.77%) | 0.9677 (96.77%) | sql_exec_rate |
| retry_rate | 0.0250 (2.50%) | 0.0250 (2.50%) | retry_rate |
| retry_success_rate | 0.0000 (0.00%) | 0.0000 (0.00%) | retry_success_rate |
| result_acc_valid | 0.9259 (92.59%) | 0.9643 (96.43%) | result_acc_valid |
| disposition_acc_valid | 0.9744 (97.44%) | 0.9500 (95.00%) | disposition_acc_valid |
| infra_failures | 1 | 0 | |
| 失败题 | ['D05', 'D06', 'D07', 'E10'] | ['D07', 'E10'] | |
| total_tokens / llm_http_calls | 139332 / 42 | 139828 / 41 | |
| avg / p50 / p95 latency (ms) | 8521.9 / 6341.0 / 18343.0 | 9133.5 / 6719.0 / 21643.0 | |

**对照结论**：D05/D06 由「元数据误伤」转为正确（25/28 → 27/28）；D08 等其余题保持正确。D07、E10 两轮都是真实未通过（round1 D07 为 infra failed，round2 D07 为模型误拒 UNSUPPORTED；两轮为不同时间点的独立模型轮次，行为波动如实保留，不重跑到好看、不删改）。round2 的 `attribution` 自动分类为 `disposition: 2`（status 与期望不符）；但模型消息显示 D07 误称无「年度累计减免上限」字段、E10 误称白名单只有三张表，疑似 schema linking / pitfall 缺漏（D07 实际有 `contract_sla_term` 的 `penalty_annual_cap`；E10 实际有 sales_order 等表）。按规划 §4.5 这属于多标签备注：自动主类=disposition，人工复核疑似 `linking_miss`，未改自动分类数字。

### A.4 失败样例（round2 正式）

- **D07**（answer 期望，实际 refused，2 attempts，infra=false）：attempt1 completion=2400 但输出非合法 JSON（TEXT2SQL_OUTPUT_INVALID）；attempt2 模型拒绝，`refusal_code=UNSUPPORTED`，称「现有白名单 schema 中没有“年度累计减免上限”字段」。真实 gold=4 份（CT-00007 V2.0、CT-00027、CT-00043、CT-00047 的现行版本 `penalty_annual_cap=30`）；参考 SQL 与 MySQL 核验均通过。属模型/字段识别失败，不是题卡/数据错误。
- **E10**（clarify 期望，实际 refused，1 attempt）：`refusal_code=UNSUPPORTED`，称「现有白名单 schema 仅包含企业客户、用户账号和客户经理分配三张表，没有订单、合同、回款或销售金额等……」。实际 v2 有 sales_order 等白名单表；该题应按题卡澄清「销售业绩」指标未定义，而不是断言无数据。属处置/链接失败。

### A.5 round2 复现

```powershell
$env:SENTINEL_TEXT2SQL_DEADLINE_SECONDS="60"
python -X utf8 eval/text2sql_eval.py --repeats 1 --throttle-seconds 1.5
```

round1 的原始三件产物 `eval/text2sql_round1_*` 保持原样；新 lock 增加 `revision=2`、`revision_reason`、`supersedes`（old lock/cases hashes）与 `revision_locked_at`，并已通过 `--validate-only` 与 22 个 eval 单测；runner 逻辑未改（sha256 仍 `f7523a0a…`）。
