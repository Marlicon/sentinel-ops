# app/text2sql — Text2SQL 核心（S1/S2）

无状态、单轮、只读的 Text2SQL 核心：v2 冻结字典 catalog → 确定性 schema linking → 固定 prompt → 单次模型调用 → sqlglot 预检 → 项目一 `sql-query` → 最多 2 次修复。不直连 SQLite、不缓存结果、不设服务账号/静态 token、不新增公开 API。

> 数据只认 `data/baseline_v2/catalog/data_dictionary.json`（`data_paths.DATA_DICTIONARY_PATH`，v2：`sentinelops_data_v2`，`sentinelops_data_v2.catalog.1.0.0`，asOf `2026-09-30`）。任何版本/双写/计数不符都 `CatalogError` fail-closed。

## 1. 给 S3 / S4 的唯一入口

```python
from app.text2sql import run_text2sql          # 或 from app.text2sql.service import run_text2sql
# 默认路径（真实模型 + 项目一）：
result = run_text2sql(question="2026 年上半年各订单状态分别有多少笔？", limit=200, token=ops_token)
```

**同步**（非 async），签名：

```python
def run_text2sql(
    *,
    question: str,                       # 1–800 字符；自包含问题
    limit: int = 100,                    # 1–200；透传项目一 body.limit
    token: str,                          # 当前 OPS 用户的项目一裸 token（必传关键字；空 → 不请求网络）
    model_fn: Callable | None = None,    # 注入 fake；默认 app.llm.client.chat_once
    sql_executor: Callable | None = None,# 注入 fake；默认 app.text2sql.project_one.sql_query
    cancel_probe: Callable[[], Any] | None = None,  # 真值 = 已取消
    deadline_seconds: float | None = None,          # 缺省 settings.text2sql_deadline_seconds
) -> Text2SQLResult
```

业务失败**不抛异常**（一律 `status="failed"` + `error`）；只有参数类型错误也不会抛，返回 `TEXT2SQL_INVALID_REQUEST`。只有编程级错误（如 `question` 非 str 已覆盖）不会发生。

### 注入契约（S3 / 单测）

- `model_fn(messages, tools=None, tool_choice=None)`：返回 `LlmResponse` 或带 `.text/.model/.prompt_tokens/.completion_tokens/.latency_ms` 的对象（也接受 `str`/mapping）。**每次名义 attempt 只调用 1 次**；不要在里面做隐藏重试。默认实现调用 `app.llm.client.chat_once(messages, feature="text2sql", temperature=..., max_tokens=2400, timeout=min(30, 剩余deadline))`。
- `sql_executor(sql, limit, request_id) -> dict`：返回与项目一 `data` 同构的扁平 dict（`queryId/columns/rows/rowCount/truncated/executionMs/datasetVersion/dataAsOf/normalizedSql`）；或抛 `app.text2sql.project_one.Text2SQLExecutionError(reason, retryable=..., http_status=..., retry_after=...)`，`reason` 可为项目一原始 `SQL_*` 或核心 `TEXT2SQL_*`。service 对返回值做**同一套** v2 版本门与结构/类型族/计数校验（版本不符 → `TEXT2SQL_DATASET_MISMATCH`，不重试）。
- `cancel_probe()`：每次模型/上游调用前后检查；真值 → `TEXT2SQL_CANCELLED`（`status="failed"`，`retryable=False`），已返回的上游结果不展示。
- `deadline_seconds`：缺省 `settings.text2sql_deadline_seconds`（默认 25.0）。每次模型/上游调用前后检查；超时 → `TEXT2SQL_TIMEOUT`（`retryable=True`）；已执行尝试保留在 `attempts`/`usage`。阻塞中的单次调用不承诺强杀。
- 可选配置：`settings.text2sql_temperature`（默认 0.0）、`text2sql_send_temperature`（默认 True；False 则 `chat_once` 不传 temperature）、`text2sql_max_attempts`（默认 3，硬上限 3）、`text2sql_deadline_seconds`、可选 `text2sql_max_tokens`（默认 2400；`chat_once` 的 `max_completion_tokens`）。

### `Text2SQLResult` 字段（Pydantic v2；属性 + `[...]`/`.get()` 映射均可）

