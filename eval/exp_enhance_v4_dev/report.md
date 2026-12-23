# 经验增强归因：受控单轮对照报告

- 生成时间：2026-12-22T15:51:25
- split：`dev`；n/arm：60
- 性质：单轮、证据包给定的受控诊断实验；不是在线流量实验；同一批候选业务记录（无 role/mechanism/GT 标签）同时给各臂。
- 主指标：**traceable_primary_hit**（主因正确 + 证据引用全部来自候选记录 + 覆盖任一 primary_sufficient_set）；label-only `primary_hit` 与 witness 覆盖率同时报告。
- 模型：`deepseek-v4.1-flash`，temperature=0.2，max_tokens=8000；各臂同 prompt 骨架/输出契约/预算。

## 1. 主结果（按臂）

| 臂 | n | 可追溯主因命中 | label-only primary_hit | witness 覆盖 | 引用全部有效 | strict action | invalid | 平均 prompt tokens | 平均延迟 ms |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| cold_start | 60 | 30/60=50.0% | 50/60=83.3% | 31/60=51.7% | 55/60=91.7% | 50/60=83.3% | 1 | 2494 | 10708 |
| experience_cards | 60 | 44/60=73.3% | 53/60=88.3% | 44/60=73.3% | 55/60=91.7% | 53/60=88.3% | 0 | 5475 | 11916 |
| experience_verified | 60 | 46/60=76.7% | 47/60=78.3% | 47/60=78.3% | 57/60=95.0% | 47/60=78.3% | 0 | 5055 | 22512 |
| static_reference | 60 | 40/60=66.7% | 53/60=88.3% | 40/60=66.7% | 47/60=78.3% | 53/60=88.3% | 0 | 2933 | 10780 |

## 2. 配对比较（相对 cold_start）

| 对比（第二臂 vs cold_start） | 指标 | 第二臂 | cold_start | Δ | gains/losses | exact McNemar 双侧 p |
|---|---|---:|---:|---:|---|---:|
| experience_cards | traceable_primary_hit | 73.3% | 50.0% | +23.3% | 19/5 | 0.0066 |
| experience_cards | primary_hit | 88.3% | 83.3% | +5.0% | 5/2 | 0.4531 |
| experience_cards | witness_cov | 73.3% | 51.7% | +21.7% | 18/5 | 0.0106 |
| experience_cards | evidence_refs_valid | 91.7% | 91.7% | +0.0% | 5/5 | 1.0 |
| experience_cards | action_strict | 88.3% | 83.3% | +5.0% | 5/2 | 0.4531 |
| experience_verified | traceable_primary_hit | 76.7% | 50.0% | +26.7% | 24/8 | 0.007 |
| experience_verified | primary_hit | 78.3% | 83.3% | -5.0% | 7/10 | 0.6291 |
| experience_verified | witness_cov | 78.3% | 51.7% | +26.7% | 23/7 | 0.0052 |
| experience_verified | evidence_refs_valid | 95.0% | 91.7% | +3.3% | 5/3 | 0.7266 |
| experience_verified | action_strict | 78.3% | 83.3% | -5.0% | 7/10 | 0.6291 |
| static_reference | traceable_primary_hit | 66.7% | 50.0% | +16.7% | 17/7 | 0.0639 |
| static_reference | primary_hit | 88.3% | 83.3% | +5.0% | 5/2 | 0.4531 |
| static_reference | witness_cov | 66.7% | 51.7% | +15.0% | 16/7 | 0.0931 |
| static_reference | evidence_refs_valid | 78.3% | 91.7% | -13.3% | 4/12 | 0.0768 |
| static_reference | action_strict | 88.3% | 83.3% | +5.0% | 5/2 | 0.4531 |

## 3. 失败样例（可追溯主因未命中）

