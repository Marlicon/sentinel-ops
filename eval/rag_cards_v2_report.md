# SentinelOps v2 卡片 RAG 检索评测

- 日期：2026-12-22T18:59:19
- 数据集：`sentinelops_data_v2` · 语料：`corpus_v2\generated\corpus.jsonl`
- 索引：`corpus_v2\generated\vector_index.sqlite` · 模型：`BAAI/bge-small-zh-v1.5` · 后端：sqlite_vec
- Query：仅运行态字段（mode=`symptom_metric_scope`），不含 GT；检索池 `evidence_doc`，top_n=10
- 样本量：360；locked_test 为此前其它实验已使用过的复用验证集。
- 范围：这是检索层评测，不含归因推理/工具选择，也不调用 LLM。

## 主表

| split | arm | n | any_ref@1 | any_ref@5 | any_ref@10 | full_set@5 | full_set@10 | MRR@10 | ref recall@10 | avg ms |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| dev | sparse | 60 | 1.7% | 6.7% | 6.7% | 1.7% | 1.7% | 0.036 | 0.033 | 228.2 |
| dev | hybrid_w0.3 | 60 | 1.7% | 5.0% | 6.7% | 0.0% | 1.7% | 0.033 | 0.029 | 1952.5 |
| dev | hybrid_w1.0 | 60 | 1.7% | 5.0% | 10.0% | 0.0% | 0.0% | 0.040 | 0.028 | 1828.9 |
| locked_test | sparse | 60 | 1.7% | 6.7% | 6.7% | 0.0% | 0.0% | 0.039 | 0.022 | 213.2 |
| locked_test | hybrid_w0.3 | 60 | 3.3% | 6.7% | 6.7% | 0.0% | 0.0% | 0.050 | 0.022 | 1829.9 |
| locked_test | hybrid_w1.0 | 60 | 3.3% | 6.7% | 8.3% | 0.0% | 0.0% | 0.053 | 0.026 | 1851.6 |

## 读法与边界

- `any_ref_hit`：top-k 是否含该案例 primary_sufficient_sets 中任意 ref 对应的证据文档；
- `full_set_hit`：top-k 是否完整覆盖至少一个 primary sufficient set；
- 旧 `rag_retrieval_report.*`（136 题/3351 块）是 pre_v1 合同/制度块检索历史，不是本报告；
- 同一 locked 已用于此前的探索性归因/经验实验，结果只按复用验证集解释，不称盲测。

## 运行后校验与解读（2026-12-22 19:00，lead 手工追加；不改上方机器生成数字）