冻结字段：`status: "answered"|"clarify"|"refused"|"failed"`、`sql`、`columns: [{name,type}]`、`rows: [[...]]`、`row_count`、`truncated`、`query_id`、`dataset_version`、`data_as_of`、`execution_ms`、`normalized_sql`（仅 trace 用；展示用 `sql`）、`message`、`error`、`attempts`、`usage`、`request_ids`、`prompt_version`、`catalog_digest`。

扩展字段（默认值，不破坏冻结字段）：`missing`、`refusal_code`、`explanation`、`question`、`trace_id`、`model`、`temperature`、`attempt_count`、`elapsed_ms`、`linking`（schema linking trace）、`trace`（`{trace_id,prompt_version,catalog_digest,schema,model,attempts,result}`）；属性 `ok`（`status != "failed"`）、`error_code`。`model_dump(mode="json")` 可 JSON 序列化。

- `answered`：保留完整 `columns/rows`（**0 行是合法 answered**；`truncated` 按上游原样，不重算/不二次截断）；`message` 确定性生成（`查询结果：…（单位：…）` / `查询完成，共返回 N 行。` / `查询完成，没有符合条件的记录。` + 截断提示）；`explanation` 为模型口径说明（不声称结果数值）。
- `clarify`：`message` + 非空 `missing`（`time_range|entity|metric_definition|enum_mapping|filter_definition|other`）；`sql/columns/rows/query_id/dataset_version/data_as_of` 为空，`error=None`，不调用项目一。
- `refused`：`message` + `refusal_code`（`WRITE|SENSITIVE|OUT_OF_SCHEMA|OUT_OF_WINDOW|UNSUPPORTED|OTHER`）；不调用项目一。
- `failed`：`error = {code,message,retryable,upstream_reason?,retry_after?,auth_expired?,stage?,details?}`；`sql` 为最后一次候选（可能为空）；`columns/rows` 为空，`query_id=None`，不展示半截结果。`error.message` 是安全中文；`details` 只进 trace（可能含 `violations/precheck_reason/expected_dataset_version/actual_dataset_version`）。
- `attempts: list[dict]`：每次名义尝试一条（含失败轮）：`attempt, stage(llm|precheck|upstream), sql, ok, error_reason, upstream_reason, request_id, query_id, http_status, execution_ms, latency_ms, llm_ms, prompt_tokens, completion_tokens, model, repairable, message_safe, upstream_message`。
- `usage`（`Text2SQLUsage`，属性/字典两用）：`prompt_tokens, completion_tokens, total_tokens, llm_http_calls, sql_calls, attempt_count, llm_ms, tool_ms, latency_ms, model, temperature`。`llm_http_calls` = 实际模型调用数（每次 attempt 至多 1）；`latency_ms == elapsed_ms`。
- `request_ids`：每次上游尝试的 `requestId`（优先响应顶层 `requestId`，如缺失则用本次发送的 `t2s-<trace8>-a<n>`）；**失败的上游尝试也记录**。LLM 阶段失败时为空。
- `prompt_version = "text2sql-prompt-v1"`；`catalog_digest` 见 §2。

### 错误码（`result.error.code`）

| code | 触发 | 内层重试 | retryable |
| --- | --- | --- | --- |
| `TEXT2SQL_SQL_REJECTED` | 预检/项目一可改写 SQL 错误在次数内未解决；`SQL_TIMEOUT`/`SQL_COST_REJECTED`/`SQL_EXECUTION_ERROR`/其它 `SQL_*` | 可改写的（见下）是；超时/成本/执行错误否 | 超时/成本 True，其余 False |
| `TEXT2SQL_OUTPUT_INVALID` | JSON/协议不合规、尝试耗尽 | 尝试次数内重问；最终否 | True |
| `TEXT2SQL_LLM_UNAVAILABLE` | 无模型 key、`chat_once` 失败、注入 model_fn 异常 | 否 | 无 key False；调用失败 True |
| `TEXT2SQL_UPSTREAM_UNAVAILABLE` | 连接失败、HTTP 超时、503 `SQL_UNAVAILABLE`、上游 5xx、未知响应、注入执行器异常 | 否 | True（非 JSON 4xx 为 False） |
| `TEXT2SQL_RATE_LIMITED` | 项目一 429 `SQL_RATE_LIMITED` | **否** | True；带 `retry_after`（默认 60） |
| `TEXT2SQL_AUTH_REQUIRED` | 空 token（`auth_expired=False`）或项目一 401/`SQL_UNAUTHENTICATED`（`auth_expired=True`） | 否 | False |
| `TEXT2SQL_FORBIDDEN_ROLE` | 403/`SQL_FORBIDDEN_ROLE` | 否 | False |
| `TEXT2SQL_DATASET_MISMATCH` | 成功响应 `datasetVersion != catalog.datasetVersion` 或 `dataAsOf != catalog.asOfDate`（含 v1.0/v1.1） | 否 | False |
| `TEXT2SQL_RESULT_INVALID` | 成功响应结构/类型族/计数非法 | 否 | True |
| `TEXT2SQL_TIMEOUT` | 内层总 deadline 到 | 否 | True |
| `TEXT2SQL_CANCELLED` | `cancel_probe` 为真 | 否 | False |
| `TEXT2SQL_INVALID_REQUEST` | question/limit/token 参数类型等非法 | — | False |
| `TEXT2SQL_CATALOG_UNAVAILABLE` | v2 字典缺失/校验失败（fail-closed） | — | False |
| `TEXT2SQL_INTERNAL_ERROR` | linking/prompt 内部异常（兜底） | — | True |
| `TEXT2SQL_CALL_LIMIT` | 保留给 S3 外层（同一轮调用上限/同题缓存），核心不产生 | — | — |

