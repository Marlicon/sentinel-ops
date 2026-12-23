# corpus_v2 · sentinelops_data_v2 证据与案例语料

- 生成入口：`python -X utf8 scripts/build_data_baseline_v2.py --out data/baseline_v2 --corpus-out corpus_v2`（在 sentinel-ops 根目录执行）。
- 独立目录：不覆盖旧 `corpus/source`、`corpus/generated`；本目录全部由 v2 数据包确定性生成（同一 seed 两次构建逐字节一致）。
- 文档总数：**4183**；按 kind：`{"anomaly_case": 260, "evidence_doc": 3898, "metric_def": 10, "sop": 15}`。
- 生成文件：
  - `generated/corpus.jsonl` — 4183 条 CorpusDoc 信封（每行一个 JSON 对象：id/kind/title/body/keywords/scope/provenance/eval_guard/payload）
  - `generated/evidence_catalog.jsonl` — 3935 行证据目录，与 `data/baseline_v2/eval/evidence_catalog.jsonl` 逐字节一致
  - `generated/corpus_stats.json` — 本语料计数摘要
  - `generated/determinism_check.json` — 仅 `--check-determinism` 构建时生成（两次独立构建逐文件 sha256 一致的记录）

## 文档类型

| kind | 数量 | 说明 |
| --- | ---: | --- |
| evidence_doc | 3898 | 业务记录原文摘要；覆盖 evidence_catalog 全部 3898 个唯一 ref，一 ref 一文档 |
| anomaly_case | 260 | 240 主 case + 20 鲁棒性 case 的中性症状卡（body = symptom_text） |
| metric_def | 10 | 10 个指标口径卡（来自 metric_catalog，不含归因标签） |
| sop | 15 | 15 个 SOP/推荐动作卡（与 mechanism_catalog / action_catalog 一致） |

## 证据回查（与现有 `fetch_evidence_doc` 的兼容约定）

- 证据文档 `id = EVID:<ref>@v2`，`kind = evidence_doc`；`provenance.ref = <ref>` 与 GT 证据 ref 逐字一致（如 `service_ticket#TK-000123`、`ticket_satisfaction#TK-000123`、`sales_order#SO-000123`、`service_contract#CT-20001`、`sales_lead#123`、`marketing_campaign#17`）。
- `ticket_satisfaction#<ticket_no>` 的 ref 用 ticket_no（不是 ticket_satisfaction.id）；corpus 中的 body 同时带评价分数、评语、对应工单类别/优先级/处理人/SLA。
- 按 `kind == "evidence_doc"` + `provenance.ref == ref` 精确匹配即可取到唯一的 body/scope/provenance；`payload` 为结构化字段（doc_id/source_ref/chunk_type/chunk_text/redacted/valid_from 等）。
- 应用侧若要切到 v2，只需把语料路径指向 `corpus_v2/generated/corpus.jsonl`；本任务未修改后端/前端/评测 runner。
- `evidence_catalog.jsonl` 记录 `ref/kind/case_id/case_ids/mechanism_id/cause_mechanism_ids/role/split/set_index/key_attributes`，role 取值：`primary_sufficient` / `secondary_sufficient` / `ambiguous_sufficient` / `support` / `distractor`；`case_ids` 是包含该 ref 的 case 列表（v2 中每行对应单个 case，便于按 case 精确审计）。

## 防泄漏设计

- `anomaly_case` 的 `title` 只含 case 编号，`body` 为中性症状文本（scope/指标/窗口/观测值/基线/偏离/z 分），`keywords` 为 case 编号 + 指标名 + scope 值；`payload` 不含 ground_truth、机制/族、root_cause、模板 id、expected 证据。
- `evidence_doc` 是真实业务记录原文摘要（工单标题/描述、评价评语、订单/合同/线索/活动字段）；生成器不会把机制名/族名/根因文本写进业务记录正文，DQ 对 title+body+keywords 做全量泄漏扫描（机制 id、族名、root_cause_text、敏感提示词），结果见 `data/baseline_v2/dq_report.json`。
- `metric_def` 与 `sop` 卡只描述口径/SOP 编号/责任团队/推荐动作名，不写机制 id、族名、根因文本。
- 本语料**不包含经验卡结论**：`experience_outcomes.jsonl` 仅放在 `data/baseline_v2/eval/`，由应用侧统计生成经验卡后用于有/无经验对照。

## 重建与校验

- 重建：`python -X utf8 scripts/build_data_baseline_v2.py --out data/baseline_v2 --corpus-out corpus_v2`（该命令会先清空并重建 `data/baseline_v2/` 与 `corpus_v2/`，不会触碰 v1.1 或旧 `corpus/`）。
- 确定性：`python -X utf8 scripts/build_data_baseline_v2.py --out data/baseline_v2 --corpus-out corpus_v2 --check-determinism`。
- DQ：`python -X utf8 scripts/data_v2/verify_v2.py --out data/baseline_v2 --corpus-out corpus_v2`。
