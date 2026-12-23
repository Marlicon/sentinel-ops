# -*- coding: utf-8 -*-
"""经验增强归因：受控单轮对照实验（cold_start / experience_cards / static_reference）。

定位
----
这是对“经验库承载机制 playbook 是否强化归因”的**受控诊断实验**，不是在线流量实验：
- 所有臂使用同一批候选业务记录（只含 ref + 业务字段，不含 role/mechanism/GT 标签）；
- 同一模型、temperature=0.2、同一输出契约与 max_tokens；
- 唯一差异是“机制知识以什么形式提供”：
  * cold_start：仅本指标候选机制的 ID/owner/SOP/动作词表（无机制说明/规则/统计）；
  * experience_cards：本指标匹配的 active 经验卡 → 机制 playbook + 来源双因证据足迹 +
    少量 source 示例 + 首选动作/成功率统计（不读取 locked/dev GT）；
  * static_reference：本指标候选机制的完整静态目录（signals/证据规则/动作），用于判断
    经验卡是否能接近/替代硬编码 prompt；
  * experience_verified（可选）：先按经验卡逐候选计数，再选主因（两段式，额外 1 次调用）。

主指标
------
traceable_primary_hit（可追溯主因命中）：disposition=ATTRIBUTE 且 root_cause_label 正确，
且 evidence_refs 全部来自本轮候选记录，并覆盖任一 primary_sufficient_set。
同时报告 label-only primary_hit、witness_set_coverage、evidence_refs_valid、strict action、
draft 率、token/延迟与失败样例。

注意：本 runner 是“单轮、证据包给定”的受控实验，不替代项目原有经验 60×2（那套是工具循环），
也不修改 eval/experience_* 旧产物；输出必须写到独立 --output-dir。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import math
import os
import sys
import time
import uuid
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("SENTINEL_LLM_TEMPERATURE", "0.2")

from app.experience import playbook  # noqa: E402
from app.llm.client import chat_once, parse_json  # noqa: E402
from app.config import settings  # noqa: E402

DEFAULT_ARMS = ("cold_start", "experience_cards", "static_reference")
ARM_LABELS = {
    "cold_start": "冷启动：机制 ID/owner/SOP/动作词表",
    "experience_cards": "经验增强：按指标经验 playbook 卡",
    "static_reference": "静态完整目录（本指标候选）",
    "experience_verified": "经验增强+证据计数核验",
}
PRIMARY = "traceable_primary_hit"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# prompts
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """你是政企服务运营平台的高级异常归因分析师。你只能根据题面异常和本轮给定的候选业务记录，从候选机制中判断主机制，并给出证据引用与整改动作。

硬规则：
1) root_cause_label 必须是候选机制列表中的 mechanism_id，不得写族名或自造名称；
2) evidence_refs 只能引用“候选业务记录”中出现的 ref，不能编造，也不能把机制/卡号当证据；
3) actions 使用机制信息中给出的动作代码；
4) 不能因为某个机制排在前面（或某张经验卡出现）就选它，必须用候选业务记录中的具体事实支撑；
5) 本题集为已确认存在主机制的异常；请尽量给出 ATTRIBUTE 结论；只有确实没有任何候选机制能得到候选记录支持时才 ABSTAIN；
6) 可能有多个机制同时存在（双因）：主导（primary）机制通常留下更强的证据足迹（满足其证据要求的同模式记录更多、影响更大）；伴随的次要机制只能作为次因。请逐一核对所有候选机制后选择证据支持最强、记录最多的那个作为主因；
7) 判定流程：对每个候选机制，逐条检查候选记录是否满足其证据要求（数量、日期、状态、类别、同/不同企业或处理人、描述关键词等全部条件），并数出有效记录数；只把满足全部条件的机制列为候选结论。若多个机制都满足，优先选择有效记录数明显更多、且满足更严格硬条件（如特定状态/窗口/多企业簇）的那个；不要因为少数几条记录就选它；
8) 证据引用规范：evidence_refs 只引用与所选机制证据要求匹配的关键业务记录（通常 2–4 条，最多 6 条），并要能组成至少一组完整证据组合（如 2 条同模式合同/工单/低分评价）；不要引用另一机制的记录、不要用无关支持记录凑数，也不要只引用一条就宣称充分。