**可改写集合**（预检失败 + 下列项目一 `SQL_*`）：`SQL_PARSE_ERROR, SQL_EMPTY, SQL_TOO_LONG, SQL_NOT_SINGLE_SELECT, SQL_FEATURE_NOT_ALLOWED, SQL_TABLE_NOT_ALLOWED, SQL_COLUMN_NOT_ALLOWED, SQL_FUNCTION_NOT_ALLOWED, SQL_SELECT_STAR_NOT_ALLOWED, SQL_LIMIT_INVALID, SQL_DUPLICATE_COLUMN`。**不重试**：`SQL_TIMEOUT`、`SQL_COST_REJECTED`（按 lead 2026-12-21 指示，比规划 §3.6 更保守）、`SQL_EXECUTION_ERROR`、`SQL_RATE_LIMITED`、`SQL_UNAUTHENTICATED`、`SQL_FORBIDDEN_ROLE`、`SQL_UNAVAILABLE`、版本不一致、结果非法、模型错误、deadline/cancel。反馈给模型的永远只是安全中文提示，不传上游 `message`/列清单/堆栈。

## 2. 模块与设计要点

| 文件 | 职责 |
| --- | --- |
| `catalog.py` | 只读 `DATA_DICTIONARY_PATH`；校验 `datasetVersion`/`dictionaryVersion`/`asOfDate`/window、表/列 `text2sqlAllowed` 与 `text2sql_allowed` 双写、白名单/排除/函数/关系一致性、`16 表 / 142 列 / 25 关系 / 10 指标 / 22 枚举列 / 12 pitfalls / 5 聚合+10 标量 / 2 排除表 / 4 排除列`；缓存（路径+size+mtime）；投影对象不含 `sampleValues/example/rowCount/sensitivity`。 |
| `schema_linker.py` | 确定性中文词表 + 表/列同义词 + 枚举别名 + 指标关键词；打分（表名/businessName 3、枚举 3、指标 2、列/同义 2、泛词 1）；强候选 ≥ max(2, ceil(min(top,8)*0.5)) 最多 4 张；25 边图关系闭包（候选表路径上自由、非候选桥 ≤1、总表 ≤5）；不足 3 张按邻接补齐；相邻候选补入；跨连通分量/桥不够/无命中 → 全量 fallback。 |
| `prompts.py` | `PROMPT_VERSION="text2sql-prompt-v1"`；固定规则 + v2 schema 上下文 + 输出协议；`mode=sql|clarify|refuse`；修复轮只带精简 schema（无指标/pitfalls）；P01 改写为不含排除表名、P08 去掉旧 v1 计数 `（720/936）`；不含 gold/题卡/参考 SQL。 |
| `precheck.py` | sqlglot（MySQL 方言）预检，对齐项目一 `SqlQueryValidatorTest`（fixture：24 合法 + 78 拒绝，104/104 parity）；返回 `PrecheckResult{ok,reason,sql,message,tables,output_columns}`；**通过后原样提交候选 SQL（仅 trim）**；不 import sqlite3/不读 SQLite。 |
| `project_one.py` | `sql_query(*, token, sql, limit, request_id, timeout=15.0, transport=None, base_url=None, catalog=None) -> UpstreamResult`；裸 `Authorization: <token>`、`X-Request-Id`、扁平 `Result`、401/403/429/503/504/5xx 映射、版本门、结构/类型族校验；`transport=httpx.MockTransport(...)` 可注入；`make_request_id(trace8, attempt)`、`validate_upstream_data(...)` 供 S4/fake 复用。 |
| `service.py` | 单轮编排、attempt 循环、deadline/cancel、JSON 协议解析、usage/trace、确定性 answered message。 |
| `models.py` | Pydantic 模型 + `Text2SQLExecutionError`。 |