- **索引**：`corpus_v2/generated/vector_index.sqlite` 由 `corpus/build_vector_index.py` 在工作站（Ryzen 5 9600X / 32GB，Docker 压测已停止后）构建；`backend=sqlite_vec`、`model=BAAI/bge-small-zh-v1.5`、`doc_count=4183`、`dimension=512`、`index_sha256=ffa4136f…`、文件 11.6MB；三 hybrid 臂 `vector_used_all=True`，不是静默回退。
- **目标映射核验**：dev+locked 共 120 条 case 的 488 个 primary-sufficient target refs **全部**能在 `evidence_doc` 语料找到对应文档（缺失 0）；低命中不是目标 ref 映射缺失造成。
- **命中高度集中**：top-5 有任意目标 ref 的 8 条（两 split 合）里，7 条是 `CAMPAIGN_END_WITHOUT_RENEWAL`（标志性 target 为 `marketing_campaign#…`），sparse 另有 1 条 `CONTRACT_EXPIRY_WAVE`（dev CASE-395）；hybrid 两臂仅命中 `CAMPAIGN_END_WITHOUT_RENEWAL`（7/8）。**其余 14 个机制在两 split 的 top-5 全部 0 命中**；locked_test 的 4 个命中题恰为 CAMPAIGN_END 的四条。说明当前 query（运行态摘要）→证据文档检索只对个别机制有效，不能宣称通用证据召回。
- **两臂对比**：locked_test 上 `any_ref_hit@5` sparse 6.7% vs hybrid_w0.3 6.7% vs hybrid_w1.0 6.7%，`full_set@5` 三臂均 0%；hybrid 的 MRR（0.050/0.053）略高于 sparse（0.039），hybrid_w1.0 的 @10 为 8.3%（5/60）vs 6.7%（4/60），但 dev 的 @5 hybrid 5.0% 反低于 sparse 6.7%。**没有观察到向量混合在 primary ref 召回上带来可靠提升**；不能按此结果改 locked 或调权重。
- **时延**：sparse 平均 213–228ms/查询；hybrid 平均 1830–1953ms/查询（约 8.5–9×，p95 ~1.9s）。原因是 `vector_index._sqlite_scores` 每次查询读取 3,898 条 card_meta 并分块执行多轮 `vec_cards` kNN（k 最大 500），再加 embedding；不是向量索引未生效。若后续保留 hybrid，需要先优化检索路径（单次 kNN/缓存元数据）并再评估。
- **口径差异**：计划文字写“symptom_text + metric_id”，本报告按计划给出的 CLI 默认值执行 `query_mode=symptom_metric_scope`（另含 scope/时间窗，均为运行态字段、不含 GT/标签）；未另跑 `symptom_metric` 消融，不能把本结果直接外推到其他 query 形式。
- **结论（最小交付）**：4,183 卡片向量索引重建成功且可用；`rag_cards_v2_eval.py` 的 sparse/hybrid_w0.3/hybrid_w1.0 三臂 dev+locked 正式产物已生成。但本轮证据**不支持“v2 卡片 RAG 有增益”**；只说明“向量索引已接回、在首版 query/融合权重/检索路径下没有可靠增益，且时延显著更高”。产物保留原样，不覆盖旧 v1 报告；后续应作为检索设计/效率优化问题，而不是写成 RAG 提效数字。

## 业务口径重评（2026-12-22 20:20 追加；原数字不改）

评价确认：本报告“异常摘要 → 精确命中某条具体证据 ref”的目标定义与业务问题错位（摘要里没有实体 ID、3,898 条模板化记录，语义检索不可解），且单次 RAG 不是真实多步调查。**因此本报告的 6.7% 只保留为旧口径结果，不再作为“向量 RAG 无效/有效”的结论。** 后续新评测见 [rag_cards_v2_business_report.md](rag_cards_v2_business_report.md)：

- **Task A 机制/先例检索**（异常案例卡池，新检索）：locked `any_same_mechanism@5` sparse 81.7% / hybrid_w0.3 83.3% / hybrid_w1.0 90.0%，`precision@5` 0.230/0.240/0.263（随机 0.058）；hybrid_w1.0 在 locked 的 precision@5 +0.033（配对 bootstrap CI `[+0.007,+0.060]`），但 dev 上 MRR 略低、两 split 不完全一致，只能作探索性正向信号，不能当稳定显著提升或据此改默认权重。
- **Task B 证据类型覆盖**（旧 trace 事后重评）：locked `any_target_type@5` sparse 28.3% / w0.3 30.0% / w1.0 43.3%；`all_target_types@5` 18.3%/18.3%/31.7%；`type recall@10` 0.267/0.333/0.558；top-5 scope 匹配约 90–92%、top-10 约 74–78%。**向量 w=1.0 对证据类型覆盖有提升；具体记录仍要结构化过滤/按 ID 回查。**
- 详细方法、口径、时延与边界见业务重评报告及 执行记录（内部材料，未随公开版分发） §5。

> 后续（2026-12-22 21:20）：第二轮 RAG 优化（向量单次 kNN、卡片池指标/类型先验）及正式结果见 [rag_cards_v2_optimized_report.md](rag_cards_v2_optimized_report.md) / 执行记录（内部材料，未随公开版分发） §6。本报告旧数字不改。