- **CASE-208**（期望 ONBOARDING_WAVE）：cold={'disposition': 'ATTRIBUTE', 'pred': 'ONBOARDING_WAVE', 'primary_hit': 1, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'ONBOARDING_WAVE', 'primary_hit': 1, 'witness_cov': 0, 'evidence_refs_valid': 0, 'traceable_primary_hit': 0, 'error': ''}
- **CASE-215**（期望 NON_RENEWAL_AT_RISK）：cold={'disposition': 'ATTRIBUTE', 'pred': 'CONTRACT_EXPIRY_WAVE', 'primary_hit': 0, 'witness_cov': 1, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'NON_RENEWAL_AT_RISK', 'primary_hit': 1, 'witness_cov': 1, 'evidence_refs_valid': 1, 'traceable_primary_hit': 1, 'error': ''}
- **CASE-224**（期望 PROMO_TRAFFIC_SPILLOVER）：cold={'disposition': 'ATTRIBUTE', 'pred': 'PROMO_TRAFFIC_SPILLOVER', 'primary_hit': 1, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'PROMO_TRAFFIC_SPILLOVER', 'primary_hit': 1, 'witness_cov': 1, 'evidence_refs_valid': 1, 'traceable_primary_hit': 1, 'error': ''}
- **CASE-233**（期望 CONTRACT_TERMINATION_WAVE）：cold={'disposition': 'ATTRIBUTE', 'pred': 'CONTRACT_EXPIRY_WAVE', 'primary_hit': 0, 'witness_cov': 0, 'evidence_refs_valid': 0, 'traceable_primary_hit': 0, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'CONTRACT_EXPIRY_WAVE', 'primary_hit': 0, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}
- **CASE-235**（期望 CARE_CALLBACK_WAVE）：cold={'disposition': 'ATTRIBUTE', 'pred': 'CARE_CALLBACK_WAVE', 'primary_hit': 1, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'CARE_CALLBACK_WAVE', 'primary_hit': 1, 'witness_cov': 1, 'evidence_refs_valid': 1, 'traceable_primary_hit': 1, 'error': ''}
- **CASE-250**（期望 RESOLUTION_QUALITY_DECLINE）：cold={'disposition': 'ATTRIBUTE', 'pred': 'RESOLUTION_QUALITY_DECLINE', 'primary_hit': 1, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'RESOLUTION_QUALITY_DECLINE', 'primary_hit': 1, 'witness_cov': 1, 'evidence_refs_valid': 1, 'traceable_primary_hit': 1, 'error': ''}
- **CASE-252**（期望 PRIORITY_MIX_SHIFT）：cold={'disposition': 'ATTRIBUTE', 'pred': 'PRIORITY_MIX_SHIFT', 'primary_hit': 1, 'witness_cov': 1, 'evidence_refs_valid': 1, 'traceable_primary_hit': 1, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'PRIORITY_MIX_SHIFT', 'primary_hit': 1, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}
- **CASE-255**（期望 PRIORITY_MIX_SHIFT）：cold={'disposition': 'ATTRIBUTE', 'pred': 'PRIORITY_MIX_SHIFT', 'primary_hit': 1, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'PRIORITY_MIX_SHIFT', 'primary_hit': 1, 'witness_cov': 1, 'evidence_refs_valid': 1, 'traceable_primary_hit': 1, 'error': ''}
- **CASE-257**（期望 NON_RENEWAL_AT_RISK）：cold={'disposition': 'ATTRIBUTE', 'pred': 'CONTRACT_EXPIRY_WAVE', 'primary_hit': 0, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'CONTRACT_EXPIRY_WAVE', 'primary_hit': 0, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}
- **CASE-259**（期望 CONTRACT_TERMINATION_WAVE）：cold={'disposition': 'ATTRIBUTE', 'pred': 'CONTRACT_TERMINATION_WAVE', 'primary_hit': 1, 'witness_cov': 1, 'evidence_refs_valid': 1, 'traceable_primary_hit': 1, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'NON_RENEWAL_AT_RISK', 'primary_hit': 0, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}
- **CASE-269**（期望 LEAD_CHANNEL_DROUGHT）：cold={'disposition': 'ATTRIBUTE', 'pred': 'CAMPAIGN_END_WITHOUT_RENEWAL', 'primary_hit': 0, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'CAMPAIGN_END_WITHOUT_RENEWAL', 'primary_hit': 0, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}
- **CASE-270**（期望 CAMPAIGN_END_WITHOUT_RENEWAL）：cold={'disposition': 'ATTRIBUTE', 'pred': 'CAMPAIGN_END_WITHOUT_RENEWAL', 'primary_hit': 1, 'witness_cov': 1, 'evidence_refs_valid': 1, 'traceable_primary_hit': 1, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'LEAD_CHANNEL_DROUGHT', 'primary_hit': 0, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}
- **CASE-295**（期望 EXPECTATION_GAP_AFTER_CHANGE）：cold={'disposition': 'ATTRIBUTE', 'pred': 'EXPECTATION_GAP_AFTER_CHANGE', 'primary_hit': 1, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'EXPECTATION_GAP_AFTER_CHANGE', 'primary_hit': 1, 'witness_cov': 1, 'evidence_refs_valid': 1, 'traceable_primary_hit': 1, 'error': ''}
- **CASE-297**（期望 ONBOARDING_WAVE）：cold={'disposition': 'ATTRIBUTE', 'pred': 'ONBOARDING_WAVE', 'primary_hit': 1, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'ONBOARDING_WAVE', 'primary_hit': 1, 'witness_cov': 1, 'evidence_refs_valid': 1, 'traceable_primary_hit': 1, 'error': ''}
- **CASE-303**（期望 ASSIGNEE_CAPACITY_OVERFLOW）：cold={'disposition': 'ATTRIBUTE', 'pred': 'ASSIGNEE_CAPACITY_OVERFLOW', 'primary_hit': 1, 'witness_cov': 0, 'evidence_refs_valid': 0, 'traceable_primary_hit': 0, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'ASSIGNEE_CAPACITY_OVERFLOW', 'primary_hit': 1, 'witness_cov': 1, 'evidence_refs_valid': 1, 'traceable_primary_hit': 1, 'error': ''}
- **CASE-317**（期望 CARE_CALLBACK_WAVE）：cold={'disposition': 'ATTRIBUTE', 'pred': 'CARE_CALLBACK_WAVE', 'primary_hit': 1, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'CARE_CALLBACK_WAVE', 'primary_hit': 1, 'witness_cov': 0, 'evidence_refs_valid': 0, 'traceable_primary_hit': 0, 'error': ''}
- **CASE-329**（期望 FW_RELEASE_REGRESSION）：cold={'disposition': 'ATTRIBUTE', 'pred': 'FW_RELEASE_REGRESSION', 'primary_hit': 1, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'FW_RELEASE_REGRESSION', 'primary_hit': 1, 'witness_cov': 1, 'evidence_refs_valid': 1, 'traceable_primary_hit': 1, 'error': ''}
- **CASE-331**（期望 CARE_CALLBACK_WAVE）：cold={'disposition': 'ATTRIBUTE', 'pred': 'CARE_CALLBACK_WAVE', 'primary_hit': 1, 'witness_cov': 1, 'evidence_refs_valid': 1, 'traceable_primary_hit': 1, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'CARE_CALLBACK_WAVE', 'primary_hit': 1, 'witness_cov': 0, 'evidence_refs_valid': 0, 'traceable_primary_hit': 0, 'error': ''}
- **CASE-333**（期望 NON_RENEWAL_AT_RISK）：cold={'disposition': 'ATTRIBUTE', 'pred': 'CONTRACT_TERMINATION_WAVE', 'primary_hit': 0, 'witness_cov': 0, 'evidence_refs_valid': 0, 'traceable_primary_hit': 0, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'NON_RENEWAL_AT_RISK', 'primary_hit': 1, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}
- **CASE-334**（期望 PROMO_TRAFFIC_SPILLOVER）：cold={'disposition': 'ATTRIBUTE', 'pred': 'PROMO_TRAFFIC_SPILLOVER', 'primary_hit': 1, 'witness_cov': 0, 'evidence_refs_valid': 1, 'traceable_primary_hit': 0, 'error': ''}；cards={'disposition': 'ATTRIBUTE', 'pred': 'PROMO_TRAFFIC_SPILLOVER', 'primary_hit': 1, 'witness_cov': 1, 'evidence_refs_valid': 1, 'traceable_primary_hit': 1, 'error': ''}

## 4. 边界

- 单轮、候选证据包由 harness 提供；不是完整 Agent 工具循环，不替代原 eval/experience_* 的 60×2。
- card 的 playbook 由 active 经验卡 + 机制目录 + source 双因素据足迹/示例确定性组装；只读 source（不读 dev/locked GT）。
- locked_test 为复用验证集（非 pristine）；dev 用于开发；两者均需在报告中如实披露。
- 结果只说明本合成数据、固定候选证据协议下的方向；不外推到真实业务因果或‘自进化’。