### Catalog digest（明确口径）

- `catalog_digest = "sha256:" + sha256(canonical_json(可投影目录))`；canonical JSON = `json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))` 的 UTF-8 字节。payload 含 `datasetVersion/dictionaryVersion/asOfDate/window/conventions`、投影后的 16 表列、25 关系、10 个精简指标、12 pitfalls、函数白名单、白名单/排除集合（排除集合只用于让白名单变化也改变 digest，不进 prompt/trace）。
- 另提供 `catalog.file_sha256`（原始字典文件字节 SHA-256，hex）便于与 manifest 对账；仅空白不同不影响 `catalog_digest`。`catalog_digest()` 便捷函数返回当前 digest。缓存：`clear_catalog_cache()`。
- **trace 不含排除表/列名称**：`linking`/`trace` 只记 `allowed_tables`（16）、选中表、候选/丢弃表（均白名单）、关系、指标 ID、pitfalls ID、`catalog_digest`、`dataset_version`、`as_of_date`、`window`、`reason`、`bridge_tables`；不含问题原文、不含 pitfalls 原文（P01 原文含排除表名）。
- **prompt 不含排除表/列**：schema 只投影允许列；P01 改写；正常问题整组 messages `contains_excluded == False`。用户在问题里点名排除表/列时，仅出现在 `<<<QUESTION ... QUESTION>>>` 不可信区域，模型按规则 refuse（预检/项目一仍为硬边界）。

### Linking trace 形状（`result.linking` / `result.trace["schema"]`）

`{linking_mode: "linked"|"full_fallback", reason: "matched"|"no_match"|"below_threshold"|"disconnected"|"bridge_budget_exceeded"|"table_budget_exceeded"|"insufficient_tables", tables: [...], allowed_tables: [...16], candidates: [{table,score,hits}], dropped: [{table,score,reason}], relations: [{fromTable,fromColumn,toTable,toColumn,cardinality,description,joinSql}], metrics: [metricId...], pitfalls: ["P06",...], bridge_tables: [...], catalog_digest, dataset_version, as_of_date, window}`。

- linked：3–5 张表（`bridge_tables` = 非强候选进入的表）；只带诱导子图关系；metrics ≤4（关键词命中）；pitfalls ≤4（关键词/选表规则）。`user_role` 在 v2 25 边图中是孤立表：涉及"用户账号 + 角色"等跨分量命中会回退 `full_fallback`（`reason="disconnected"`，含全部 16 表，模型可按列描述 `user_role.user_id→user_account.id` 显式 join；prompt 表关系段已说明"列描述明确给出等价关联"）。
- full_fallback：16 表 + 25 关系 + 10 指标 + 12 pitfalls；`candidates` 仍记录命中分数，`dropped=[]`。
- 用户问题无法增删白名单；问题里的表名/SQL 只会作为不可信文本（白名单外的名字不在词表）。

### Prompt 体量

`prompt_size(messages)` 给 `{chars, estimated_tokens}`（非 ASCII 每字符 1 token，ASCII 每 4 字符 1 token）。当前实测：全量 fallback ≈ 15.3k chars / 7.3k tokens；linked 典型 ≈ 5–7k chars / 2.5–3.5k tokens；修复轮只含表+关系，更小。测试断言全量 fallback `≤ 12000 tokens` 且 `≤ 24000 chars`。

### Precheck 重要边界（与项目一一致）

