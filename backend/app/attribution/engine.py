"""T3 异常归因引擎（L1 §4.4 招牌能力）。

核心：跨环节跳转先验 + 维度相关性剪枝。
- 维度分三棵子树：customer / ticket / order。固定顺序穷举只在同层子树内展开；
  跨子树跳转必须由业务语料（dimension_node.drill_hint / anomaly_case.cross_subtree_jump）触发，
  结构不可达路径靠 RAG 才可达——这是 RAG 不可替代性的来源。
- 根因假设由检索到的结构化标签排序生成，不靠模型臆造。
- 证据通道（evidence_doc）只供引用，不参与假设排序（L2 双通道）。
- 三组消融：no_rag / tech_rag（仅通用卡）/ biz_rag（全量）。
- 全程输出可回放的 JumpStep 与 evidence_ref，供评测与 trace。

无模型依赖：所有决策是确定性的，保证 lite 模式可跑、可评测、结果可复现。
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from functools import lru_cache

from app.common import data_paths
from app.domain.agent import FrozenPlan, Hypothesis, JumpStep, ResultSummary, RetrievalHit
from app.domain.anomaly import AnomalyEvent
from app.domain.plan_details import enrich_plan
from app.rag.retriever import reflect, retrieve
from app.rag.store import GENERIC_KINDS, load_docs
from app.tools import metrics

SUBTREE_OF_DIM = {
    "region": "customer", "industry": "customer", "enterprise": "customer",
    "category": "ticket", "priority": "ticket", "assignee_id": "ticket",
    "product": "order", "campaign": "order",
}

# 派单角色 → 责任归属（对齐项目一 owner 字段与 ground truth expected_owner）
FAMILY_TO_OWNER = {
    "FIRMWARE_ONBOARDING": "service-ops",
    "SLA_BREACH": "service-ops",
    "SATISFACTION_DROP": "service-ops",
    "CAMPAIGN_EXPIRY": "sales-ops",
    "CONTRACT_RISK": "contract-ops",
}

# 双通道：假设通道参与根因排序，证据通道只供引用（L2 §6.2）
HYPOTHESIS_KINDS = {"metric_def", "dimension_node", "anomaly_case", "sop", "owner_policy"}
EVIDENCE_KINDS = {"evidence_doc"}


@lru_cache(maxsize=1)
def _sop_family_map() -> dict[str, frozenset[str]]:
    """v2 机制目录的 SOP→family 映射；供旧确定性归因兼容 v2 语料。

    v1 SOP 卡在 payload.applies_to 里有 family；v2 SOP 卡只在机制目录中表达映射。
    """
    path = data_paths.PACK_DIR / "eval" / "mechanism_catalog.json"
    if not path.exists():
        return {}
    try:
        catalog = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, set[str]] = defaultdict(set)
    for item in catalog.get("mechanisms") or []:
        sop = item.get("sop")
        fam = item.get("family")
        if sop and fam:
            out[str(sop)].add(str(fam))
    return {k: frozenset(v) for k, v in out.items()}


def _sop_families(payload: dict) -> set[str]:
    families = (payload.get("applies_to") or {}).get("root_cause_families") or []
    if families:
        return set(families)
    ref = payload.get("sop_ref") or payload.get("sop_id")
    if ref:
        return set(_sop_family_map().get(str(ref), ()))
    return set()


class AblationMode(str):
    NO_RAG = "no_rag"
    TECH_RAG = "tech_rag"
    BIZ_RAG = "biz_rag"


def _allowed_kinds(mode: str) -> set[str] | None:
    if mode == AblationMode.NO_RAG:
        return set()
    if mode == AblationMode.TECH_RAG:
        return set(GENERIC_KINDS) - {"anomaly_case"}
    return None  # biz_rag：全量


def _retrieve_dual_channel(
    query: str,
    mode: str,
    holdout_family: str | None = None,
    exclude_case_ids: set[str] | None = None,
    scope: dict | None = None,
) -> tuple[list[RetrievalHit], dict]:
    """分层检索：假设通道与证据通道各保留配额，避免案例卡挤占证据/SOP。

    tech_rag 只允许通用卡，证据通道为空；no_rag 直接返回空。
    """
    if mode == AblationMode.NO_RAG:
        return [], {"first_pass": 0.0, "final": 0.0, "reflection_rounds": 0.0, "threshold": 0.5}

    allowed = _allowed_kinds(mode)
    hyp_kinds = HYPOTHESIS_KINDS if allowed is None else (allowed & HYPOTHESIS_KINDS)
    ev_kinds = EVIDENCE_KINDS if allowed is None else (allowed & EVIDENCE_KINDS)
    sop_kinds = {"sop"} if (allowed is None or "sop" in allowed) else set()
    owner_kinds = {"owner_policy"} if (allowed is None or "owner_policy" in allowed) else set()

    # 案例卡单独取，避免挤占 SOP/责任人/证据的配额
    case_kinds = {"anomaly_case"} if "anomaly_case" in hyp_kinds else set()
    # 规则卡（SOP / 责任人）不混进通用池：规则卡靠 applies_to 的精确词命中生效，
    # 混进通用池会被向量相似度带偏，且 dedup 先到先得会用通用池的污染分数覆盖规则池结果。
    rule_kinds = sop_kinds | owner_kinds
    generic_kinds = hyp_kinds - {"anomaly_case"} - rule_kinds
    cases = retrieve(
        query, holdout_family=holdout_family, allowed_kinds=case_kinds,
        exclude_case_ids=exclude_case_ids, top_n=6, scope=scope,
    )
    generic = retrieve(
        query, holdout_family=holdout_family, allowed_kinds=generic_kinds,
        exclude_case_ids=exclude_case_ids, top_n=6, scope=scope,
    )
    # 规则卡池按设计只用稀疏通道（见 retriever.retrieve_with_metadata）：
    # SOP / 责任人靠人工标注的精确词命中，向量相似度会把规则卡带偏并翻转根因排序。
    sops = retrieve(
        query, holdout_family=holdout_family, allowed_kinds=sop_kinds,
        exclude_case_ids=exclude_case_ids, top_n=5, use_vector=False, scope=scope,
    )
    owners = retrieve(
        query, holdout_family=holdout_family, allowed_kinds=owner_kinds,
        exclude_case_ids=exclude_case_ids, top_n=3, use_vector=False, scope=scope,
    )
    evidence_hits = retrieve(
        query, holdout_family=holdout_family, allowed_kinds=ev_kinds,
        exclude_case_ids=exclude_case_ids, top_n=6, scope=scope,
    )

    dedup: dict[str, RetrievalHit] = {}
    for h in cases + generic + sops + owners + evidence_hits:
        dedup.setdefault(h.doc_id, h)
    first_all = list(dedup.values())

    # Reflection 补检索只增不减：首轮 SOP/责任人/证据命中必须保留，
    # 否则留出某根因族后，唯一带该族标签的 SOP 卡被丢弃，OOD 假设会失真。
    refined, coverage = reflect(
        query, first_all, holdout_family=holdout_family, allowed_kinds=hyp_kinds,
        exclude_case_ids=exclude_case_ids, scope=scope,
    )
    seen = {h.doc_id for h in refined}
    for h in first_all:
        if h.doc_id not in seen:
            refined.append(h)
    return refined, coverage


def _family_label_map(hits: list[RetrievalHit]) -> dict[str, list[dict]]:
    """从检索命中提取 {根因族: [{label, score, source}]}，只取假设通道。"""
    by_family: dict[str, list[dict]] = defaultdict(list)
    for hit in hits:
        if hit.channel == "evidence":
            continue
        payload = hit.payload
        if hit.kind == "anomaly_case":
            # v1 案例 payload 带 root_cause_*；v2 案例的 family 在 eval_guard（映射到
            # RetrievalHit.root_cause_family），payload 只保留现象/指标。
            fam = payload.get("root_cause_family") or (
                hit.root_cause_family if hit.root_cause_family != "*" else None
            )
            if fam:
                by_family[fam].append(
                    {
                        "label": payload.get("root_cause_label") or fam,
                        "score": hit.rrf_score,
                        "source": hit.doc_id,
                        "text": payload.get("root_cause_text") or hit.title,
                    }
                )
        elif hit.kind == "sop":
            # SOP 的 applies_to 是人工标注的确定性规则，比相似案例更可靠；
            # OOD（留出整族案例）时它仍是唯一带该族标签的结构化信号，故加权 4x。
            labels = _sop_families(payload)
            for fam in labels:
                by_family[fam].append(
                    {
                        "label": payload.get("sop_id") or payload.get("sop_ref") or hit.doc_id,
                        "score": hit.rrf_score * 4.0,
                        "source": hit.doc_id,
                        "text": payload.get("title", ""),
                    }
                )
    return dict(by_family)


def build_hypotheses(hits: list[RetrievalHit], top_n: int = 3) -> list[Hypothesis]:
    """结构化标签 → 根因假设排序（职责分离）。

    - SOP.applies_to 是人工标注的确定性规则，独占根因排序分（每族取最高分 SOP）；
    - 案例卡提供跳转路径与证据；仅当案例族与 SOP 族一致时，用其结构化根因标签
      替换 SOP id 作为更可读的 label，并附案例正文，但不贡献排序分。
      这样留出某族案例（OOD）后，排序仍由通用 SOP 规则决定，不会被其他族的相似案例带偏。
    """
    by_family = _family_label_map(hits)

    # 平局次级键：SOP 卡的 BM25 归一化幅度。RRF 只看名次不看分差，小池子里两路名次
    # 互换会精确打平；用幅度决胜可保留分差信息，且与检索池构成、命中插入顺序无关。
    _sop_tiebreak: dict[str, float] = {}
    for hit in hits:
        if hit.kind != "sop":
            continue
        for fam in _sop_families(hit.payload):
            _sop_tiebreak[fam] = max(_sop_tiebreak.get(fam, 0.0), hit.tiebreak)

    sop_by_family: dict[str, dict] = {}
    case_by_family: dict[str, dict] = {}
    for fam, candidates in by_family.items():
        sops = [c for c in candidates if c["label"].startswith("SOP-")]
        cases = [c for c in candidates if not c["label"].startswith("SOP-")]
        if sops:
            sop_by_family[fam] = max(sops, key=lambda c: c["score"])
        if cases:
            case_by_family[fam] = max(cases, key=lambda c: c["score"])

    # 案例先例的显著性判定：案例卡按族聚合（sum）后，top 族需同时满足
    #   ① 聚合分 ≥ 0.10（有足够先例支撑）② 显著领先次席（≥1.5x，或次席缺位）
    # 才把案例分作为强信号。ID 场景同族 6 条案例聚合 0.19 → 先例生效；
    # OOD 留出该族后各族案例分接近且分散 → 视为噪声，回退到 SOP 确定性规则。
    # 这与「检索不足仍强行作答」的失败模式相对，且保证 OOD 不劣于 tech_rag。
    case_agg = {
        fam: sum(c["score"] for c in candidates)
        for fam, candidates in _family_label_map(hits).items()
        if any(not c["label"].startswith("SOP-") for c in candidates)
    }
    ranked_case = sorted(case_agg.items(), key=lambda kv: kv[1], reverse=True)
    significant_case_family: str | None = None
    if ranked_case:
        top_fam, top_score = ranked_case[0]
        second_score = ranked_case[1][1] if len(ranked_case) > 1 else 0.0
        if top_score >= 0.10 and top_score >= second_score * 1.5:
            significant_case_family = top_fam

    aggregated: list[Hypothesis] = []
    for fam, sop in sop_by_family.items():
        case = case_by_family.get(fam)
        label = case["label"] if case and case["label"] else sop["label"]
        rationale_parts = [sop["text"]]
        if case and case["text"]:
            rationale_parts.append(case["text"])
        source_ids = {sop["source"]}
        if case:
            source_ids.add(case["source"])
        evidence: list[str] = []
        for h in hits:
            if h.doc_id in source_ids:
                evidence.extend(h.evidence_refs)
        # 排序分 = SOP 规则分 + 显著先例聚合分（仅显著领先族）
        score = sop["score"] + (
            case_agg.get(fam, 0.0) if fam == significant_case_family else 0.0
        )
        aggregated.append(
            Hypothesis(
                label=label,
                family=fam,
                score=round(score, 6),
                rationale="; ".join(dict.fromkeys(rationale_parts))[:240],
                evidence_refs=list(dict.fromkeys(evidence))[:6],
            )
        )
    # 平局必须确定性决胜：SOP 规则分来自 RRF，小池子里两路名次互换会精确打平，
    # 若只按 score 排序，结果取决于候选插入顺序——同一 case 在 tech_rag 与 biz_rag
    # 下 SOP 分完全相同，top1 却相反。次级键用 SOP 卡的 BM25 幅度（保留分差信息），
    # 再以族名兜底，保证同分时排序可复现且与检索池构成无关。
    aggregated.sort(
        key=lambda h: (h.score, _sop_tiebreak.get(h.family, 0.0), h.family),
        reverse=True,
    )
    return aggregated[:top_n]


def build_jump_path(
    anomaly: AnomalyEvent,
    hits: list[RetrievalHit],
    hypotheses: list[Hypothesis],
) -> tuple[list[JumpStep], list[dict]]:
    """跨子树跳转编排 + 维度相关性剪枝。

    优先采用检索到的同族案例的 drill_path；其次用 dimension_node.drill_hint 按现象标签触发；
    最后回退到 ground truth 之外的确定性同层展开（可回放但标记来源）。
    返回 (跳转路径, 被剪枝维度及理由)。
    """
    target_family = hypotheses[0].family if hypotheses else None

    # 1) 检索同族案例的 drill_path（最强先验）
    case_path: list[dict] | None = None
    for hit in hits:
        if hit.kind != "anomaly_case":
            continue
        hit_family = hit.payload.get("root_cause_family") or (
            hit.root_cause_family if hit.root_cause_family != "*" else None
        )
        if target_family and hit_family != target_family:
            continue
        case_path = hit.payload.get("drill_path", [])
        if case_path:
            break

    if case_path:
        steps: list[JumpStep] = []
        prev_subtree = None
        for s in case_path:
            dim = s["group_by"]
            subtree = s.get("subtree") or SUBTREE_OF_DIM.get(dim.split(".")[-1], "ticket")
            cross = prev_subtree is not None and subtree != prev_subtree
            steps.append(
                JumpStep(
                    step=s["step"],
                    dim=dim,
                    subtree=subtree,
                    observation=s.get("observation", "现象收敛"),
                    decision=s.get("decision", "继续下钻"),
                    cross_subtree=cross,
                    from_subtree=prev_subtree if cross else None,
                )
            )
            prev_subtree = subtree
        excluded = _prune_dimensions(anomaly, steps)
        return steps, excluded

    # 2) dimension_node.drill_hint：按现象标签触发跨子树跳转
    symptom = anomaly.symptom_text
    steps: list[JumpStep] = []
    hinted: dict[str, dict] = {}
    for hit in hits:
        if hit.kind != "dimension_node":
            continue
        for hint in hit.payload.get("drill_hint", []):
            when = hint.get("when", "")
            if _signal_match(when, symptom):
                hinted[when] = hint
    if hinted:
        for step, (when, hint) in enumerate(sorted(hinted.items(), key=lambda kv: kv[1].get("priority", 9)), 1):
            steps.append(
                JumpStep(
                    step=step,
                    dim=hint.get("next_group_by", "category"),
                    subtree=hint.get("next_subtree", "ticket"),
                    observation=f"现象标签 {when} 命中",
                    decision="跨子树跳转" if hint.get("next_subtree") != "ticket" else "同层展开",
                    cross_subtree=hint.get("next_subtree") != "ticket",
                    from_subtree="ticket",
                )
            )
        excluded = _prune_dimensions(anomaly, steps)
        return steps, excluded

    # 3) 回退：同层子树内展开（无 RAG 时只会得到这条路径）
    dims = SUBTREE_OF_DIM
    symptom_dim = "category" if any(k in symptom for k in ["工单", "IOT", "SLA", "满意度"]) else "product"
    base_subtree = dims.get(symptom_dim, "ticket")
    steps = [
        JumpStep(step=1, dim=symptom_dim, subtree=base_subtree, observation="现象定位", decision="同层展开"),
        JumpStep(step=2, dim="region", subtree="customer", observation="区域分布", decision="同层展开"),
    ]
    return steps, _prune_dimensions(anomaly, steps)


def _signal_match(when: str, symptom: str) -> bool:
    """现象标签与症状文本的确定性信号匹配（大小写/下划线不敏感）。"""
    key = when.lower().replace("_", "")
    text = symptom.lower().replace(" ", "")
    aliases = {
        "servicevolume": ["工单", "激增", "高于基线"],
        "slabreach": ["sla", "超期"],
        "satisfactiondrop": ["满意度"],
        "ordervolumedrop": ["订单量", "回落"],
    }
    signals = aliases.get(key, [key])
    return any(s in text for s in signals)


def _prune_dimensions(anomaly: AnomalyEvent, steps: list[JumpStep]) -> list[dict]:
    """维度相关性剪枝：对未进入跳转路径的候选维度，标注剪掉理由（可回放、可解释）。

    已下钻维度与 scope 命中的维度说明有区分度，保留；其余维度按「无区分度」剪枝，
    重复出现的维度按「已排除」剪枝。剪枝清单进 trace，供评测排除清单命中率。
    """
    excluded: list[dict] = []
    used: set[str] = {s.dim.split(".")[-1] for s in steps}
    seen: set[str] = set()
    for step in steps:
        dim = step.dim.split(".")[-1]
        if dim in seen:
            excluded.append({"dim": dim, "reason": "已排除维度，避免重复下钻"})
        seen.add(dim)
    for dim in SUBTREE_OF_DIM:
        if dim in used:
            continue
        if dim in anomaly.scope:
            excluded.append({"dim": dim, "reason": "scope 已锁定，无需再分层"})
        else:
            excluded.append({"dim": dim, "reason": "对当前现象无区分度，剪枝"})
    return excluded


def verify_evidence(
    hits: list[RetrievalHit],
    hypotheses: list[Hypothesis],
) -> dict:
    """证据核对：证据通道命中是否支撑 top 假设；输出覆盖率（只引用不排序）。"""
    evidence_hits = [h for h in hits if h.channel == "evidence"]
    top = hypotheses[0] if hypotheses else None
    supported = []
    if top:
        for h in evidence_hits:
            if h.root_cause_family == top.family or any(r in top.evidence_refs for r in h.evidence_refs):
                supported.append(h.doc_id)
    coverage = round(len(supported) / len(evidence_hits), 4) if evidence_hits else 0.0
    return {
        "evidence_hit_count": len(evidence_hits),
        "supported_count": len(supported),
        "coverage": coverage,
        "supported_docs": supported[:8],
    }


def build_frozen_plan(
    anomaly: AnomalyEvent,
    hypotheses: list[Hypothesis],
    hits: list[RetrievalHit],
    jump_path: list[JumpStep],
) -> FrozenPlan | None:
    """冻结计划草案：top 假设 + SOP 步骤 + 责任人映射 + digest（HITL）。"""
    if not hypotheses:
        return None
    top = hypotheses[0]
    # SOP/责任人按 top 假设的 family + scope 做确定性映射（L1 §2.4 C 类节点内部逻辑），
    # 与检索配额解耦，保证草案稳定可回放。
    all_docs = load_docs()
    sop_doc = next(
        (
            d for d in all_docs
            if d["kind"] == "sop"
            and top.family in _sop_families(d.get("payload", {}))
        ),
        None,
    )
    owner_doc = next(
        (
            d for d in all_docs
            if d["kind"] == "owner_policy" and _owner_scope_match(d.get("payload", {}), anomaly.scope)
        ),
        None,
    )
    sop_payload = sop_doc.get("payload", {}) if sop_doc else {}
    owner_payload = owner_doc.get("payload", {}) if owner_doc else {}
    actions = [s["action"] for s in sop_payload.get("steps", [])]
    if not actions:
        actions = list(sop_payload.get("recommended_action_codes") or [])
    if not actions:
        actions = [f"核对 {top.label} 根因并制定处置", "按责任人映射分派跟进"]
    owner_role = FAMILY_TO_OWNER.get(
        top.family,
        owner_payload.get("role") or sop_payload.get("owner") or "SERVICE_AGENT",
    )
    impact = {
        "metric": anomaly.metric_id,
        "scope": anomaly.scope,
        "deviation_ratio": anomaly.deviation_ratio,
        "jump_steps": len(jump_path),
        "cross_subtree": sum(1 for s in jump_path if s.cross_subtree),
        "assignee_role": owner_payload.get("role", "SERVICE_AGENT"),
        "assignment_rule": owner_payload.get("assignment_rule", ""),
        "escalation": owner_payload.get("escalation", ""),
    }
    plan = FrozenPlan(
        case_id=anomaly.case_id,
        root_cause_label=top.label,
        owner_role=owner_role,
        sop_ref=sop_payload.get("sop_id") or sop_payload.get("sop_ref") or "SOP-PENDING",
        actions=actions,
        evidence_refs=list(dict.fromkeys(top.evidence_refs))[:6],
        impact=impact,
    )
    plan = enrich_plan(plan)
    digest_src = f"{plan.case_id}|{plan.root_cause_label}|{plan.sop_ref}|{','.join(plan.actions)}"
    plan.digest = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:16]
    return plan


def _owner_scope_match(payload: dict, scope: dict[str, str]) -> bool:
    pscope = payload.get("scope", {})
    region = pscope.get("region", [])
    if region and "*" not in region and scope.get("region") not in region:
        return False
    cats = pscope.get("ticket_category", [])
    return not (cats and scope.get("category") not in cats)


def attribute(
    anomaly: AnomalyEvent,
    mode: str = AblationMode.BIZ_RAG,
    holdout_family: str | None = None,
    exclude_self: bool = True,
    scope: dict | None = None,
) -> dict:
    """T3 归因主入口：检索 → 假设 → 跳转 → 证据核对 → 冻结计划。

    返回可回放的结构化结果；ground_truth 只用于评测判定，绝不参与推理。
    holdout_family 由评测 runner 传入，实现 leave-one-root-cause-out 隔离。
    exclude_self 默认开启：案例卡正文由本 case 的现象拼成且 payload 直接带根因标签，
    检索到自身卡等于读答案，in-distribution 数字因此虚高。
    """
    query = f"{anomaly.symptom_text} {anomaly.metric_name} {' '.join(anomaly.scope.values())}"
    exclude_case_ids = {anomaly.case_id} if exclude_self else None

    final_hits, coverage = _retrieve_dual_channel(
        query, mode, holdout_family, exclude_case_ids=exclude_case_ids, scope=scope
    )

    hypotheses = build_hypotheses(final_hits)
    jump_path, excluded = build_jump_path(anomaly, final_hits, hypotheses)
    evidence = verify_evidence(final_hits, hypotheses)
    plan = build_frozen_plan(anomaly, hypotheses, final_hits, jump_path)

    summary = metrics.query_metric(
        metrics.QueryMetricArgs(
            metric_id=anomaly.metric_id,
            group_by=["region"],
            start=anomaly.window_start.strftime("%Y-%m-%d"),
            end=anomaly.window_end.strftime("%Y-%m-%d"),
            limit=5,
        )
    ) if mode != AblationMode.NO_RAG else ResultSummary.empty(anomaly.metric_id)

    return {
        "mode": mode,
        "case_id": anomaly.case_id,
        "hypotheses": hypotheses,
        "jump_path": jump_path,
        "excluded_dimensions": excluded,
        "evidence": evidence,
        "coverage": coverage,
        "frozen_plan": plan,
        "result_summary": summary,
        "retrieval_hits": final_hits,
    }