只输出一个合法 JSON 对象，不要代码块，不要额外解释。输出字段：
{"disposition":"ATTRIBUTE","root_cause_label":"<mechanism_id>","owner_role":"<owner>","sop_ref":"<SOP>","actions":["<action_code>"],"evidence_refs":["<ref>"],"reason":"<20-80字依据>"}"""


def _render_evidence_conflict() -> str:
    """预留：本轮不启用 distractor 注入；保留函数以避免误以为有额外证据。"""
    return ""


def _drill_hint(card: dict[str, Any]) -> list[str]:
    return [str(h) for h in (card.get("diagnosis_hints") or []) if "下钻维度" in str(h) or "证据类型" in str(h)]


def _render_experience_card(card: dict[str, Any], mechanism: dict[str, Any], footprint: dict, example: dict) -> str:
    text = playbook.render_playbook_card(card, mechanism, footprint=footprint, example=example)
    # 经验卡也带出 owner/SOP，保证完整草案字段与静态目录一致；仍是 playbook 的一部分
    owner_line = f"负责角色：{mechanism.get('owner')}；SOP：{mechanism.get('sop')}；"
    return text.replace("首选动作：", owner_line + "首选动作：", 1)


def build_user_prompt(arm: str, event: dict[str, Any], cards: list[dict[str, Any]],
                      mechanisms: list[dict[str, Any]], footprints: dict, examples: dict,
                      evidence_text: str, evidence_refs: list[str]) -> str:
    metric_id = str(event["metric_id"])
    metric_cards = playbook.cards_for_metric(cards, metric_id)
    by_id = {str(c.get("mechanism_id")): c for c in metric_cards}
    m_by_id = {str(m["mechanism_id"]): m for m in mechanisms}
    scope = "、".join(f"{k}={v}" for k, v in (event.get("scope") or {}).items()) or "全局"
    parts = [
        "【异常现象】",
        f"现象: {event['symptom_text']}",
        f"指标: {event['metric_name']}（{metric_id}）",
        f"观察值 {event['observed_value']}，基线 {event['baseline_value']}，偏离 {float(event['deviation_ratio']):.2f} 倍，z={event['zscore']}",
        f"范围: {scope}；时间窗: {str(event['window_start'])[:10]} ~ {str(event['window_end'])[:10]}",
        "",
    ]
    if arm == "cold_start":
        parts += ["【本指标候选机制（仅机制编码/owner/SOP/动作词表，无机制说明或证据规则）】",
                  playbook.render_cold_index(cards, mechanisms, metric_id)]
    elif arm == "experience_cards":
        parts += [f"【本指标候选机制经验卡（共 {len(metric_cards)} 张；含来源双因证据足迹与来源示例；全部需用当前证据核验）】"]
        for card in metric_cards:
            mid = str(card["mechanism_id"])
            parts.append(_render_experience_card(card, m_by_id[mid], footprints.get(mid), examples.get(mid)))
            parts.append("")
    elif arm == "static_reference":
        parts += [f"【本指标候选机制（静态完整目录，共 {len(metric_cards)} 个）】"]
        for card in metric_cards:
            mid = str(card["mechanism_id"])
            parts.append(playbook.render_static_entry(m_by_id[mid]))
            parts.append("")
    else:
        raise ValueError(f"unsupported prompt arm: {arm}")
    parts += [
        "【本轮候选业务记录（仅这些 ref 可写入 evidence_refs；包含真实记录与无关干扰；请自行按证据规则筛选）】",
        evidence_text,
        "",
        "【作答】只输出一个 JSON 对象。",
    ]
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# one arm/case
# ---------------------------------------------------------------------------

def _judge(event: dict[str, Any], data: dict[str, Any], candidate_refs: list[str]) -> dict[str, Any]:
    expected = str(event["ground_truth"]["primary_mechanism_id"])
    expected_actions = {str(x) for x in (event["ground_truth"].get("expected_actions") or [])}
    disposition = str(data.get("disposition") or "").upper()
    pred = str(data.get("root_cause_label") or "").strip()
    if disposition not in {"ATTRIBUTE", "ABSTAIN", "CLARIFY", "FLAG_PREMISE"}:
        disposition = "ATTRIBUTE" if pred else "INVALID"
    actions = [str(x) for x in (data.get("actions") or []) if str(x).strip()]
    refs = []
    seen = set()
    for x in data.get("evidence_refs") or []:
        sx = str(x).strip()
        if sx and sx not in seen:
            seen.add(sx)
            refs.append(sx)
    valid_pool = set(candidate_refs)
    all_returned = bool(refs) and set(refs) <= valid_pool
    gt_sets = event["ground_truth"].get("evidence", {}).get("primary_sufficient_sets") or []
    witness = any(set(g) <= set(refs) for g in gt_sets)
    attr = disposition == "ATTRIBUTE"
    label_ok = attr and pred == expected
    return {
        "case_id": event["case_id"],
        "expected": expected,
        "metric_id": event["metric_id"],
        "disposition": disposition,
        "pred": pred,
        "draft": int(attr and bool(pred)),
        "primary_hit": int(label_ok),
        "evidence_refs": refs,
        "evidence_refs_valid": int(all_returned),
        "witness_cov": int(attr and witness),
        "traceable_primary_hit": int(label_ok and all_returned and witness),
        "actions": actions,
        "action_strict": int(attr and bool(actions) and set(actions) == expected_actions),
        "action_cov": (len(set(actions) & expected_actions) / len(expected_actions)) if (attr and expected_actions) else 0.0,
        "candidate_count": len(candidate_refs),
    }


def _call_model(system: str, user: str, *, max_tokens: int, timeout: float) -> tuple[dict[str, Any], dict[str, Any]]:
    """返回 (parsed_json, usage_meta)。失败/空文本时 parsed={}。"""
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "latency_ms": 0, "error": "", "raw": ""}
    t0 = time.time()
    try:
        resp = chat_once(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            feature="experience_enhance", temperature=0.2, max_tokens=max_tokens, timeout=timeout,
        )
        usage["prompt_tokens"] = int(resp.prompt_tokens or 0)
        usage["completion_tokens"] = int(resp.completion_tokens or 0)
        usage["raw"] = (resp.text or "")[:6000]
        usage["latency_ms"] = int((time.time() - t0) * 1000)
        if not resp.text:
            usage["error"] = "empty_content"
            return {}, usage
        return parse_json(resp.text), usage
    except Exception as exc:  # noqa: BLE001
        usage["latency_ms"] = int((time.time() - t0) * 1000)
        usage["error"] = f"{type(exc).__name__}: {exc}"[:300]
        return {}, usage


def run_case(event: dict[str, Any], arm: str, *, cards, mechanisms, footprints, examples,
             by_case, evidence_rows, max_tokens: int, timeout: float) -> dict[str, Any]:
    case_id = str(event["case_id"])
    evidence_text, candidate_refs, _ = playbook.load_evidence_packet(case_id, by_case)
    if arm == "experience_verified":
        # 两段式：先按经验卡逐候选计数，再选择主因；见 eval 说明。实现保持与 experience_cards 同一卡内容。
        count_prompt = _build_count_prompt(event, cards, mechanisms, footprints, examples, evidence_text, candidate_refs)
        data = _verified_choice(
            event, count_prompt, cards, mechanisms, footprints, examples,
            max_tokens, timeout, candidate_refs,
        )
        meta = data.pop("_meta")
        row = _judge(event, data, candidate_refs)
        row.update(meta)
        row.update({"arm": arm, "run_id": "", "card_ids": [str(c["mechanism_id"]) for c in playbook.cards_for_metric(cards, event["metric_id"])]})
        return row
    user = build_user_prompt(arm, event, cards, mechanisms, footprints, examples, evidence_text, candidate_refs)
    data, meta = _call_model(SYSTEM_PROMPT, user, max_tokens=max_tokens, timeout=timeout)
    row = _judge(event, data, candidate_refs)
    row.update(meta)
    row.update({
        "arm": arm,
        "card_ids": [str(c["mechanism_id"]) for c in playbook.cards_for_metric(cards, str(event["metric_id"]))],
        "system_prompt_chars": len(SYSTEM_PROMPT),
        "user_prompt_chars": len(user),
    })
    return row


def _build_count_prompt(event, cards, mechanisms, footprints, examples, evidence_text, candidate_refs) -> tuple[str, str]:
    metric_id = str(event["metric_id"])
    metric_cards = playbook.cards_for_metric(cards, metric_id)
    m_by_id = {str(m["mechanism_id"]): m for m in mechanisms}
    lines = ["【本指标候选机制经验卡】"]
    for card in metric_cards:
        mid = str(card["mechanism_id"])
        lines.append(_render_experience_card(card, m_by_id[mid], footprints.get(mid), examples.get(mid)))
        lines.append("")
    scope = "、".join(f"{k}={v}" for k, v in (event.get("scope") or {}).items()) or "全局"
    system = (
        "你是严谨的证据核验员，只负责按经验卡逐条清点证据，不负责凭空下结论。"
        "只把确实满足该机制全部硬条件（日期、状态、数量、类别、描述关键词、同/不同企业或处理人等）的记录计入该机制。"
        "双因时主因机制通常有 8 条以上同模式记录，次因通常只有 3–6 条；不要把主因与次因的记录混在一起。\n"
        "refs 只能从候选业务记录的 ref 中选取。输出严格 JSON，不要解释。"
    )
    user = "\n".join([
        "【异常现象】",
        f"现象: {event['symptom_text']}",
        f"指标: {event['metric_name']}（{metric_id}）；范围: {scope}；时间窗: {str(event['window_start'])[:10]} ~ {str(event['window_end'])[:10]}",
        "",
        *lines,
        "【本轮候选业务记录（仅这些 ref 可用；含真实记录与无关干扰）】",
        evidence_text,
        "",
        "【任务】对每个候选机制分别计数：逐条核对候选记录是否满足该卡证据要求；只统计满足全部条件的记录；输出",
        '{"counts":{"<mechanism_id>":{"n":0,"refs":[]}}}',
    ])
    return system, user


def _verified_choice(
    event, count_prompt, cards, mechanisms, footprints, examples,
    max_tokens, timeout, candidate_refs: list[str],
) -> dict[str, Any]:
    system, user = count_prompt
    data, meta = _call_model(system, user, max_tokens=max_tokens, timeout=timeout)
    counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
    metric_cards = playbook.cards_for_metric(cards, str(event["metric_id"]))
    ids = [str(c["mechanism_id"]) for c in metric_cards]
    m_by_id = {str(m["mechanism_id"]): m for m in mechanisms}
    best = ids[0] if ids else ""
    best_n = -1
    for mid in ids:
        entry = counts.get(mid) if isinstance(counts.get(mid), dict) else {}
        n = int(entry.get("n") or 0)
        if n > best_n:
            best_n, best = n, mid
    entry = counts.get(best) if isinstance(counts.get(best), dict) else {}
    valid = set(candidate_refs)
    refs: list[str] = []
    seen: set[str] = set()
    for raw in entry.get("refs") or []:
        ref = str(raw).strip()
        if ref in valid and ref not in seen:
            seen.add(ref)
            refs.append(ref)
    m = m_by_id.get(best, {})
    data = {
        "disposition": "ATTRIBUTE",
        "root_cause_label": best,
        "owner_role": m.get("owner") or "service-ops",
        "sop_ref": m.get("sop") or "",
        "actions": [m.get("action")] if m.get("action") else [],
        "evidence_refs": refs,
        "reason": f"经验卡证据核验：按卡片规则计数最高者 {best}（n={best_n}）。",
    }
    data["_meta"] = {**meta, "counts": counts, "verified_choice": best}
    return data


# ---------------------------------------------------------------------------
# metrics / reports
# ---------------------------------------------------------------------------

def _cp_ci(k: int, n: int) -> list[float]:
    """Clopper-Pearson 95% CI（用二项分布尾概率二分）。"""
    if n <= 0:
        return [0.0, 1.0]
    alpha = 0.05

    def cdf_le(x: int, p: float) -> float:
        return sum(math.comb(n, i) * (p ** i) * ((1 - p) ** (n - i)) for i in range(0, x + 1))

    def tail_ge(x: int, p: float) -> float:
        return sum(math.comb(n, i) * (p ** i) * ((1 - p) ** (n - i)) for i in range(x, n + 1))

    # 下界：P(X >= k | p) = alpha/2；对 p 单调递增，p < lo 时尾概率更小
    if k == 0:
        lo = 0.0
    else:
        a, b = 0.0, 1.0
        for _ in range(80):
            m = (a + b) / 2
            if tail_ge(k, m) < alpha / 2:
                a = m
            else:
                b = m
        lo = (a + b) / 2
    # 上界：P(X <= k | p) = alpha/2；对 p 单调递减，p < hi 时左尾概率更大
    if k == n:
        hi = 1.0
    else:
        a, b = 0.0, 1.0
        for _ in range(80):
            m = (a + b) / 2
            if cdf_le(k, m) >= alpha / 2:
                a = m
            else:
                b = m
        hi = (a + b) / 2
    return [round(lo, 4), round(hi, 4)]


def _mcnemar(a: list[int], b: list[int]) -> dict[str, Any]:
    gains = sum(1 for x, y in zip(a, b) if x == 0 and y == 1)
    losses = sum(1 for x, y in zip(a, b) if x == 1 and y == 0)
    n = gains + losses
    if n == 0:
        p = 1.0
    else:
        k = min(gains, losses)
        p = min(1.0, 2 * sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n))
    return {"gains": gains, "losses": losses, "discordant": n, "p_two_sided": round(p, 4)}


def _risk_diff(a: list[int], b: list[int]) -> dict[str, Any]:
    """配对风险差（b-a）与 only-b/only-a；不报不可靠的渐近区间。"""
    return {"diff": round((sum(b) - sum(a)) / max(1, len(a)), 4),
            "only_second": sum(1 for x, y in zip(a, b) if x == 0 and y == 1),
            "only_first": sum(1 for x, y in zip(a, b) if x == 1 and y == 0)}


def summarize(rows: list[dict[str, Any]], arms: list[str], split: str, protocol: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "status": "ok",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "split": split,
        "primary_endpoint": PRIMARY,
        "secondary_endpoints": ["primary_hit", "witness_cov", "evidence_refs_valid", "action_strict", "draft", "avg_prompt_tokens", "avg_completion_tokens", "avg_latency_ms", "invalid_rate"],
        "protocol": protocol,
        "arms": {}, "pairwise": {}, "failure_cases": {},
    }
    by_arm: dict[str, list[dict]] = {a: [r for r in rows if r["arm"] == a] for a in arms}
    for arm in arms:
        rs = by_arm[arm]
        n = len(rs)
        if not n:
            continue
        sm: dict[str, Any] = {"n": n}
        for key in ("draft", "primary_hit", "witness_cov", "evidence_refs_valid", "traceable_primary_hit", "action_strict"):
            k = sum(int(bool(r.get(key))) for r in rs)
            sm[f"{key}_n"] = k
            sm[f"{key}_rate"] = round(k / n, 4)
            sm[f"{key}_cp95"] = _cp_ci(k, n)
        sm["disposition_counts"] = dict(Counter(str(r.get("disposition")) for r in rs))
        sm["invalid_n"] = sum(1 for r in rs if r.get("disposition") == "INVALID")
        sm["error_n"] = sum(1 for r in rs if r.get("error"))
        sm["avg_prompt_tokens"] = round(sum(int(r.get("prompt_tokens") or 0) for r in rs) / n, 1)
        sm["avg_completion_tokens"] = round(sum(int(r.get("completion_tokens") or 0) for r in rs) / n, 1)
        sm["avg_latency_ms"] = round(sum(int(r.get("latency_ms") or 0) for r in rs) / n, 1)
        sm["avg_candidate_count"] = round(sum(int(r.get("candidate_count") or 0) for r in rs) / n, 1)
        out["arms"][arm] = sm
    base = "cold_start"
    for arm in arms:
        if arm == base or arm not in by_arm or base not in by_arm:
            continue
        ra = sorted(by_arm[base], key=lambda r: r["case_id"])
        rb = sorted(by_arm[arm], key=lambda r: r["case_id"])
        if [r["case_id"] for r in ra] != [r["case_id"] for r in rb]:
            continue
        entry: dict[str, Any] = {}
        for key in (PRIMARY, "primary_hit", "witness_cov", "evidence_refs_valid", "action_strict"):
            a = [int(bool(r.get(key))) for r in ra]
            b = [int(bool(r.get(key))) for r in rb]
            entry[key] = {**_mcnemar(a, b), **_risk_diff(a, b)}
        out["pairwise"][f"{arm}_vs_{base}"] = entry
    # failure examples: cases where cold_start or experience_cards fails primary/witness
    r0 = {r["case_id"]: r for r in by_arm.get("cold_start", [])}
    r1 = {r["case_id"]: r for r in by_arm.get("experience_cards", [])}
    failures = []
    for cid in sorted(set(r0) | set(r1)):
        a, b = r0.get(cid), r1.get(cid)
        if (a and not a.get("traceable_primary_hit")) or (b and not b.get("traceable_primary_hit")):
            failures.append({
                "case_id": cid,
                "expected": (a or b).get("expected"),
                "cold": {k: a.get(k) for k in ("disposition", "pred", "primary_hit", "witness_cov", "evidence_refs_valid", "traceable_primary_hit", "error")} if a else None,
                "cards": {k: b.get(k) for k in ("disposition", "pred", "primary_hit", "witness_cov", "evidence_refs_valid", "traceable_primary_hit", "error")} if b else None,
            })
    out["failure_cases"] = failures[:20]
    return out


def _write_report(summary: dict[str, Any], path: Path) -> None:
    lines = [
        "# 经验增强归因：受控单轮对照报告",
        "",
        f"- 生成时间：{summary['generated_at']}",
        f"- split：`{summary['split']}`；n/arm：{summary['arms'].get('cold_start', {}).get('n', 0)}",
        "- 性质：单轮、证据包给定的受控诊断实验；不是在线流量实验；同一批候选业务记录（无 role/mechanism/GT 标签）同时给各臂。",
        f"- 主指标：**{PRIMARY}**（主因正确 + 证据引用全部来自候选记录 + 覆盖任一 primary_sufficient_set）；label-only `primary_hit` 与 witness 覆盖率同时报告。",
        "- 模型：`deepseek-v4.1-flash`，temperature=0.2，max_tokens=8000；各臂同 prompt 骨架/输出契约/预算。",
        "",
        "## 1. 主结果（按臂）",
        "",
        "| 臂 | n | 可追溯主因命中 | label-only primary_hit | witness 覆盖 | 引用全部有效 | strict action | invalid | 平均 prompt tokens | 平均延迟 ms |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm in summary["arms"]:
        a = summary["arms"][arm]
        lines.append(
            f"| {arm} | {a['n']} | {a['traceable_primary_hit_n']}/{a['n']}={a['traceable_primary_hit_rate']:.1%} | "
            f"{a['primary_hit_n']}/{a['n']}={a['primary_hit_rate']:.1%} | {a['witness_cov_n']}/{a['n']}={a['witness_cov_rate']:.1%} | "
            f"{a['evidence_refs_valid_n']}/{a['n']}={a['evidence_refs_valid_rate']:.1%} | "
            f"{a['action_strict_n']}/{a['n']}={a['action_strict_rate']:.1%} | {a['invalid_n']} | {a['avg_prompt_tokens']:.0f} | {a['avg_latency_ms']:.0f} |"
        )
    lines += ["", "## 2. 配对比较（相对 cold_start）", "", "| 对比（第二臂 vs cold_start） | 指标 | 第二臂 | cold_start | Δ | gains/losses | exact McNemar 双侧 p |", "|---|---|---:|---:|---:|---|---:|"]
    for key, val in summary.get("pairwise", {}).items():
        arm = key.replace("_vs_cold_start", "")
        for metric in (PRIMARY, "primary_hit", "witness_cov", "evidence_refs_valid", "action_strict"):
            if metric not in val:
                continue
            m = val[metric]
            a = summary["arms"]["cold_start"].get(f"{metric}_rate")
            b = summary["arms"].get(arm, {}).get(f"{metric}_rate")
            lines.append(f"| {arm} | {metric} | {b:.1%} | {a:.1%} | {m['diff']:+.1%} | {m['gains']}/{m['losses']} | {m['p_two_sided']} |")
    lines += ["", "## 3. 失败样例（可追溯主因未命中）", ""]
    for f in summary.get("failure_cases", []):
        lines.append(f"- **{f['case_id']}**（期望 {f['expected']}）：cold={f.get('cold')}；cards={f.get('cards')}")
    lines += ["", "## 4. 边界", "",
              "- 单轮、候选证据包由 harness 提供；不是完整 Agent 工具循环，不替代原 eval/experience_* 的 60×2。",
              "- card 的 playbook 由 active 经验卡 + 机制目录 + source 双因素据足迹/示例确定性组装；只读 source（不读 dev/locked GT）。",
              "- locked_test 为复用验证集（非 pristine）；dev 用于开发；两者均需在报告中如实披露。",
              "- 结果只说明本合成数据、固定候选证据协议下的方向；不外推到真实业务因果或‘自进化’。"]
    path.write_text("\n".join(lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="经验增强归因受控单轮对照实验")
    ap.add_argument("--split", choices=["dev", "locked_test"], default="dev")
    ap.add_argument("--arms", default=",".join(DEFAULT_ARMS))
    ap.add_argument("--cases", default="", help="逗号分隔 case_id（仅调试，必须独立 output-dir）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--max-tokens", type=int, default=8000)
    ap.add_argument("--timeout", type=float, default=240.0)
    ap.add_argument("--temperature", type=float, default=0.2)
    ap.add_argument("--output-dir", required=True, help="独立输出目录；不得指向 eval/experience_* 旧产物")
    ap.add_argument("--validate-only", action="store_true")
    ap.add_argument("--formal", action="store_true", help="正式全量声明（n=60、无 limit/cases、含 cold_start 与 experience_cards）")
    args = ap.parse_args(argv)

    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    allowed_arms = {"cold_start", "experience_cards", "static_reference", "experience_verified"}
    unknown = [a for a in arms if a not in allowed_arms]
    if unknown:
        raise SystemExit(f"unknown arms: {unknown}")
    out_dir = Path(args.output_dir).resolve()
    if out_dir == (ROOT / "eval").resolve() or out_dir.name.startswith("experience_"):
        raise SystemExit("output-dir 必须独立，不得指向 eval/ 或覆盖旧 experience_* 产物")
    out_dir.mkdir(parents=True, exist_ok=True)

    events = playbook.load_events()
    events = [e for e in events if (e.get("ground_truth") or {}).get("split") == args.split]
    events.sort(key=lambda e: int(str(e["case_id"]).split("-")[-1]))
    if len(events) != 60:
        raise SystemExit(f"split {args.split} 应有 60 条，实际 {len(events)}")
    cases_map = {e["case_id"]: e for e in events}
    if args.cases:
        wanted = [x.strip() for x in args.cases.split(",") if x.strip()]
        missing = [c for c in wanted if c not in cases_map]
        if missing:
            raise SystemExit(f"cases 不在 split 中：{missing}")
        events = [cases_map[c] for c in wanted]
    if args.limit:
        events = events[: args.limit]

    cards = playbook.load_active_cards()
    mechanisms = playbook.load_mechanism_catalog()
    evidence_rows = playbook.load_evidence_catalog()
    by_case = playbook.index_evidence(evidence_rows)
    source_events = playbook.load_source_events()
    footprints = playbook.build_footprints(source_events, by_case)
    examples = playbook.build_source_examples(source_events, by_case)
    missing_cards = [m["mechanism_id"] for m in mechanisms if not any(c.get("mechanism_id") == m["mechanism_id"] for c in cards)]
    if missing_cards:
        raise SystemExit(f"active 经验卡不完整：{missing_cards}")
    cov = {m["mechanism_id"]: sum(1 for e in events if m["mechanism_id"] in playbook.cards_for_metric(cards, e["metric_id"]) and any(c["mechanism_id"] == m["mechanism_id"] for c in playbook.cards_for_metric(cards, e["metric_id"]))) for m in []}
    # card coverage per case: every expected mechanism has an active card in its metric group
    uncovered = []
    for e in events:
        exp = str(e["ground_truth"]["primary_mechanism_id"])
        ids = {str(c["mechanism_id"]) for c in playbook.cards_for_metric(cards, str(e["metric_id"]))}
        if exp not in ids:
            uncovered.append(e["case_id"])
    if uncovered:
        raise SystemExit(f"experience_cards 未覆盖期望主因：{uncovered[:10]}")

    protocol = {
        "runner_sha256": _sha(Path(__file__).read_text(encoding="utf-8")),
        "playbook_sha256": _sha((ROOT / "backend/app/experience/playbook.py").read_text(encoding="utf-8")),
        "prompt_sha256": _sha(SYSTEM_PROMPT),
        "model": settings.llm_model,
        "temperature": args.temperature,
        "max_tokens": args.max_tokens,
        "split": args.split,
        "arms": arms,
        "cards": [{"card_id": c["card_id"], "version": c.get("version"), "content_hash": c.get("content_hash")} for c in cards],
        "playbook_version": playbook.PLAYBOOK_VERSION,
        "source_events_n": len(source_events),
        "evidence_catalog_rows": len(evidence_rows),
        "primary_endpoint": PRIMARY,
        "note": "受控单轮、候选证据包给定；非线上流量实验；非原 60×2 工具循环。",
        "max_workers": args.workers,
        "formal_full_run": bool(args.formal and len(events) == 60 and not args.limit and not args.cases and "cold_start" in arms and "experience_cards" in arms),
    }
    print(json.dumps({"validate": "ok", "split": args.split, "cases": len(events), "arms": arms, "cards": len(cards), "uncovered": 0}, ensure_ascii=False))
    if args.validate_only:
        return 0
    if not settings.llm_configured:
        (out_dir / "summary.json").write_text(json.dumps({"status": "skipped", "reason": "LLM_NOT_CONFIGURED", "protocol": protocol}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print("skipped: LLM_NOT_CONFIGURED")
        return 0

    # 允许通过环境仅本进程设置 temperature? chat_once 显式传 temperature，这里保持一致
    if args.temperature != 0.2:
        raise SystemExit("本轮协议固定 temperature=0.2；不支持运行时更改")
    run_id = f"exp-enhance-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    started = time.time()
    tasks = [(e, a) for e in events for a in arms]
    rows: list[dict[str, Any]] = []
    done = 0

    def _one(item):
        e, a = item
        row = run_case(e, a, cards=cards, mechanisms=mechanisms, footprints=footprints, examples=examples,
                       by_case=by_case, evidence_rows=evidence_rows, max_tokens=args.max_tokens, timeout=args.timeout)
        row.update({"run_id": run_id, "split": args.split, "temperature": args.temperature})
        return row

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = [pool.submit(_one, item) for item in tasks]
        for fut in concurrent.futures.as_completed(futs):
            try:
                rows.append(fut.result())
            except Exception as exc:  # noqa: BLE001
                print("runner_error", type(exc).__name__, exc)
            done += 1
            if done % 10 == 0 or done == len(tasks):
                print(f"done {done}/{len(tasks)}", flush=True)
    order = {a: i for i, a in enumerate(arms)}
    rows.sort(key=lambda r: (int(str(r["case_id"]).split("-")[-1]), order.get(r["arm"], 99)))
    with (out_dir / "metrics.jsonl").open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    summary = summarize(rows, arms, args.split, protocol)
    summary.update({"run_id": run_id, "duration_seconds": round(time.time() - started, 1),
                    "formal_full_run": protocol["formal_full_run"], "n_cases": len(events),
                    "output_dir": str(out_dir)})
    summary["arms_order"] = arms
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _write_report(summary, out_dir / "report.md")
    print(json.dumps({"status": "ok", "run_id": run_id, "duration_seconds": summary["duration_seconds"],
                      "primary_endpoint": PRIMARY,
                      "arms": {a: {k: summary["arms"][a].get(k) for k in ("n", "traceable_primary_hit_n", "traceable_primary_hit_rate", "primary_hit_n", "witness_cov_n", "invalid_n")} for a in arms}}, ensure_ascii=False))
    print("written:", out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