- 单条 `SELECT`；拒绝 `--`/`/* */`/`#` 注释、多语句（末尾单个 `;` 允许）、注释/分号在字符串字面量内不误判。
- 拒绝 CTE/UNION/子查询/派生表/窗口/`FOR UPDATE`/`OFFSET`/`LIMIT a,b`/`CAST`/`EXTRACT`/`INTERVAL`/`XOR`/位运算/`&&`/`||`/REGEXP/`IS TRUE`/`RIGHT|FULL|CROSS|NATURAL|STRAIGHT_JOIN`/`USING`/逗号连接/`SELECT *`/`table.*`/`SUM(*)`/`COUNT(t.*)`；`COUNT(*)`、`COUNT(DISTINCT col)` 允许。
- 白名单表/列与 catalog 完全一致；4 个排除列（`password_hash/contact_phone/source_path/tables_json`）与 2 个排除表（`agent_metric_daily/agent_runtime_anomaly`）一律拒绝。
- 5 聚合 + 10 标量白名单（`COUNT/SUM/AVG/MIN/MAX`、`ROUND/ABS/COALESCE/NULLIF/DATE/DATE_FORMAT/YEAR/MONTH/QUARTER/DAY`）；`NOW/CURDATE/CURRENT_DATE/SLEEP/RAND/USER/LOAD_FILE/GROUP_CONCAT/CONCAT/IF` 等拒绝。
- 列作用域：显式别名优先；起别名后只能用别名；WHERE/ON 不能引用 SELECT 别名；GROUP BY/HAVING/ORDER BY 可以；无限定列多表歧义 → `SQL_COLUMN_NOT_ALLOWED`；重复输出名（大小写不敏感）→ `SQL_DUPLICATE_COLUMN`；未别名非列表达式输出名取表达式文本。
- LIMIT 只接受非负整数字面量（`0` 合法；>200 合法，项目一钳位；`-1`/表达式/小数/字符串/NULL/ALL/超 int32 → `SQL_LIMIT_INVALID`；OFFSET/逗号形式 → `SQL_FEATURE_NOT_ALLOWED`）。长度 trim 后 ≤8000（超 → `SQL_TOO_LONG`）。
- 预检不是安全边界：不通过 → 修复；通过 → **原样 trim 后**提交项目一（`normalizedSql` 只进 trace，不展示为模型 SQL）。

### Adapter 细节

- `Authorization: <裸 token>`（无 `Bearer`）；`X-Request-Id: t2s-<trace8>-a<n>`（`[A-Za-z0-9._-]{1,64}`）；请求体仅 `{"sql": ..., "limit": ...}`。token 不进日志/异常/trace/错误 message；空 token 不请求网络。
- 成功判定：HTTP 2xx **且** `code==0` 且 `data` 为对象；`code=15000`/HTTP 200 非 JSON 都不算成功。失败读顶层 `reason`/`message`/`retryable`/`requestId`；401/403/429 先按 HTTP 状态兜底；`SQL_TIMEOUT`（HTTP 504）保留原始 reason；未知 reason 不猜，归 `TEXT2SQL_UPSTREAM_UNAVAILABLE`。
- 版本门先于结构校验：`datasetVersion == "sentinelops_data_v2"` 且 `dataAsOf == "2026-09-30"`；不一致 → `TEXT2SQL_DATASET_MISMATCH`（details 带 expected/actual/catalog_digest；message 不暴露内部版本）。v1.0/v1.1 一律拒绝。
- 结构/类型族：`queryId` 匹配 `t2s-...`、`normalizedSql` 非空、`executionMs≥0`、`columns` 非空且 name/type 合法、`rows` 二维且每行列数==列数、`rowCount==len(rows)`、`rowCount<=limit`、`truncated` 为 bool；列类型按族（string/integer/numeric/boolean/temporal；`VARCHAR(200)`/`DECIMAL(12,2)` 等带修饰可接受；`DATETIME↔TIMESTAMP`、`BIT→bool`、`DECIMAL→number`、时间字符串均接受）；行值只允许 JSON 标量/NULL，不做转换（NULL 保留；越界/非有限数/与列族明显不符 → `TEXT2SQL_RESULT_INVALID`，details.violations 不含实际值）。0 行保留 columns；`truncated=true` 允许 `rowCount==limit`（也允许 `LIMIT 0` 的 0 行 + truncated）。
- 网络错误/`httpx.TimeoutException` → `TEXT2SQL_UPSTREAM_UNAVAILABLE`（details.kind=timeout/network）；不自动重试。

## 3. 测试

在 `backend/` 下：

```powershell
python -X utf8 -m pytest tests/test_text2sql_catalog.py tests/test_text2sql_schema_linking.py tests/test_text2sql_prompts.py tests/test_text2sql_precheck.py tests/test_text2sql_adapter.py tests/test_text2sql_service.py -q
python -X utf8 -m ruff check app/text2sql tests/test_text2sql_*.py tests/fixtures/text2sql_fakes.py
```

