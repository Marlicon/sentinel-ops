# 门禁退步书面说明

- 检查时间：2026-12-10T10:20:05
- 基线 digest：d062d7cd01c6f1ae
- 当前 digest：06d1ac506d480bda

## 退步明细

| 模式 | split | 指标 | delta |
|---|---|---|---:|
| biz_rag | out_of_distribution | evidence_coverage | -0.0333 |

## 必须填写

### 1. 变更来源

本轮修复的三项叠加，均在未提交工作树中（基线 `d062d7cd01c6f1ae` 生成于泄漏期）：

- **源数据重建**：`scripts/generate_snapshot.py` 重写，异常注入改为只改 target 切片、`case_id` 改为不透明编号、维度真物化、比率类指标按 AVG 聚合。
- **检索层自排除**：`docs_for_task` 新增 `exclude_case_ids`，in-distribution 下剔除案例自身卡。
- **OOD 留出口径对齐 L2**：`store._maps_to_family` 改为只留出 `is_generic=false` 的案例派生卡，通用 SOP 保留（L2 §3.4 / §394）。
- **规则卡池通道修正**：`engine._retrieve_dual_channel` 对 SOP / 责任人池传 `use_vector=False`，并把规则卡移出通用池。
- **RRF 平局确定性决胜**：`retriever` 与 `build_hypotheses` 增加 BM25 归一化幅度次级键。

### 2. 根因

逐层 trace 定位到**验证层**（`verify_evidence`），非检索或归因缺陷：

- FIRMWARE_ONBOARDING 族的 9 个 case 在 out-of-distribution 下，该族证据文档按留出规则正确不可见；
- 剩余证据通道命中全部属于 SLA_BREACH 族（该族 case 症状文本确实含「SLA 超期率同步上升」，属伴随噪声变体的设计意图）；
- `verify_evidence` 判定「证据是否支撑 top 假设」时，top 假设为 FIRMWARE_ONBOARDING，与命中证据族不一致，`supported_count=0`，coverage 记 0.0。

即：这是**防泄漏生效后的正确结果**，而非证据召回退化。in-distribution 下该族证据覆盖为 1.0，未受影响。

### 3. 处置

**接受并更新基线。**

理由：

1. 该 delta 是留出规则生效的必然结果，不是能力退步——留出族证据本就不该被引用。
2. 旧基线无法与当前口径比对：`passed_case_ids` 使用旧 case_id 编码（`CASE-FIRM-01`），与当前不透明编号（`CASE-001`）不可比，`new_pass` 门禁因此把全部 case 误判为新增。
3. 关键指标未退步：biz_rag in-distribution acc@1 保持 1.000，OOD acc@1 由 0.000 恢复到 0.200（与泄漏期基线持平），三组消融梯度完整。

责任人：项目二开发（当前会话）。基线由 `service.adopt_baseline()` 写入，digest 更新为当前值。
