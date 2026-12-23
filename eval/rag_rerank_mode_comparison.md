# Rerank 模式对照（R2）

生成时间：2026-12-17T16:43:37

模型：`BAAI/bge-reranker-v2-m3-int8`（fastembed TextCrossEncoder，8 threads，top-20 候选，仅 opt-in）；LLM `deepseek-v4.1-flash` 因未启用 `SENTINEL_LLM_USE_FOR_RERANK`（skipped）没有产出数字。

## 难例 test（43 条，含 6 条 no_answer；其中 37 条计分）

| 配置 | rerank | recall@5 | MRR@10 | 引用正确率 | doc 版本正确率 | false answer | rerank p50 ms | rerank p95 ms | tokens |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| structured_w0.3_rerank_routed | lexical | 0.9459 | 0.8012 | 0.7027 | 0.8649 | 0 | 10.0 | 32.0 | 0 |
| structured_w0.3_cross_encoder_routed | cross_encoder | 0.9730 | 0.8680 | 0.7838 | 0.8378 | 0 | 4379.0 | 10070.7 | 0 |

旧集 136 条（同管线 lexical routed vs cross_encoder routed）：

| 配置 | recall@5 | MRR@10 | 引用正确率 | doc 版本正确率 |
| --- | ---: | ---: | ---: | ---: |
| lexical routed | 0.9926 | 0.9945 | 0.9853 | 0.9926 |
| cross_encoder routed | 0.9926 | 0.9890 | 0.9853 | 0.9853 |

## 结论

- 难例 test 上 cross-encoder 的 recall@5 从 0.9459 升到 0.9730、引用正确率从 0.7027 升到 0.7838；但 MRR/延迟代价明显（p95 10.07s，远超本阶段 300ms/query 的本地预算）。
- 旧集 136 条上 cross-encoder 的 recall@5/引用正确率不变（0.9926/0.9853），但 MRR@10 从 0.9945 降到 0.9890、doc 版本正确率从 0.9926 降到 0.9853，出现退步。
- 因此 cross-encoder 仅保留为 opt-in 的 `rerank_mode=cross_encoder`，**不设为默认**；默认在线制度块检索仍用 lexical routed。
- LLM rerank 配置在本次报告里 status=skipped（llm_not_configured_or_disabled），没有用任何数字填空。