- `tests/fixtures/sqlquery_parity_cases.json`：项目一 `SqlQueryValidatorTest`（10 组 + 54 拒绝向量）+ 接入说明 §4.2 的 5 条示例 + 补充向量（24 合法 / 78 拒绝），预检 parity 104/104。
- `tests/fixtures/text2sql_fakes.py`：`model_script / executor_script / valid_data / envelope / FakeClock` 等 fake（不触网、不读 SQLite、不调真实模型）。
- 无 SQLite/共享层断言：`test_text2sql_service.py::test_database_and_shared_layer_isolation_static` 用 AST 检查 `app/text2sql/*.py` 不 import `sqlite3`/`app.tools`/`app.agent`/`app.api`/`app.integrations`，不引用 `PACK_DB`/`current_project_one_token`/`run_sql_readonly`，无 `.sqlite` 路径、无 logging/print、无 eval 题卡读取。

## 4. 与规划的差异（实现时按 lead 2026-12-21 指示/实际契约）

1. **`SQL_TIMEOUT`/`SQL_COST_REJECTED` 不在内层自动重写**（规划 §3.6 曾允许有 deadline 余量时重写）；按 lead 指示"不重试超时/成本"取更保守口径：直接 `TEXT2SQL_SQL_REJECTED` + `upstream_reason` + `retryable=True`，由外层决定是否重试。其余可改写集合与规划一致。
2. **新增错误码**：`TEXT2SQL_CANCELLED`、`TEXT2SQL_INVALID_REQUEST`、`TEXT2SQL_CATALOG_UNAVAILABLE`、`TEXT2SQL_INTERNAL_ERROR`（规划表未列，均为显式失败，不降级/不编造）。
3. **模型输出协议**：canonical 为规划 §3.2 的 `mode/sql/explanation/message/missing/refusal_code`；解析层兼容 lead 早期描述的 `action` 别名与 `reason`（仅 refuse 的 refusal_code 别名）、兼容 `sql` 模式省略 `explanation`、clarify 省略 `missing` 默认 `["other"]`、refuse 省略 `refusal_code` 默认 `"OTHER"`；其余不合规按 `TEXT2SQL_OUTPUT_INVALID` 重问。prompt 不放松规则。
4. **`user_role` 孤立表**：v2 25 条关系不含 `user_role→user_account`，故跨分量命中回退 `full_fallback`；prompt 关系段允许按列描述给出的等价关联（`user_role.user_id→user_account.id`）显式 JOIN。未修改 25 条关系计数。
5. **P08 pitfalls 脱敏**：字典 P08 原文含 v1 计数 `（720/936）`，prompt 中去除；P01 原文点名排除表，prompt 改写为不含表名的说明。`catalog.pitfalls` 仍保留原文（用于校验/追溯），trace 只记 ID。
6. **空模型输出/推理模型 token 预算**：规划建议 `max_tokens ≤ 1200`；真实 pilot（P06）观测到推理模型耗尽 1200 completion tokens 后返回空 content（记 `TEXT2SQL_OUTPUT_INVALID` 并进入修复轮），随后第二次调用 `LlmCallError`、25s deadline 到。故默认上调为 `max_tokens=2400`（`DEFAULT_MAX_OUTPUT_TOKENS`；可用可选配置 `text2sql_max_tokens` 覆盖，当前未写入 `config.py`，通过 `getattr(settings, "text2sql_max_tokens", 2400)` 读取），并把空输出的修复反馈明确为"直接输出最终 JSON，不要输出推理过程"；核心仍不增加隐藏重试/不换模型。默认 `deadline_seconds` 取 `settings.text2sql_deadline_seconds`（当前 25.0；规划曾建议 60，正式 40 题建议由 lead 评估 `SENTINEL_TEXT2SQL_DEADLINE_SECONDS=60`）。
7. **clarify/refused 的 `dataset_version/data_as_of` 为 None**：未执行 SQL，不虚报版本；`prompt_version/catalog_digest` 始终有值。

## 5. 不做

不新增公开 API/页面/状态库；不直连 SQLite/本地 DB；不缓存结果；不使用服务账号/静态 token/匿名回退；不换模型/不隐式重试；不在 prompt 放 gold/题卡/参考 SQL；不放开 CTE/UNION/子查询/窗口/`SELECT *`；不查询 v2 白名单外派生表/异常表/敏感列。
