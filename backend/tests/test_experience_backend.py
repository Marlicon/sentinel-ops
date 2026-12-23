"""经验回流 P1/P2 后端测试：确定性生成、统计口径、防泄漏、SQLite 治理状态机、检索与验收。

全部使用 ``tmp_path`` 下的临时 SQLite，不触碰 ``data/experience`` 生产路径；
只读冻结的 ``data/baseline_v2``，不调用真实模型。
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

import pytest

from app.experience import learner, schemas, service, store

REPO_ROOT = Path(__file__).resolve().parents[2]
PACK_DIR = REPO_ROOT / "data" / "baseline_v2"

pytestmark = pytest.mark.skipif(
    not (PACK_DIR / "eval" / "experience_outcomes.jsonl").exists(),
    reason="需要冻结的 data/baseline_v2 经验来源数据",
)

METRIC_KEYS = (
    "n_trials",
    "n_not_approved",
    "n_approved",
    "n_approved_success",
    "success_rate",
    "metric_recovery_rate",
    "avg_recovery_days",
    "reopen_rate",
    "avg_satisfaction_delta",
    "avg_cost",
    "insufficient_sample",
)
MODEL_VISIBLE_FIELDS = (
    "title",
    "applicable_scenario",
    "diagnosis_hints",
    "recommended_actions",
    "precautions",
    "action_stats",
    "metric_ids",
)


# ---------------------------------------------------------------------------
# 只读夹具 / 独立重算辅助
# ---------------------------------------------------------------------------


def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.fixture(scope="module")
def raw_pack() -> dict:
    mechanisms = json.loads(
        (PACK_DIR / "eval" / "mechanism_catalog.json").read_text(encoding="utf-8")
    )["mechanisms"]
    actions = json.loads(
        (PACK_DIR / "eval" / "action_catalog.json").read_text(encoding="utf-8")
    )["actions"]
    source = [
        e
        for e in _read_jsonl(PACK_DIR / "anomaly_events.jsonl")
        if (e.get("ground_truth") or {}).get("split") == "experience_source"
    ]
    outcomes = _read_jsonl(PACK_DIR / "eval" / "experience_outcomes.jsonl")
    splits = json.loads((PACK_DIR / "eval" / "splits.json").read_text(encoding="utf-8"))
    return {
        "mechanisms": mechanisms,
        "actions": actions,
        "source": source,
        "outcomes": outcomes,
        "splits": splits,
        "mechanism_by_id": {m["mechanism_id"]: m for m in mechanisms},
        "action_by_code": {a["code"]: a for a in actions},
    }


@pytest.fixture(scope="module")
def generated(raw_pack) -> dict:
    return learner.generate_cards(PACK_DIR)


def _fresh_db(tmp_path: Path, name: str = "experience.sqlite") -> Path:
    db = tmp_path / name
    result = service.rebuild_cards(db_path=db, pack_dir=PACK_DIR)
    assert len(result["created"]) == 15
    assert result["counts"]["draft"] == 15
    return db


def _card(db: Path, mechanism_id: str = "FW_RELEASE_REGRESSION", version: int = 1) -> dict:
    got = service.get_card(f"{mechanism_id}:v{version}", db_path=db)
    assert got is not None
    return got["card"]


def _publish(db: Path, mechanism_id: str = "FW_RELEASE_REGRESSION", version: int = 1) -> dict:
    return service.publish_card(
        f"{mechanism_id}:v{version}", version, "reviewer", f"发布 v{version}", db_path=db
    )


def _recompute_action_row(rows: list[dict]) -> dict:
    """测试侧独立按契约重算一个 机制×动作 的指标（不复用 learner 实现）。"""

    approved = [r for r in rows if r["approved"] is True]
    successes = [r for r in approved if r["success"] is True]
    n_approved = len(approved)
    n_success = len(successes)

    def _rate(numerator: int) -> float | None:
        return round(numerator / n_approved, 4) if n_approved else None

    def _mean(values: list[float]) -> float | None:
        return round(sum(values) / len(values), 4) if values else None

    success_rate = _rate(n_success)
    return {
        "n_trials": len(rows),
        "n_not_approved": len(rows) - n_approved,
        "n_approved": n_approved,
        "n_approved_success": n_success,
        "success_rate": success_rate,
        "metric_recovery_rate": _rate(
            sum(1 for r in approved if r["metric_recovered"] is True)
        ),
        "avg_recovery_days": _mean(
            [
                float(r["recovery_days"])
                for r in successes
                if r["recovery_days"] is not None
            ]
        ),
        "reopen_rate": _rate(sum(1 for r in approved if r["reopened"] is True)),
        "avg_satisfaction_delta": _mean(
            [
                float(r["satisfaction_delta"])
                for r in approved
                if r["satisfaction_delta"] is not None
            ]
        ),
        "avg_cost": _mean(
            [float(r["cost"]) for r in approved if r["cost"] is not None]
        ),
        "insufficient_sample": n_approved < 5,
    }


def _all_source_refs(source: list[dict]) -> set[str]:
    refs: set[str] = set()
    for event in source:
        gt = event.get("ground_truth") or {}
        evidence = gt.get("evidence") or {}
        for key in (
            "primary_sufficient_sets",
            "secondary_sufficient_sets",
        ):
            for group in evidence.get(key) or []:
                refs.update(str(ref) for ref in group if ref)
        for key in ("support_refs", "distractor_refs"):
            refs.update(str(ref) for ref in evidence.get(key) or [])
        refs.update(str(ref) for ref in gt.get("expected_evidence_refs") or [])
    return refs


# ---------------------------------------------------------------------------
# 生成确定性 / 数字重算 / 单双因分层 / 最小样本
# ---------------------------------------------------------------------------


def test_generation_deterministic_and_source_contract(generated, raw_pack):
    assert generated["checks"]["mechanism_count"] == 15
    assert generated["checks"]["source_case_count"] == 120
    assert generated["checks"]["source_outcome_count"] == 1200
    assert generated["checks"]["single_cause_case_count"] == 75
    assert generated["checks"]["dual_cause_case_count"] == 45
    assert generated["checks"]["cards_with_preferred_action"] == 15
    assert generated["checks"]["cards_data_insufficient"] == 0
    assert generated["checks"]["model_visible_leak_check"] == "passed"
    assert generated["pack"] == {
        "dataset_version": "sentinelops_data_v2",
        "as_of": "2026-09-30",
    }

    again = learner.generate_cards(PACK_DIR)
    assert again["cards"] == generated["cards"]
    assert again["checks"] == generated["checks"]

    cards = generated["cards"]
    assert len(cards) == 15
    assert [c["mechanism_id"] for c in cards] == [
        m["mechanism_id"] for m in raw_pack["mechanisms"]
    ]
    hashes = [c["content_hash"] for c in cards]
    assert len(set(hashes)) == 15
    for card in cards:
        assert card["content_hash"] == schemas.compute_content_hash(card)
        assert card["data_version"] == "sentinelops_data_v2"
        assert card["as_of"] == "2026-09-30"
        assert card["card_id"] == card["mechanism_id"]


def test_rebuild_two_dbs_are_content_identical(tmp_path):
    db_a = tmp_path / "a.sqlite"
    db_b = tmp_path / "b.sqlite"
    service.rebuild_cards(db_path=db_a, pack_dir=PACK_DIR)
    service.rebuild_cards(db_path=db_b, pack_dir=PACK_DIR)
    cards_a = {item["id"]: service.get_card(item["id"], db_path=db_a)["card"] for item in service.list_cards(db_path=db_a)["items"]}
    cards_b = {item["id"]: service.get_card(item["id"], db_path=db_b)["card"] for item in service.list_cards(db_path=db_b)["items"]}
    assert set(cards_a) == set(cards_b) and len(cards_a) == 15
    content_fields = (
        "title",
        "applicable_scenario",
        "diagnosis_hints",
        "recommended_actions",
        "precautions",
        "action_stats",
        "metric_ids",
        "sources",
        "content_hash",
        "data_insufficient",
    )
    for card_id, left in cards_a.items():
        right = cards_b[card_id]
        for field in content_fields:
            assert left[field] == right[field], f"{card_id}.{field} 重跑不一致"
        assert left["id"] == f"{left['mechanism_id']}:v1"
        assert left["version"] == 1 and left["status"] == "draft" and left["revision"] == 1


def test_action_stats_match_independent_recomputation(generated, raw_pack):
    source_by_mech: dict[str, list[dict]] = defaultdict(list)
    for event in raw_pack["source"]:
        gt = event["ground_truth"]
        primary = gt.get("primary_mechanism_id") or gt["mechanism_id"]
        source_by_mech[primary].append(event)
    outcomes_by_mech: dict[str, list[dict]] = defaultdict(list)
    for outcome in raw_pack["outcomes"]:
        outcomes_by_mech[outcome["mechanism_id"]].append(outcome)

    for card in generated["cards"]:
        mechanism_id = card["mechanism_id"]
        mechanism = raw_pack["mechanism_by_id"][mechanism_id]
        stats = card["action_stats"]
        assert stats["min_approved"] == 5

        for stratum, expected_cases, expected_outcomes in (
            ("single_cause", 5, 50),
            ("dual_cause", 3, 30),
        ):
            subset = [
                o
                for o in outcomes_by_mech[mechanism_id]
                if (len(o["cause_ids"]) == 1) == (stratum == "single_cause")
            ]
            assert len(subset) == expected_outcomes
            block = stats[stratum]
            assert block["n_cases"] == expected_cases
            assert block["n_outcomes"] == expected_outcomes
            assert block["n_actions"] == len({o["action_code"] for o in subset})

            grouped: dict[str, list[dict]] = defaultdict(list)
            for outcome in subset:
                grouped[outcome["action_code"]].append(outcome)
            actual_rows = {row["action_code"]: row for row in block["actions"]}
            assert set(actual_rows) == set(grouped)
            assert sum(row["n_trials"] for row in block["actions"]) == len(subset)

            for code, rows in grouped.items():
                expected = _recompute_action_row(rows)
                actual = actual_rows[code]
                assert actual["action_name"] == raw_pack["action_by_code"][code]["name"]
                for key in METRIC_KEYS:
                    if expected[key] is None:
                        assert actual[key] is None, f"{mechanism_id}.{stratum}.{code}.{key}"
                    else:
                        assert actual[key] == pytest.approx(
                            expected[key], abs=1e-4
                        ), f"{mechanism_id}.{stratum}.{code}.{key}"
                assert actual["insufficient_sample"] == (expected["n_approved"] < 5)

        # 单因候选包含该机制单因 outcomes 中出现的全部 action；双因同样。
        single_block = stats["single_cause"]
        dual_block = stats["dual_cause"]
        single_codes = {r["action_code"] for r in single_block["actions"]}
        dual_codes = {r["action_code"] for r in dual_block["actions"]}
        assert single_codes == {
            o["action_code"]
            for o in outcomes_by_mech[mechanism_id]
            if len(o["cause_ids"]) == 1
        }
        assert dual_codes == {
            o["action_code"]
            for o in outcomes_by_mech[mechanism_id]
            if len(o["cause_ids"]) == 2
        }

        # preferred 独立重算：仅 n_approved>=5 的候选，按 success_rate→n_approved→cost→code。
        eligible = [
            r
            for r in single_block["actions"]
            if r["n_approved"] >= 5 and r["success_rate"] is not None
        ]
        best = min(
            eligible,
            key=lambda r: (
                -r["success_rate"],
                -r["n_approved"],
                r["avg_cost"],
                r["action_code"],
            ),
        )
        assert single_block["preferred_action_code"] == best["action_code"]
        assert best["is_preferred"] is True and best["rank"] == 1
        assert single_block["data_insufficient"] is False

        # 单因目录推荐动作必有足量样本，且当前冻结数据的 preferred 与其一致（未读反）。
        catalog_action = mechanism["recommended_action_codes"][0]
        catalog_row = next(
            r for r in single_block["actions"] if r["action_code"] == catalog_action
        )
        assert catalog_row["n_approved"] >= 5
        assert single_block["preferred_action_code"] == catalog_action
        assert card["data_insufficient"] is False
        assert [a["action_code"] for a in card["recommended_actions"]] == [catalog_action]
        assert card["recommended_actions"][0]["is_primary"] is True
        assert card["recommended_actions"][0]["action_name"] == raw_pack["action_by_code"][catalog_action]["name"]
        assert card["recommended_actions"][0]["reason"]

        # 双因不加 preferred/rank 标记；共现次数按主因之外次因重算。
        for row in dual_block["actions"]:
            assert "is_preferred" not in row and "rank" not in row
        for row in single_block["actions"]:
            assert {"is_preferred", "rank", "eligible_for_preferred"} <= set(row)
            if row["n_approved"] >= 5 and row["success_rate"] is not None:
                assert isinstance(row["rank"], int) and row["rank"] >= 1
            else:
                assert row["rank"] is None and row["is_preferred"] is False
        expected_co: Counter[str] = Counter()
        for event in source_by_mech[mechanism_id]:
            causes = [c["mechanism_id"] for c in event["ground_truth"]["causes"]]
            if len(causes) == 2:
                for cause_id in causes:
                    if cause_id != mechanism_id:
                        expected_co[cause_id] += 1
        actual_co = {item["mechanism_id"]: item["count"] for item in dual_block["cooccurrence"]}
        assert actual_co == dict(expected_co)
        assert [item["mechanism_id"] for item in dual_block["cooccurrence"]] == [
            cid for cid, _ in sorted(expected_co.items(), key=lambda kv: (-kv[1], kv[0]))
        ]


def test_min_sample_and_preferred_tie_break_rules():
    def row(code: str, n_approved: int, rate: float | None, cost: float | None) -> dict:
        return {
            "action_code": code,
            "n_approved": n_approved,
            "success_rate": rate,
            "avg_cost": cost,
        }

    # 全部不足最小样本 → None（UI 显示“数据不足”）。
    assert learner.select_preferred_action(
        [row("ACT_A", 4, 1.0, 1.0), row("ACT_B", 3, 0.9, 2.0)]
    ) is None

    # success_rate 优先于样本量/成本。
    assert learner.select_preferred_action(
        [row("ACT_A", 5, 0.9, 9.0), row("ACT_B", 24, 0.8, 1.0)]
    )["action_code"] == "ACT_A"
    # 成功率平局 → n_approved 多者。
    assert learner.select_preferred_action(
        [row("ACT_A", 5, 0.8, 1.0), row("ACT_B", 6, 0.8, 2.0)]
    )["action_code"] == "ACT_B"
    # 仍平 → avg_cost 低者。
    assert learner.select_preferred_action(
        [row("ACT_A", 5, 0.8, 2.0), row("ACT_B", 5, 0.8, 1.5)]
    )["action_code"] == "ACT_B"
    # 仍平 → action_code 字典序。
    assert learner.select_preferred_action(
        [row("ACT_B", 5, 0.8, 1.0), row("ACT_A", 5, 0.8, 1.0)]
    )["action_code"] == "ACT_A"

    ranked = learner.rank_single_actions(
        [row("ACT_A", 5, 0.8, 2.0), row("ACT_B", 4, 1.0, 0.5)]
    )
    assert [r["action_code"] for r in ranked] == ["ACT_A", "ACT_B"]
    assert ranked[0]["rank"] == 1 and ranked[0]["is_preferred"] is True
    assert ranked[1]["rank"] is None and ranked[1]["is_preferred"] is False
    assert ranked[1]["eligible_for_preferred"] is False


# ---------------------------------------------------------------------------
# 诊断提示 / 来源 / 防泄漏 / 内容哈希
# ---------------------------------------------------------------------------


def test_diagnosis_hints_are_source_aggregates_only(generated, raw_pack):
    source_by_mech: dict[str, list[dict]] = defaultdict(list)
    for event in raw_pack["source"]:
        source_by_mech[event["ground_truth"]["primary_mechanism_id"]].append(event)

    for card in generated["cards"]:
        mechanism_id = card["mechanism_id"]
        events = source_by_mech[mechanism_id]
        hints = card["diagnosis_hints"]
        assert len(hints) == 4
        joined = "\n".join(hints)

        metric_counts = Counter(e["metric_id"] for e in events)
        for metric, count in metric_counts.items():
            assert f"{metric} {count} 例" in hints[0]
        drill_counts: Counter[str] = Counter()
        kind_counts: Counter[str] = Counter()
        for event in events:
            gt = event["ground_truth"]
            drill_counts.update(gt["expected_drill_path"])
            for group in gt["evidence"]["primary_sufficient_sets"]:
                for ref in group:
                    kind_counts[ref.split("#", 1)[0]] += 1
        for dim, count in sorted(drill_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:6]:
            assert f"{dim} {count}" in hints[1]
        for kind, count in kind_counts.items():
            assert f"{kind} {count}" in hints[2]
        single = sum(1 for e in events if len(e["ground_truth"]["causes"]) == 1)
        dual = sum(1 for e in events if len(e["ground_truth"]["causes"]) == 2)
        assert f"单因 {single} 例、双因 {dual} 例" in hints[3]
        assert "CASE-" not in joined and "#" not in joined


def test_model_visible_content_has_no_source_leaks(generated, raw_pack):
    source = raw_pack["source"]
    case_ids = {str(e["case_id"]) for e in source}
    refs = _all_source_refs(source)
    symptoms = {
        str(e["symptom_text"])
        for e in source
        if isinstance(e.get("symptom_text"), str) and len(e["symptom_text"]) >= 8
    }
    assert len(case_ids) == 120 and len(refs) > 100 and len(symptoms) >= 100

    for card in generated["cards"]:
        visible = {field: card.get(field) for field in MODEL_VISIBLE_FIELDS}
        text = schemas.canonical_json(visible)
        for case_id in case_ids:
            assert case_id not in text, f"{card['mechanism_id']} 泄漏 case_id {case_id}"
        for ref in refs:
            assert ref not in text, f"{card['mechanism_id']} 泄漏 evidence ref {ref}"
        for symptom in symptoms:
            assert symptom not in text, f"{card['mechanism_id']} 泄漏原始 symptom"
        assert "CASE-" not in text and "#" not in text
        assert "evidence_ref" not in text.lower()
        assert not re.search(r"CASE-\d+", text)
        assert not re.search(
            r"(?i)(?<![a-z0-9_])(dev|locked|locked_test|experience_source)(?![a-z0-9_])",
            text,
        )

        # 模型可见 recommend 只来自目录；来源清单（case_id/ref）只存在于 sources。
        assert len(card["recommended_actions"]) == 1
        for action in card["recommended_actions"]:
            assert action["action_code"] in raw_pack["action_by_code"]
            assert action["action_name"] == raw_pack["action_by_code"][action["action_code"]]["name"]
            assert isinstance(action["is_primary"], bool)
            assert action["reason"]
        assert "CASE-" in schemas.canonical_json(card["sources"])
        assert "#" in schemas.canonical_json(card["sources"])

        # 列表摘要也不含来源。
        summary_text = schemas.canonical_json(
            {
                "title": card["title"],
                "applicable_scenario": card["applicable_scenario"],
                "diagnosis_hints": card["diagnosis_hints"],
                "recommended_actions": card["recommended_actions"],
            }
        )
        assert not any(case_id in summary_text for case_id in case_ids)


def test_sources_and_content_hash_contract(generated, raw_pack):
    source_ids = set(raw_pack["splits"]["key_case_lists"]["experience_source_case_ids"])
    other_split_ids: set[str] = set()
    for key in ("dev_case_ids", "locked_test_case_ids", "robustness_case_ids"):
        other_split_ids.update(raw_pack["splits"]["key_case_lists"].get(key) or [])

    for card in generated["cards"]:
        sources = card["sources"]
        assert sources["dataset_version"] == "sentinelops_data_v2"
        assert sources["as_of"] == "2026-09-30"
        assert sources["split"] == "experience_source"
        assert sources["case_count"] == len(sources["cases"]) == 8
        assert sources["outcome_count"] == len(sources["outcomes"]) == 80
        assert sources["single_cause_case_count"] == 5
        assert sources["dual_cause_case_count"] == 3
        assert card["source_case_count"] == 8
        assert card["outcome_count"] == 80

        case_ids = {c["case_id"] for c in sources["cases"]}
        assert case_ids <= source_ids
        assert not (case_ids & other_split_ids)
        for case in sources["cases"]:
            for field in (
                "case_id",
                "metric_id",
                "scope",
                "causes",
                "expected_actions",
                "primary_sufficient_sets",
            ):
                assert field in case
            assert "symptom_text" not in case
        for outcome in sources["outcomes"]:
            assert outcome["split"] == "experience_source"
            assert outcome["case_id"] in case_ids
            assert outcome["mechanism_id"] == card["mechanism_id"]

        # 所有 outcomes 都归入单因或双因动作统计，trial 总数一致。
        single_trials = sum(
            r["n_trials"] for r in card["action_stats"]["single_cause"]["actions"]
        )
        dual_trials = sum(
            r["n_trials"] for r in card["action_stats"]["dual_cause"]["actions"]
        )
        assert single_trials == 50 and dual_trials == 30
        assert single_trials + dual_trials == sources["outcome_count"]

        # 内容哈希：生成内容决定；元数据/状态/时间/版本不参与。
        base = copy.deepcopy(card)
        assert schemas.compute_content_hash(base) == card["content_hash"]
        changed_title = copy.deepcopy(base)
        changed_title["title"] += "（改）"
        assert schemas.compute_content_hash(changed_title) != card["content_hash"]
        changed_sources = copy.deepcopy(base)
        changed_sources["sources"]["case_count"] = 999
        assert schemas.compute_content_hash(changed_sources) != card["content_hash"]
        changed_stats = copy.deepcopy(base)
        changed_stats["action_stats"]["single_cause"]["data_insufficient"] = True
        assert schemas.compute_content_hash(changed_stats) != card["content_hash"]
        changed_actions = copy.deepcopy(base)
        changed_actions["recommended_actions"] = []
        assert schemas.compute_content_hash(changed_actions) != card["content_hash"]
        changed_metrics = copy.deepcopy(base)
        changed_metrics["metric_ids"] = ["changed_metric"]
        assert schemas.compute_content_hash(changed_metrics) != card["content_hash"]
        metadata_only = copy.deepcopy(base)
        metadata_only.update(
            {
                "id": f"{card['mechanism_id']}:v99",
                "version": 99,
                "status": "active",
                "revision": 42,
                "created_by": "someone",
                "created_at": "2099-01-01T00:00:00Z",
                "updated_at": "2099-01-01T00:00:00Z",
                "published_by": "someone",
                "published_at": "2099-01-01T00:00:00Z",
            }
        )
        assert schemas.compute_content_hash(metadata_only) == card["content_hash"]


def test_rebuild_validation_rejects_corrupt_source_before_writing(tmp_path):
    pack = tmp_path / "pack"
    (pack / "eval").mkdir(parents=True)
    for name in (
        "mechanism_catalog.json",
        "action_catalog.json",
        "splits.json",
        "experience_outcomes.jsonl",
    ):
        shutil.copy2(PACK_DIR / "eval" / name, pack / "eval" / name)
    shutil.copy2(PACK_DIR / "anomaly_events.jsonl", pack / "anomaly_events.jsonl")
    shutil.copy2(PACK_DIR / "manifest.json", pack / "manifest.json")

    outcomes_path = pack / "eval" / "experience_outcomes.jsonl"
    original_outcomes = outcomes_path.read_text(encoding="utf-8")
    outcomes_path.write_text(
        "\n".join(original_outcomes.splitlines()[:-1]) + "\n", encoding="utf-8"
    )
    with pytest.raises(schemas.ExperienceError) as ei:
        learner.generate_cards(pack)
    assert ei.value.reason == "EXPERIENCE_SOURCE_INVALID"
    assert ei.value.status_code == 422
    assert any("1200" in msg for msg in ei.value.details["errors"])

    db = tmp_path / "should_not_exist.sqlite"
    with pytest.raises(schemas.ExperienceError):
        service.rebuild_cards(db_path=db, pack_dir=pack)
    assert not db.exists()

    # 恢复 outcomes，改为删一条 source 事件（119 条；每机制 5+3 被破坏）。
    outcomes_path.write_text(original_outcomes, encoding="utf-8")
    events_path = pack / "anomaly_events.jsonl"
    events = _read_jsonl(events_path)
    kept = []
    removed = False
    for event in events:
        is_source = (event.get("ground_truth") or {}).get("split") == "experience_source"
        if is_source and not removed:
            removed = True
            continue
        kept.append(event)
    events_path.write_text(
        "\n".join(json.dumps(event, ensure_ascii=False) for event in kept) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(schemas.ExperienceError) as ei2:
        learner.generate_cards(pack)
    assert ei2.value.reason == "EXPERIENCE_SOURCE_INVALID"
    assert any("120" in msg for msg in ei2.value.details["errors"])
    assert any("source 应为 8" in msg for msg in ei2.value.details["errors"])
    assert not db.exists()


# ---------------------------------------------------------------------------
# 治理库：初始 rebuild / 幂等 / 过滤 / 事件
# ---------------------------------------------------------------------------


def test_rebuild_initial_idempotent_and_list_filters(tmp_path):
    db = tmp_path / "experience.sqlite"
    first = service.rebuild_cards(db_path=db, pack_dir=PACK_DIR)
    assert len(first["created"]) == 15
    assert first["skipped"] == [] and first["unchanged"] == []
    assert first["counts"] == {
        "draft": 15,
        "active": 0,
        "disabled": 0,
        "archived": 0,
        "total": 15,
    }
    assert len(first["items"]) == 15
    assert all(item["status"] == "draft" and item["version"] == 1 for item in first["items"])
    assert {item["id"] for item in first["items"]} == {
        f"{m['mechanism_id']}:v1" for m in json.loads((PACK_DIR / "eval" / "mechanism_catalog.json").read_text(encoding="utf-8"))["mechanisms"]
    }

    listed = service.list_cards(db_path=db)
    assert len(listed["items"]) == 15
    assert len(listed["mechanisms"]) == 15
    assert len(listed["action_catalog"]) == 20
    assert listed["pack"] == {
        "dataset_version": "sentinelops_data_v2",
        "as_of": "2026-09-30",
    }
    assert all(set(a) == {"code", "name"} for a in listed["action_catalog"])
    for item in listed["items"]:
        assert item["source_case_count"] == 8 and item["outcome_count"] == 80
        assert item["preferred_action_code"]
        assert 0 < item["preferred_success_rate"] <= 1
        assert item["data_insufficient"] is False
    overview = listed["mechanisms"][0]
    assert overview["mechanism_id"] == "FW_RELEASE_REGRESSION"
    assert overview["current_status"] == "draft"
    assert overview["active_version"] is None
    assert overview["draft_version"] == 1 and overview["latest_version"] == 1
    assert overview["data_insufficient"] is False

    # SQLite：15 行 + 15 条 rebuild 事件 + WAL；事件字段齐全。
    with store.read_connection(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM experience_cards").fetchone()[0] == 15
        rows = conn.execute(
            "SELECT action, actor, reason, from_status, to_status, from_version, to_version, "
            "version, version_id, card_id, mechanism_id, detail_json, created_at "
            "FROM experience_card_events ORDER BY event_id"
        ).fetchall()
        assert len(rows) == 15
        assert {row["action"] for row in rows} == {"rebuild"}
        assert {row["actor"] for row in rows} == {"system:rebuild"}
        assert {row["to_status"] for row in rows} == {"draft"}
        assert {row["from_status"] for row in rows} == {None}
        assert {row["from_version"] for row in rows} == {None}
        assert {row["to_version"] for row in rows} == {1}
        assert all(row["version_id"] == f"{row['mechanism_id']}:v1" for row in rows)
        assert all(row["created_at"].endswith("Z") for row in rows)

    # 重复 rebuild：全部 skipped，不新增行/事件。
    second = service.rebuild_cards(db_path=db, pack_dir=PACK_DIR)
    assert second["created"] == [] and second["unchanged"] == []
    assert len(second["skipped"]) == 15
    assert {entry["reason"] for entry in second["skipped"]} == {"draft_exists"}
    assert {entry["id"] for entry in second["skipped"]} == {
        item["id"] for item in first["items"]
    }
    assert second["counts"] == first["counts"]
    with store.read_connection(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM experience_cards").fetchone()[0] == 15
        assert conn.execute("SELECT COUNT(*) FROM experience_card_events").fetchone()[0] == 15

    # status 过滤（单值/逗号组合/all/空）与非法值。
    assert len(service.list_cards("draft", db_path=db)["items"]) == 15
    assert service.list_cards("draft", db_path=db)["counts"]["total"] == 15
    assert service.list_cards("active", db_path=db)["items"] == []
    assert len(service.list_cards("draft,active", db_path=db)["items"]) == 15
    assert len(service.list_cards("all", db_path=db)["items"]) == 15
    assert len(service.list_cards("", db_path=db)["items"]) == 15
    with pytest.raises(schemas.ExperienceError) as ei:
        service.list_cards("bogus", db_path=db)
    assert ei.value.reason == "EXPERIENCE_INVALID_STATUS"
    assert ei.value.status_code == 400

    # 缺失库读取：不创建文件、不报错。
    missing_db = tmp_path / "absent.sqlite"
    empty = service.list_cards(db_path=missing_db)
    assert empty["items"] == [] and empty["counts"]["total"] == 0
    assert len(empty["mechanisms"]) == 15
    assert not missing_db.exists()
    assert service.get_card("FW_RELEASE_REGRESSION:v1", db_path=missing_db) is None
    assert service.search_active_cards("固件", db_path=missing_db) == {
        "items": [],
        "is_evidence": False,
        "disabled": False,
    }


# ---------------------------------------------------------------------------
# 状态机：PATCH / publish / disable / rollback / 校验
# ---------------------------------------------------------------------------


def test_patch_draft_publish_and_active_derivation(tmp_path):
    db = _fresh_db(tmp_path)
    mid = "FW_RELEASE_REGRESSION"
    v1_id = f"{mid}:v1"
    original = _card(db)
    assert original["status"] == "draft" and original["revision"] == 1

    patch = {
        "applicable_scenario": "人工修订场景：固件升级后多企业设备类工单异常。",
        "diagnosis_hints": ["先看固件版本簇", "再看多企业工单", "先看固件版本簇", ""],
        "recommended_actions": [
            {
                "action_code": "ACT_FW_VERSION_ROLLBACK",
                "is_primary": True,
                "reason": "人工确认：单因成功率最高",
            },
            "ACT_WAIT_ESCALATION",
        ],
        "precautions": ["注意区分回访活动", "注意区分回访活动"],
    }
    result = service.patch_card(v1_id, patch, actor="alice", reason="人工修订 draft", db_path=db)
    assert result["action"] == "edit" and result["created_draft"] is False
    assert result["from_version"] == 1 and result["to_version"] == 1
    edited = result["card"]
    assert edited["id"] == v1_id and edited["version"] == 1
    assert edited["status"] == "draft" and edited["revision"] == 2
    assert edited["applicable_scenario"] == patch["applicable_scenario"]
    assert edited["diagnosis_hints"] == ["先看固件版本簇", "再看多企业工单"]
    assert edited["precautions"] == ["注意区分回访活动"]
    assert [a["action_code"] for a in edited["recommended_actions"]] == [
        "ACT_FW_VERSION_ROLLBACK",
        "ACT_WAIT_ESCALATION",
    ]
    assert edited["recommended_actions"][0]["is_primary"] is True
    assert edited["recommended_actions"][0]["action_name"] == "回滚问题固件版本"
    assert edited["recommended_actions"][1]["is_primary"] is False
    # 未提供 reason 的第二个动作由统计自动补齐，不编造数字。
    assert "人工选择" in edited["recommended_actions"][1]["reason"]
    assert edited["content_hash"] != original["content_hash"]
    assert edited["content_hash"] == schemas.compute_content_hash(edited)
    assert edited["title"] == original["title"]
    assert edited["action_stats"] == original["action_stats"]
    assert edited["sources"] == original["sources"]
    assert edited["created_by"] == original["created_by"]
    assert edited["updated_at"] >= original["updated_at"]

    # draft 原地编辑不新增版本；事件为 edit + draft→draft。
    assert len(service.list_cards(db_path=db)["items"]) == 15
    detail = service.get_card(v1_id, db_path=db)
    assert len(detail["history"]) == 2
    event = detail["history"][0]
    assert event["action"] == "edit" and event["actor"] == "alice"
    assert event["reason"] == "人工修订 draft"
    assert event["from_status"] == "draft" and event["to_status"] == "draft"
    assert event["from_version"] == 1 and event["to_version"] == 1
    assert event["version_id"] == v1_id and event["version"] == 1
    assert event["detail"]["fields"] == [
        "applicable_scenario",
        "diagnosis_hints",
        "precautions",
        "recommended_actions",
    ]
    assert event["detail"]["created_draft"] is False

    # publish 的版本/理由校验（不改变状态）。
    with pytest.raises(schemas.ExperienceError) as ei:
        service.publish_card(v1_id, 2, "reviewer", "版本不对", db_path=db)
    assert (ei.value.reason, ei.value.status_code) == ("EXPERIENCE_VERSION_MISMATCH", 409)
    with pytest.raises(schemas.ExperienceError) as ei:
        service.publish_card(v1_id, 1, "reviewer", "   ", db_path=db)
    assert (ei.value.reason, ei.value.status_code) == ("EXPERIENCE_REASON_REQUIRED", 422)
    with pytest.raises(schemas.ExperienceError) as ei:
        service.publish_card(v1_id, None, "reviewer", "理由", db_path=db)  # type: ignore[arg-type]
    assert (ei.value.reason, ei.value.status_code) == ("EXPERIENCE_VERSION_REQUIRED", 422)
    assert _card(db)["status"] == "draft"

    published = service.publish_card(v1_id, 1, actor="reviewer", reason="审核通过", db_path=db)
    active = published["card"]
    assert published["action"] == "publish" and published["archived"] == []
    assert active["status"] == "active" and active["version"] == 1
    assert active["published_by"] == "reviewer" and active["published_at"]
    assert active["content_hash"] == edited["content_hash"]
    assert active["revision"] == 2
    assert service.list_cards(db_path=db)["counts"] == {
        "draft": 14,
        "active": 1,
        "disabled": 0,
        "archived": 0,
        "total": 15,
    }
    latest_event = service.get_card(v1_id, db_path=db)["history"][0]
    assert latest_event["action"] == "publish" and latest_event["actor"] == "reviewer"
    assert latest_event["reason"] == "审核通过"
    assert latest_event["from_status"] == "draft" and latest_event["to_status"] == "active"
    assert latest_event["from_version"] == 1 and latest_event["to_version"] == 1

    # PATCH active → 深拷贝下一版本 draft；active 不变。
    derived = service.patch_card(
        v1_id,
        {"applicable_scenario": "第二版适用场景：固件升级异常联合处置。"},
        actor="bob",
        reason="上线后补充",
        db_path=db,
    )
    draft_v2 = derived["card"]
    assert derived["action"] == "edit" and derived["created_draft"] is True
    assert derived["from_version"] == 1 and derived["to_version"] == 2
    assert draft_v2["id"] == f"{mid}:v2" and draft_v2["version"] == 2
    assert draft_v2["status"] == "draft" and draft_v2["revision"] == 1
    assert draft_v2["created_by"] == "bob" and draft_v2["published_by"] is None
    assert draft_v2["published_at"] is None
    assert draft_v2["applicable_scenario"] == "第二版适用场景：固件升级异常联合处置。"
    assert draft_v2["recommended_actions"] == edited["recommended_actions"]
    assert draft_v2["content_hash"] != edited["content_hash"]
    assert draft_v2["content_hash"] == schemas.compute_content_hash(draft_v2)
    assert _card(db)["status"] == "active"
    assert _card(db)["applicable_scenario"] == edited["applicable_scenario"]
    assert _card(db)["content_hash"] == edited["content_hash"]
    assert service.list_cards(db_path=db)["counts"] == {
        "draft": 15,
        "active": 1,
        "disabled": 0,
        "archived": 0,
        "total": 16,
    }
    edit_event = service.get_card(f"{mid}:v2", db_path=db)["history"][0]
    assert edit_event["action"] == "edit" and edit_event["actor"] == "bob"
    assert edit_event["reason"] == "上线后补充"
    assert edit_event["from_status"] == "active" and edit_event["to_status"] == "draft"
    assert edit_event["from_version"] == 1 and edit_event["to_version"] == 2
    assert edit_event["detail"]["created_draft"] is True
    assert edit_event["detail"]["based_on_version"] == 1

    # 已有 draft 时再次 PATCH active → 409 EXPERIENCE_DRAFT_EXISTS，不覆盖草稿。
    with pytest.raises(schemas.ExperienceError) as ei:
        service.patch_card(v1_id, {"applicable_scenario": "不应创建的第三版"}, "bob", "重复", db_path=db)
    assert (ei.value.reason, ei.value.status_code) == ("EXPERIENCE_DRAFT_EXISTS", 409)
    assert ei.value.details["draft_id"] == f"{mid}:v2"
    assert service.get_card(f"{mid}:v3", db_path=db) is None
    assert _card(db, version=2)["applicable_scenario"] == "第二版适用场景：固件升级异常联合处置。"
    assert _card(db)["status"] == "active"

    # draft v2 原地编辑（版本不变、修订号+1）。
    edited_v2 = service.patch_card(
        f"{mid}:v2", {"diagnosis_hints": ["第二版提示"]}, actor="bob", reason="修订 v2", db_path=db
    )["card"]
    assert edited_v2["version"] == 2 and edited_v2["revision"] == 2
    assert edited_v2["diagnosis_hints"] == ["第二版提示"]
    assert edited_v2["applicable_scenario"] == "第二版适用场景：固件升级异常联合处置。"
    assert edited_v2["content_hash"] == schemas.compute_content_hash(edited_v2)

    # 发布 v2：旧 active v1 → archived。
    published_v2 = service.publish_card(f"{mid}:v2", 2, "reviewer", "发布第二版", db_path=db)
    assert published_v2["card"]["status"] == "active"
    assert published_v2["archived"] == [
        {"id": v1_id, "version": 1, "from_status": "active"}
    ]
    assert _card(db, version=1)["status"] == "archived"
    assert _card(db, version=1)["published_by"] == "reviewer"
    assert _card(db, version=1)["content_hash"] == edited["content_hash"]
    assert _card(db, version=2)["status"] == "active"
    assert service.list_cards(db_path=db)["counts"] == {
        "draft": 14,
        "active": 1,
        "disabled": 0,
        "archived": 1,
        "total": 16,
    }
    publish_v2_event = service.get_card(f"{mid}:v2", db_path=db)["history"][0]
    assert publish_v2_event["action"] == "publish"
    assert publish_v2_event["from_version"] == 2 and publish_v2_event["to_version"] == 2
    assert publish_v2_event["detail"]["archived"] == [
        {"id": v1_id, "version": 1, "from_status": "active"}
    ]

    # archived 不可 PATCH。
    with pytest.raises(schemas.ExperienceError) as ei:
        service.patch_card(v1_id, {"applicable_scenario": "归档后不能编辑"}, "bob", "", db_path=db)
    assert (ei.value.reason, ei.value.status_code) == ("EXPERIENCE_INVALID_STATE", 409)

    # 每机制唯一 active/draft（当前仅 v2 active）。
    with store.read_connection(db) as conn:
        active_groups = conn.execute(
            "SELECT mechanism_id, COUNT(*) AS n FROM experience_cards "
            "WHERE status = 'active' GROUP BY mechanism_id HAVING n > 1"
        ).fetchall()
        draft_groups = conn.execute(
            "SELECT mechanism_id, COUNT(*) AS n FROM experience_cards "
            "WHERE status = 'draft' GROUP BY mechanism_id HAVING n > 1"
        ).fetchall()
        assert active_groups == [] and draft_groups == []


def test_publish_requires_nonempty_actions_with_single_primary(tmp_path):
    db = _fresh_db(tmp_path)
    mid = "FW_RELEASE_REGRESSION"
    v1_id = f"{mid}:v1"

    # 空推荐动作允许保存，但发布前必须补齐。
    empty = service.patch_card(
        v1_id, {"recommended_actions": []}, actor="alice", reason="清空待补", db_path=db
    )["card"]
    assert empty["recommended_actions"] == [] and empty["revision"] == 2
    with pytest.raises(schemas.ExperienceError) as ei:
        service.publish_card(v1_id, 1, "reviewer", "尝试发布", db_path=db)
    assert (ei.value.reason, ei.value.status_code) == (
        "EXPERIENCE_RECOMMENDED_ACTIONS_REQUIRED",
        422,
    )
    assert _card(db)["status"] == "draft"

    # 字符串列表可保存（无 primary），发布 → 422。
    no_primary = service.patch_card(
        v1_id,
        {"recommended_actions": ["ACT_FW_VERSION_ROLLBACK", "ACT_WAIT_ESCALATION"]},
        actor="alice",
        reason="候选两个",
        db_path=db,
    )["card"]
    assert [a["action_code"] for a in no_primary["recommended_actions"]] == [
        "ACT_FW_VERSION_ROLLBACK",
        "ACT_WAIT_ESCALATION",
    ]
    assert all(a["is_primary"] is False for a in no_primary["recommended_actions"])
    assert no_primary["recommended_actions"][0]["action_name"] == "回滚问题固件版本"
    assert no_primary["recommended_actions"][0]["reason"]  # 自动统计理由
    with pytest.raises(schemas.ExperienceError) as ei:
        service.publish_card(v1_id, 1, "reviewer", "还是没主推荐", db_path=db)
    assert (ei.value.reason, ei.value.status_code) == (
        "EXPERIENCE_PRIMARY_ACTION_REQUIRED",
        422,
    )

    # 多个 primary 在 PATCH 阶段即 400。
    revision_before = _card(db)["revision"]
    with pytest.raises(schemas.ExperienceError) as ei:
        service.patch_card(
            v1_id,
            {
                "recommended_actions": [
                    {"action_code": "ACT_FW_VERSION_ROLLBACK", "is_primary": True},
                    {"action_code": "ACT_WAIT_ESCALATION", "is_primary": True},
                ]
            },
            actor="alice",
            reason="两个主推荐",
            db_path=db,
        )
    assert (ei.value.reason, ei.value.status_code) == (
        "EXPERIENCE_MULTIPLE_PRIMARY_ACTIONS",
        400,
    )
    assert _card(db)["revision"] == revision_before

    # 重复 code 按首次出现顺序去重并合并 primary/理由（不产生重复行）。
    revision_before_dedupe = _card(db)["revision"]
    deduped = service.patch_card(
        v1_id,
        {
            "recommended_actions": [
                "ACT_FW_VERSION_ROLLBACK",
                {"action_code": "ACT_FW_VERSION_ROLLBACK"},
                {"action_code": "ACT_WAIT_ESCALATION", "is_primary": True, "reason": "人工主观"},
                {"action_code": "ACT_WAIT_ESCALATION", "is_primary": False, "reason": "重复项应忽略"},
            ]
        },
        actor="alice",
        reason="去重",
        db_path=db,
    )["card"]
    assert [a["action_code"] for a in deduped["recommended_actions"]] == [
        "ACT_FW_VERSION_ROLLBACK",
        "ACT_WAIT_ESCALATION",
    ]
    assert deduped["recommended_actions"][0]["is_primary"] is False
    assert deduped["recommended_actions"][0]["reason"]  # 去重后仍自动补统计理由
    assert deduped["recommended_actions"][1]["is_primary"] is True
    assert deduped["recommended_actions"][1]["reason"] == "人工主观"
    assert deduped["revision"] == revision_before_dedupe + 1
    revision_after_dedupe = deduped["revision"]

    # 未知 code / 非布尔 primary 在 PATCH 阶段 400。
    with pytest.raises(schemas.ExperienceError) as ei:
        service.patch_card(v1_id, {"recommended_actions": ["ACT_NOT_IN_CATALOG"]}, "alice", "", db_path=db)
    assert ei.value.reason == "EXPERIENCE_UNKNOWN_ACTION" and ei.value.status_code == 400
    with pytest.raises(schemas.ExperienceError) as ei:
        service.patch_card(
            v1_id,
            {"recommended_actions": [{"action_code": "ACT_WAIT_ESCALATION", "is_primary": 1}]},
            "alice",
            "",
            db_path=db,
        )
    assert ei.value.reason == "EXPERIENCE_INVALID_PATCH" and ei.value.status_code == 400
    assert _card(db)["revision"] == revision_after_dedupe

    # 只保留 1 个 primary（人工改选非统计首选动作也允许）→ 自动理由 + 可发布。
    chosen = service.patch_card(
        v1_id,
        {
            "recommended_actions": [
                {"action_code": "ACT_WAIT_ESCALATION", "is_primary": True},
                {"action_code": "ACT_FW_VERSION_ROLLBACK", "is_primary": False, "reason": "备选"},
            ]
        },
        actor="alice",
        reason="人工改选",
        db_path=db,
    )["card"]
    assert [a["action_code"] for a in chosen["recommended_actions"]] == [
        "ACT_WAIT_ESCALATION",
        "ACT_FW_VERSION_ROLLBACK",
    ]
    assert chosen["recommended_actions"][0]["is_primary"] is True
    assert "人工选择" in chosen["recommended_actions"][0]["reason"]
    assert "成功率" in chosen["recommended_actions"][0]["reason"]
    assert chosen["recommended_actions"][1]["reason"] == "备选"
    published = service.publish_card(v1_id, 1, "reviewer", "按人工改选发布", db_path=db)
    assert published["card"]["status"] == "active"
    assert [a["action_code"] for a in published["card"]["recommended_actions"]] == [
        "ACT_WAIT_ESCALATION",
        "ACT_FW_VERSION_ROLLBACK",
    ]


def test_patch_validation_and_normalization(tmp_path):
    db = _fresh_db(tmp_path)
    mid = "FW_RELEASE_REGRESSION"
    v1_id = f"{mid}:v1"
    before = _card(db)
    events_before = service.get_card(v1_id, db_path=db)["history"]

    invalid_cases = [
        ({}, "EXPERIENCE_PATCH_EMPTY", 400),
        ({"title": "改标题"}, "EXPERIENCE_FIELD_NOT_EDITABLE", 400),
        ({"action_stats": {}}, "EXPERIENCE_FIELD_NOT_EDITABLE", 400),
        ({"metric_ids": ["x"]}, "EXPERIENCE_FIELD_NOT_EDITABLE", 400),
        ({"sources": {}}, "EXPERIENCE_FIELD_NOT_EDITABLE", 400),
        ({"diagnosis_hints": "not-a-list"}, "EXPERIENCE_INVALID_PATCH", 400),
        ({"precautions": [1, 2]}, "EXPERIENCE_INVALID_PATCH", 400),
        ({"applicable_scenario": "   "}, "EXPERIENCE_INVALID_PATCH", 400),
        ({"recommended_actions": "ACT_FW_VERSION_ROLLBACK"}, "EXPERIENCE_INVALID_PATCH", 400),
        ({"recommended_actions": [{"is_primary": True}]}, "EXPERIENCE_INVALID_PATCH", 400),
        ({"recommended_actions": [123]}, "EXPERIENCE_INVALID_PATCH", 400),
    ]
    for patch, reason_code, status_code in invalid_cases:
        with pytest.raises(schemas.ExperienceError) as ei:
            service.patch_card(v1_id, patch, "alice", "坏 patch", db_path=db)
        assert (ei.value.reason, ei.value.status_code) == (reason_code, status_code), patch
    # 非 dict patch 也 400；失败尝试不增加 revision/事件。
    with pytest.raises(schemas.ExperienceError) as ei:
        service.patch_card(v1_id, ["not", "dict"], "alice", "", db_path=db)  # type: ignore[arg-type]
    assert ei.value.reason == "EXPERIENCE_INVALID_PATCH"
    after_invalid = _card(db)
    assert after_invalid["revision"] == before["revision"]
    assert after_invalid["content_hash"] == before["content_hash"]
    assert len(service.get_card(v1_id, db_path=db)["history"]) == len(events_before)

    # 合法归一化：hints/precautions 去空去重保序；空列表允许；空场景必须非空。
    normalized = service.patch_card(
        v1_id,
        {
            "diagnosis_hints": ["提示 A", "  ", "提示 A", "提示 B"],
            "precautions": ["", "注意 1", "注意 1", "注意 2"],
            "recommended_actions": [],
        },
        actor="alice",
        reason="归一化",
        db_path=db,
    )["card"]
    assert normalized["diagnosis_hints"] == ["提示 A", "提示 B"]
    assert normalized["precautions"] == ["注意 1", "注意 2"]
    assert normalized["recommended_actions"] == []
    # 恢复推荐动作（对象 → 目录名称 + 自动理由）。
    restored = service.patch_card(
        v1_id,
        {"recommended_actions": [{"action_code": "ACT_FW_VERSION_ROLLBACK", "is_primary": True}]},
        actor="alice",
        reason="恢复推荐",
        db_path=db,
    )["card"]
    assert restored["recommended_actions"][0]["action_name"] == "回滚问题固件版本"
    assert restored["recommended_actions"][0]["is_primary"] is True
    assert restored["recommended_actions"][0]["reason"]


def test_disable_rollback_and_invalid_transitions(tmp_path):
    db = _fresh_db(tmp_path)
    mid = "FW_RELEASE_REGRESSION"
    v1_id = f"{mid}:v1"

    # 未发布（draft）不能停用/发布前需要 active；先发布 v1。
    with pytest.raises(schemas.ExperienceError) as ei:
        service.disable_card(v1_id, "ops", "草稿停用", db_path=db)
    assert (ei.value.reason, ei.value.status_code) == ("EXPERIENCE_INVALID_STATE", 409)
    _publish(db, mid, 1)
    v1_active_hash = _card(db)["content_hash"]
    v1_active_scenario = _card(db)["applicable_scenario"]

    # 停用必须带非空理由。
    with pytest.raises(schemas.ExperienceError) as ei:
        service.disable_card(v1_id, "ops", "  ", db_path=db)
    assert (ei.value.reason, ei.value.status_code) == ("EXPERIENCE_REASON_REQUIRED", 422)
    assert _card(db)["status"] == "active"

    # 构造 v2 并发布：v1 archived、v2 active。
    service.patch_card(v1_id, {"applicable_scenario": "第二版场景"}, "alice", "改 v2", db_path=db)
    service.publish_card(f"{mid}:v2", 2, "reviewer", "发布 v2", db_path=db)
    assert _card(db, version=1)["status"] == "archived"
    assert _card(db, version=2)["status"] == "active"
    assert _card(db, version=2)["applicable_scenario"] == "第二版场景"

    # active 不能再次发布、也不能作为回滚目标（409）。
    with pytest.raises(schemas.ExperienceError) as ei:
        service.publish_card(f"{mid}:v2", 2, "reviewer", "再发布", db_path=db)
    assert (ei.value.reason, ei.value.status_code) == ("EXPERIENCE_INVALID_STATE", 409)
    with pytest.raises(schemas.ExperienceError) as ei:
        service.rollback_card(f"{mid}:v2", "ops", "回滚当前", db_path=db)
    assert (ei.value.reason, ei.value.status_code) == ("EXPERIENCE_INVALID_STATE", 409)

    # 停用 v2（带理由）；v1 仍 archived；停用后不可 PATCH。
    disabled = service.disable_card(f"{mid}:v2", "ops", "试用不适用", db_path=db)
    assert disabled["action"] == "disable" and disabled["card"]["status"] == "disabled"
    assert service.search_active_cards("固件版本回滚", db_path=db)["items"] == []
    with pytest.raises(schemas.ExperienceError) as ei:
        service.patch_card(f"{mid}:v2", {"applicable_scenario": "停用后编辑"}, "ops", "", db_path=db)
    assert (ei.value.reason, ei.value.status_code) == ("EXPERIENCE_INVALID_STATE", 409)

    # 回滚到 archived v1：当前 disabled v2 也 → archived。
    rollback = service.rollback_card(v1_id, "ops", "回滚到 v1", db_path=db)
    assert rollback["action"] == "rollback"
    assert rollback["card"]["status"] == "active" and rollback["card"]["version"] == 1
    assert rollback["from_version"] is None and rollback["to_version"] == 1
    assert rollback["archived"] == [
        {"id": f"{mid}:v2", "version": 2, "from_status": "disabled"}
    ]
    assert _card(db, version=2)["status"] == "archived"
    assert _card(db, version=1)["content_hash"] == v1_active_hash
    assert _card(db, version=1)["applicable_scenario"] == v1_active_scenario
    rollback_event = service.get_card(v1_id, db_path=db)["history"][0]
    assert rollback_event["action"] == "rollback" and rollback_event["actor"] == "ops"
    assert rollback_event["reason"] == "回滚到 v1"
    assert rollback_event["from_status"] == "archived" and rollback_event["to_status"] == "active"
    assert rollback_event["from_version"] is None and rollback_event["to_version"] == 1
    assert rollback_event["detail"]["restored_from"] == "archived"

    # 回滚不新建版本；本机制总版本数仍为 2（其余 14 张草稿不受影响）。
    assert len(
        [i for i in service.list_cards(db_path=db)["items"] if i["mechanism_id"] == mid]
    ) == 2
    assert service.list_cards(db_path=db)["counts"] == {
        "draft": 14,
        "active": 1,
        "disabled": 0,
        "archived": 1,
        "total": 16,
    }

    # active v1 → disabled → rollback disabled 目标（无 current active）→ active。
    service.disable_card(v1_id, "ops", "再次停用", db_path=db)
    restored_disabled = service.rollback_card(v1_id, "ops", "恢复停用版本", db_path=db)
    assert restored_disabled["card"]["status"] == "active"
    assert restored_disabled["from_version"] is None and restored_disabled["to_version"] == 1
    assert restored_disabled["archived"] == []
    disabled_rollback_event = service.get_card(v1_id, db_path=db)["history"][0]
    assert disabled_rollback_event["from_status"] == "disabled"
    assert disabled_rollback_event["from_version"] is None and disabled_rollback_event["to_version"] == 1

    # 回滚到 archived v2：当前 active v1 → archived、v2 → active。
    rollback_v2 = service.rollback_card(f"{mid}:v2", "ops", "回滚到 v2", db_path=db)
    assert rollback_v2["card"]["status"] == "active" and rollback_v2["card"]["version"] == 2
    assert rollback_v2["from_version"] == 1 and rollback_v2["to_version"] == 2
    assert rollback_v2["archived"] == [
        {"id": v1_id, "version": 1, "from_status": "active"}
    ]
    assert _card(db, version=1)["status"] == "archived"
    v2_after = _card(db, version=2)
    assert v2_after["status"] == "active" and v2_after["applicable_scenario"] == "第二版场景"
    assert v2_after["content_hash"] == _card(db, version=2)["content_hash"]
    assert service.list_cards(db_path=db)["counts"] == {
        "draft": 14,
        "active": 1,
        "disabled": 0,
        "archived": 1,
        "total": 16,
    }

    # 回滚不能选 draft；draft 可通过 PATCH active 派生，但 rollback draft → 409。
    derived = service.patch_card(
        f"{mid}:v2", {"applicable_scenario": "第三版草稿场景"}, "alice", "准备 v3", db_path=db
    )["card"]
    assert derived["id"] == f"{mid}:v3" and derived["status"] == "draft"
    with pytest.raises(schemas.ExperienceError) as ei:
        service.rollback_card(f"{mid}:v3", "ops", "草稿不能回滚", db_path=db)
    assert (ei.value.reason, ei.value.status_code) == ("EXPERIENCE_INVALID_STATE", 409)
    # draft 不能停用；archived 不能停用。
    with pytest.raises(schemas.ExperienceError) as ei:
        service.disable_card(f"{mid}:v3", "ops", "草稿不能停用", db_path=db)
    assert (ei.value.reason, ei.value.status_code) == ("EXPERIENCE_INVALID_STATE", 409)
    with pytest.raises(schemas.ExperienceError) as ei:
        service.disable_card(v1_id, "ops", "归档不能停用", db_path=db)
    assert ei.value.reason == "EXPERIENCE_INVALID_STATE"

    # 所有操作后本机制版本仍为 3，无物理删除；每机制唯一 active/draft。
    assert len(
        [i for i in service.list_cards(db_path=db)["items"] if i["mechanism_id"] == mid]
    ) == 3
    assert service.list_cards(db_path=db)["counts"] == {
        "draft": 15,
        "active": 1,
        "disabled": 0,
        "archived": 1,
        "total": 17,
    }
    with store.read_connection(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM experience_cards").fetchone()[0] == 17
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM experience_cards WHERE mechanism_id = ?", (mid,)
            ).fetchone()[0]
            == 3
        )
        for status in ("active", "draft"):
            rows = conn.execute(
                "SELECT mechanism_id, COUNT(*) AS n FROM experience_cards WHERE status = ? "
                "GROUP BY mechanism_id HAVING n > 1",
                (status,),
            ).fetchall()
            assert rows == []


def test_rebuild_skips_draft_and_detects_changed_active(tmp_path):
    db = _fresh_db(tmp_path)
    mid = "FW_RELEASE_REGRESSION"
    initial = service.list_cards(db_path=db)
    assert initial["counts"]["draft"] == 15

    # 发布全部 15 张 → 再 rebuild：全部 unchanged（不新增、不改 active）。
    for item in initial["items"]:
        service.publish_card(item["id"], item["version"], "reviewer", "发布", db_path=db)
    assert service.list_cards(db_path=db)["counts"] == {
        "draft": 0,
        "active": 15,
        "disabled": 0,
        "archived": 0,
        "total": 15,
    }
    hashes_before = {
        item["id"]: service.get_card(item["id"], db_path=db)["card"]["content_hash"]
        for item in service.list_cards(db_path=db)["items"]
    }
    rebuilt = service.rebuild_cards(db_path=db, pack_dir=PACK_DIR)
    assert rebuilt["created"] == [] and rebuilt["skipped"] == []
    assert len(rebuilt["unchanged"]) == 15
    assert {entry["reason"] for entry in rebuilt["unchanged"]} == {"content_unchanged"}
    assert {entry["status"] for entry in rebuilt["unchanged"]} == {"active"}
    assert {
        item["id"]: service.get_card(item["id"], db_path=db)["card"]["content_hash"]
        for item in service.list_cards(db_path=db)["items"]
    } == hashes_before
    assert service.list_cards(db_path=db)["counts"]["total"] == 15

    # 人工 PATCH active v1 → v2 draft：rebuild 必须跳过已有 draft，不覆盖、不新增。
    derived = service.patch_card(
        f"{mid}:v1",
        {"applicable_scenario": "人工调整后的第二版场景"},
        actor="alice",
        reason="人工调整",
        db_path=db,
    )["card"]
    assert derived["id"] == f"{mid}:v2" and derived["status"] == "draft"
    r3 = service.rebuild_cards(db_path=db, pack_dir=PACK_DIR)
    assert r3["created"] == []
    assert len(r3["skipped"]) == 1
    assert r3["skipped"][0]["id"] == f"{mid}:v2"
    assert r3["skipped"][0]["reason"] == "draft_exists"
    assert len(r3["unchanged"]) == 14
    assert _card(db, mid, 2)["applicable_scenario"] == "人工调整后的第二版场景"
    assert _card(db, mid, 1)["status"] == "active"
    assert service.list_cards(db_path=db)["counts"] == {
        "draft": 1,
        "active": 15,
        "disabled": 0,
        "archived": 0,
        "total": 16,
    }

    # 发布 v2（人工内容）→ v1 archived；最新 v2 哈希与生成内容不同 → rebuild 创建 v3 draft，
    # 不打断当前 active v2。
    service.publish_card(f"{mid}:v2", 2, "reviewer", "发布人工修订版", db_path=db)
    v2_hash = _card(db, mid, 2)["content_hash"]
    r4 = service.rebuild_cards(db_path=db, pack_dir=PACK_DIR)
    assert len(r4["created"]) == 1
    created = r4["created"][0]
    assert created["mechanism_id"] == mid
    assert created["id"] == f"{mid}:v3" and created["version"] == 3
    assert created["status"] == "draft" and created["reason"] == "content_changed"
    assert r4["skipped"] == []
    assert len(r4["unchanged"]) == 14
    assert _card(db, mid, 2)["status"] == "active"
    assert _card(db, mid, 2)["content_hash"] == v2_hash
    assert _card(db, mid, 2)["applicable_scenario"] == "人工调整后的第二版场景"
    assert _card(db, mid, 1)["status"] == "archived"
    assert _card(db, mid, 3)["status"] == "draft"
    assert _card(db, mid, 3)["applicable_scenario"] != "人工调整后的第二版场景"
    assert service.list_cards(db_path=db)["counts"] == {
        "draft": 1,
        "active": 15,
        "disabled": 0,
        "archived": 1,
        "total": 17,
    }

    # 再次 rebuild：v3 draft 已存在 → skip；其余 14 仍 unchanged。
    r5 = service.rebuild_cards(db_path=db, pack_dir=PACK_DIR)
    assert r5["created"] == []
    assert len(r5["skipped"]) == 1 and r5["skipped"][0]["id"] == f"{mid}:v3"
    assert len(r5["unchanged"]) == 14
    assert service.list_cards(db_path=db)["counts"] == r4["counts"]


# ---------------------------------------------------------------------------
# 审计事件 / 使用记录 / DB 约束
# ---------------------------------------------------------------------------


def test_events_usage_audit_and_get_card(tmp_path):
    db = _fresh_db(tmp_path)
    mid = "FW_RELEASE_REGRESSION"
    v1_id, v2_id = f"{mid}:v1", f"{mid}:v2"

    service.publish_card(v1_id, 1, "reviewer", "发布 v1", db_path=db)
    service.patch_card(v1_id, {"applicable_scenario": "v2 场景"}, "alice", "派生 v2", db_path=db)
    service.publish_card(v2_id, 2, "reviewer", "发布 v2", db_path=db)
    service.disable_card(v2_id, "ops", "停用 v2", db_path=db)
    service.rollback_card(v1_id, "ops", "回滚 v1", db_path=db)

    with store.read_connection(db) as conn:
        events = conn.execute(
            "SELECT action, actor, reason, from_status, to_status, from_version, to_version, "
            "version, version_id FROM experience_card_events WHERE card_id = ? ORDER BY event_id",
            (mid,),
        ).fetchall()
        actions = [row["action"] for row in events]
        assert actions == [
            "rebuild",
            "publish",
            "edit",
            "publish",
            "disable",
            "rollback",
        ]
        assert events[0]["actor"] == "system:rebuild"
        publish1, edit2, publish2, disable, rollback = events[1:]
        assert (publish1["actor"], publish1["reason"]) == ("reviewer", "发布 v1")
        assert (publish1["from_status"], publish1["to_status"]) == ("draft", "active")
        assert (publish1["from_version"], publish1["to_version"]) == (1, 1)
        assert (edit2["actor"], edit2["reason"]) == ("alice", "派生 v2")
        assert (edit2["from_status"], edit2["to_status"]) == ("active", "draft")
        assert (edit2["from_version"], edit2["to_version"]) == (1, 2)
        assert edit2["version_id"] == v2_id and edit2["version"] == 2
        assert (publish2["from_status"], publish2["to_status"]) == ("draft", "active")
        assert (publish2["from_version"], publish2["to_version"]) == (2, 2)
        assert (disable["actor"], disable["reason"]) == ("ops", "停用 v2")
        assert (disable["from_status"], disable["to_status"]) == ("active", "disabled")
        assert (disable["from_version"], disable["to_version"]) == (2, 2)
        assert (rollback["actor"], rollback["reason"]) == ("ops", "回滚 v1")
        assert (rollback["from_status"], rollback["to_status"]) == ("archived", "active")
        # 停用 v2 后已无 current active，from_version 为 None；目标版本为 v1。
        assert (rollback["from_version"], rollback["to_version"]) == (None, 1)
        assert rollback["version_id"] == v1_id and rollback["version"] == 1
        # 15 个机制各一条 rebuild + 本机制 5 条操作 = 20。
        assert conn.execute("SELECT COUNT(*) FROM experience_card_events").fetchone()[0] == 20

    # get_card：history 为机制级全量历史（最新在前）；usage 为版本级最近 10 条。
    detail = service.get_card(v1_id, db_path=db)
    assert detail is not None
    assert len(detail["history"]) == 6
    assert detail["history"][0]["action"] == "rollback"
    assert [e["event_id"] for e in detail["history"]] == sorted(
        [e["event_id"] for e in detail["history"]], reverse=True
    )
    assert {e["card_id"] for e in detail["history"]} == {mid}
    assert detail["usage"] == []
    detail_v2 = service.get_card(v2_id, db_path=db)
    assert detail_v2 is not None and len(detail_v2["history"]) == 6

    # record_usage：写 usage 表；按 (card_id, version) 取最近 10 条，最新在前。
    for index in range(1, 13):
        returned = index != 5
        disabled = index == 5
        service.record_usage(
            mid,
            1,
            session_id=f"s{index}",
            turn_id=index,
            trace_id=f"trace-{index}",
            query=f"固件查询 {index}",
            returned=returned,
            disabled=disabled,
            source="eval" if index == 12 else "online",
            db_path=db,
        )
    service.record_usage(
        mid,
        2,
        session_id="s-v2",
        turn_id=1,
        trace_id="trace-v2",
        query="v2 查询",
        returned=True,
        source="online",
        db_path=db,
    )
    v1_detail = service.get_card(v1_id, db_path=db)
    v2_detail = service.get_card(v2_id, db_path=db)
    assert v1_detail is not None and v2_detail is not None
    assert len(v1_detail["usage"]) == 10  # 最近 10 条
    assert [u["session_id"] for u in v1_detail["usage"]] == [
        f"s{index}" for index in range(12, 2, -1)
    ]
    assert v1_detail["usage"][0]["trace_id"] == "trace-12"
    assert v1_detail["usage"][0]["source"] == "eval"
    assert v1_detail["usage"][0]["returned"] is True and v1_detail["usage"][0]["disabled"] is False
    assert all(u["version"] == 1 and u["card_id"] == mid for u in v1_detail["usage"])
    assert len(v2_detail["usage"]) == 1
    assert v2_detail["usage"][0]["session_id"] == "s-v2"
    assert v2_detail["usage"][0]["version"] == 2
    # 版本隔离：v1 的 usage 里没有 v2 记录（上面已按 s-v2 排除），v2 也没有 v1 的。
    assert all(u["session_id"] != "s-v2" for u in v1_detail["usage"])
    with store.read_connection(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM experience_card_usage").fetchone()[0] == 13
        # 新写入的 returned=0/disabled=1 以 0/1 落库并可正确读回。
        row = conn.execute(
            "SELECT returned, disabled FROM experience_card_usage WHERE session_id = 's5'"
        ).fetchone()
        assert (row["returned"], row["disabled"]) == (0, 1)
        assert conn.execute(
            "SELECT COUNT(*) FROM experience_card_usage WHERE source = 'eval'"
        ).fetchone()[0] == 1

    # get_card 不存在 → None；空 id → None。
    assert service.get_card(f"{mid}:v99", db_path=db) is None
    assert service.get_card("", db_path=db) is None


def test_sqlite_governance_constraints(tmp_path):
    db = _fresh_db(tmp_path)
    mid = "FW_RELEASE_REGRESSION"
    v1_id, v2_id, v3_id = f"{mid}:v1", f"{mid}:v2", f"{mid}:v3"
    service.publish_card(v1_id, 1, "reviewer", "发布 v1", db_path=db)
    service.patch_card(v1_id, {"applicable_scenario": "v2 场景"}, "alice", "派生 v2", db_path=db)
    service.publish_card(v2_id, 2, "reviewer", "发布 v2", db_path=db)
    service.patch_card(v2_id, {"applicable_scenario": "v3 草稿场景"}, "alice", "派生 v3", db_path=db)
    assert _card(db, mid, 1)["status"] == "archived"
    assert _card(db, mid, 2)["status"] == "active"
    assert _card(db, mid, 3)["status"] == "draft"

    # 连接级 PRAGMA：开启外键 + WAL；部分唯一索引已建。
    with store.read_connection(db) as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        indexes = {
            row["name"] for row in conn.execute("PRAGMA index_list('experience_cards')").fetchall()
        }
        assert "ux_experience_cards_one_active" in indexes
        assert "ux_experience_cards_one_draft" in indexes
        before_events = conn.execute("SELECT COUNT(*) FROM experience_card_events").fetchone()[0]

    # 数据库层拒绝第二个 active / 第二个 draft。
    with pytest.raises(sqlite3.IntegrityError), store.write_transaction(db) as conn:
        conn.execute(
            "UPDATE experience_cards SET status = 'active' WHERE id = ?", (v1_id,)
        )
    with pytest.raises(sqlite3.IntegrityError), store.write_transaction(db) as conn:
        conn.execute("UPDATE experience_cards SET status = 'draft' WHERE id = ?", (v2_id,))
    with pytest.raises(sqlite3.IntegrityError), store.write_transaction(db) as conn:
        conn.execute("UPDATE experience_cards SET status = 'draft' WHERE id = ?", (v1_id,))

    # 版本不可物理删除：events 外键 ON DELETE RESTRICT 拦截。
    for card_id in (v1_id, v2_id, v3_id):
        with pytest.raises(sqlite3.IntegrityError), store.write_transaction(db) as conn:
            conn.execute("DELETE FROM experience_cards WHERE id = ?", (card_id,))
    with store.read_connection(db) as conn:
        # 14 张其他机制草稿 + 本机制 3 个版本 = 17；被拒的删除/更新没有改动数据。
        assert conn.execute("SELECT COUNT(*) FROM experience_cards").fetchone()[0] == 17
        assert conn.execute("SELECT COUNT(*) FROM experience_card_events").fetchone()[0] == before_events
        statuses = {
            row["id"]: row["status"]
            for row in conn.execute("SELECT id, status FROM experience_cards").fetchall()
        }
        assert (statuses[v1_id], statuses[v2_id], statuses[v3_id]) == (
            "archived",
            "active",
            "draft",
        )
        assert sum(1 for status in statuses.values() if status == "draft") == 15
        assert sum(1 for status in statuses.values() if status == "active") == 1
        assert sum(1 for status in statuses.values() if status == "archived") == 1


# ---------------------------------------------------------------------------
# P3：search_active_cards / 只读检索
# ---------------------------------------------------------------------------

SEARCH_ITEM_KEYS = {
    "card_id",
    "version",
    "mechanism_id",
    "title",
    "applicable_scenario",
    "diagnosis_hints",
    "recommended_actions",
    "action_stats",
    "is_evidence",
    "score",
    "matched_terms",
    "matched_fields",
}


def _publish_all(db: Path) -> None:
    for item in service.list_cards("draft", db_path=db)["items"]:
        service.publish_card(item["id"], item["version"], "reviewer", "批量发布", db_path=db)


def test_search_active_cards_ranking_metric_filter_and_safety(tmp_path):
    db = _fresh_db(tmp_path)
    # 无 active → 空 items，不报错。
    empty = service.search_active_cards("固件版本回滚", db_path=db)
    assert empty == {"items": [], "is_evidence": False, "disabled": False}
    _publish_all(db)
    assert service.list_cards(db_path=db)["counts"]["active"] == 15

    # 典型自然语言查询：机制/动作语义词面排序。
    res = service.search_active_cards("固件版本回滚 升级后异常", top_k=3, db_path=db)
    assert res["is_evidence"] is False and res["disabled"] is False
    assert len(res["items"]) == 3
    assert res["items"][0]["card_id"] == "FW_RELEASE_REGRESSION"
    assert res["items"][0]["version"] == 1
    assert res["items"][0]["score"] > 0
    assert res["items"][0]["matched_terms"]
    assert "title" in res["items"][0]["matched_fields"]
    assert res["items"][0]["is_evidence"] is False
    # score 降序、同分按 card_id 升序。
    scores = [item["score"] for item in res["items"]]
    assert scores == sorted(scores, reverse=True)

    for query, expected in (
        ("复诊返修 重复报障", "RESOLUTION_QUALITY_DECLINE"),
        ("回访话术 回访工单 激增", "CARE_CALLBACK_WAVE"),
        ("合同提前终止 挽留", "CONTRACT_TERMINATION_WAVE"),
        ("线索来源枯竭 订单下降", "LEAD_CHANNEL_DROUGHT"),
        ("SLA 超期 高优先级 排班", "PRIORITY_MIX_SHIFT"),
        ("ACT_QA_REPEAT_REPAIR", "RESOLUTION_QUALITY_DECLINE"),
        ("回滚问题固件版本", "FW_RELEASE_REGRESSION"),
        ("ticket_sla_breach_rate", "ASSIGNEE_CAPACITY_OVERFLOW"),
    ):
        got = service.search_active_cards(query, top_k=3, db_path=db)
        assert got["items"][0]["card_id"] == expected, f"query={query}"

    # 同输入稳定（含 score/matched_terms）；重复调用不写 usage。
    first = service.search_active_cards("固件版本回滚 升级后异常", top_k=3, db_path=db)
    second = service.search_active_cards("固件版本回滚 升级后异常", top_k=3, db_path=db)
    assert first == second
    with store.read_connection(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM experience_card_usage").fetchone()[0] == 0

    # metric_id 过滤：只保留 metric_ids 含它的 active 卡。
    sat = service.search_active_cards("异常", metric_id="ticket_satisfaction_avg", top_k=3, db_path=db)
    assert {item["card_id"] for item in sat["items"]} == {
        "RESOLUTION_QUALITY_DECLINE",
        "EXPECTATION_GAP_AFTER_CHANGE",
        "BACKLOG_WAIT_PENALTY",
    }
    for item in sat["items"]:
        assert item["mechanism_id"] in {
            "RESOLUTION_QUALITY_DECLINE",
            "EXPECTATION_GAP_AFTER_CHANGE",
            "BACKLOG_WAIT_PENALTY",
        }
    count_cards = service.search_active_cards("异常", metric_id="ticket_count", top_k=3, db_path=db)
    assert len(count_cards["items"]) == 3  # 4 张命中，但 top_k 上限 3
    assert all(
        item["mechanism_id"]
        in {"FW_RELEASE_REGRESSION", "ONBOARDING_WAVE", "CARE_CALLBACK_WAVE", "PROMO_TRAFFIC_SPILLOVER"}
        for item in count_cards["items"]
    )
    assert service.search_active_cards("异常", metric_id="no_such_metric", db_path=db)["items"] == []

    # top_k 边界：1 / 0 / 超过 3 被截到 3。
    assert len(service.search_active_cards("工单", top_k=1, db_path=db)["items"]) == 1
    assert service.search_active_cards("工单", top_k=0, db_path=db)["items"] == []
    assert len(service.search_active_cards("工单", top_k=10, db_path=db)["items"]) == 3

    # 零命中：无 metric 过滤 → 空；有 metric 过滤 → 回退指标候选（score=0）。
    assert service.search_active_cards("zzzzqqqq", db_path=db)["items"] == []
    fallback = service.search_active_cards("zzzzqqqq", metric_id="ticket_count", top_k=3, db_path=db)
    assert len(fallback["items"]) == 3
    assert all(item["score"] == 0 for item in fallback["items"])
    assert all(item["mechanism_id"] in {"FW_RELEASE_REGRESSION", "ONBOARDING_WAVE", "CARE_CALLBACK_WAVE", "PROMO_TRAFFIC_SPILLOVER"} for item in fallback["items"])
    # 空 query：返回 active（可按 metric 过滤），score=0，稳定排序。
    empty_query = service.search_active_cards("", top_k=3, db_path=db)
    assert [i["card_id"] for i in empty_query["items"]] == [
        "ASSIGNEE_CAPACITY_OVERFLOW",
        "BACKLOG_WAIT_PENALTY",
        "CAMPAIGN_END_WITHOUT_RENEWAL",
    ]
    assert all(item["score"] == 0 for item in empty_query["items"])
    filtered_empty_query = service.search_active_cards(
        "", metric_id="ticket_count", top_k=3, db_path=db
    )
    assert {i["mechanism_id"] for i in filtered_empty_query["items"]} == {
        "CARE_CALLBACK_WAVE",
        "FW_RELEASE_REGRESSION",
        "ONBOARDING_WAVE",
    }

    # 模型安全：无 sources/case_id/ref/symptom/dev/locked；action_stats 仅紧凑单因摘要。
    import json as _json

    for query in (
        "固件版本回滚 升级后异常",
        "复诊返修 重复报障",
        "回访话术 回访工单 激增",
        "异常",
        "",
    ):
        result = service.search_active_cards(query, top_k=3, db_path=db)
        for item in result["items"]:
            assert set(item) == SEARCH_ITEM_KEYS
            assert item["is_evidence"] is False
            assert not re.search(r"CASE-\d+", _json.dumps(item, ensure_ascii=False))
            blob = _json.dumps(item, ensure_ascii=False)
            assert "#" not in blob
            assert "sources" not in blob and "source_case_count" not in blob
            assert "symptom" not in blob and "evidence_ref" not in blob.lower()
            assert "experience_source" not in blob
            assert not re.search(r"(?i)(?<![a-z0-9_])(dev|locked)(?![a-z0-9_])", blob)
            assert "case_id" not in blob
            assert set(item["action_stats"]) == {
                "min_approved",
                "n_cases",
                "n_outcomes",
                "preferred_action_code",
                "preferred_action_name",
                "data_insufficient",
                "denominator_note",
                "actions",
            }
            assert "dual_cause" not in item["action_stats"]
            assert "cooccurrence" not in _json.dumps(item["action_stats"], ensure_ascii=False)
            for action in item["recommended_actions"]:
                assert set(action) == {
                    "action_code",
                    "action_name",
                    "name",
                    "is_primary",
                    "reason",
                }
                assert action["name"] == action["action_name"]
            for row in item["action_stats"]["actions"]:
                assert "rank" not in row and "is_preferred" in row
                assert "insufficient_sample" in row and "success_rate" in row


def test_search_reflects_disable_and_rollback(tmp_path):
    db = _fresh_db(tmp_path)
    mid = "FW_RELEASE_REGRESSION"
    _publish(db, mid, 1)
    hit = service.search_active_cards("固件版本回滚 升级后异常", db_path=db)
    assert hit["items"] and hit["items"][0]["card_id"] == mid
    assert hit["items"][0]["version"] == 1
    assert "某一固件版本发布引入回归缺陷" in hit["items"][0]["title"]

    # 派生并发布 v2（人工场景包含“第二版”）；检索立即命中 v2。
    service.patch_card(
        f"{mid}:v1",
        {"applicable_scenario": "第二版固件升级异常处理场景：先回滚再核验版本簇。"},
        "alice",
        "派生 v2",
        db_path=db,
    )
    service.publish_card(f"{mid}:v2", 2, "reviewer", "发布 v2", db_path=db)
    hit2 = service.search_active_cards("第二版 固件 升级异常", db_path=db)
    assert hit2["items"][0]["card_id"] == mid and hit2["items"][0]["version"] == 2
    assert "第二版" in hit2["items"][0]["applicable_scenario"]

    # 停用后下一次检索立即查不到。
    service.disable_card(f"{mid}:v2", "ops", "停用", db_path=db)
    assert service.search_active_cards("固件版本回滚 升级后异常", db_path=db)["items"] == []
    assert service.search_active_cards("第二版 固件", db_path=db)["items"] == []
    # 其他 14 张草稿仍非 active，不会顶替出现。
    assert service.search_active_cards("ticket_count", db_path=db)["items"] == []

    # 回滚到 v1 → 检索立即返回 v1 内容（不含“第二版”）。
    service.rollback_card(f"{mid}:v1", "ops", "回滚 v1", db_path=db)
    hit3 = service.search_active_cards("固件版本回滚 升级后异常", db_path=db)
    assert hit3["items"][0]["card_id"] == mid
    assert hit3["items"][0]["version"] == 1
    assert "第二版" not in hit3["items"][0]["applicable_scenario"]
    # 查询里的“第二版”不再命中，但“固件”仍命中的是 v1（而非被停用的 v2）。
    res_after = service.search_active_cards("第二版 固件", db_path=db)
    assert [item["card_id"] for item in res_after["items"]] == [mid]
    assert res_after["items"][0]["version"] == 1
    assert "第二版" not in res_after["items"][0]["applicable_scenario"]


# ---------------------------------------------------------------------------
# 验收读取 / CLI
# ---------------------------------------------------------------------------


def test_get_acceptance_missing_skipped_ok_failed(tmp_path, monkeypatch):
    eval_dir = tmp_path / "eval"
    monkeypatch.setenv("SENTINEL_EXPERIENCE_EVAL_DIR", str(eval_dir))

    missing = service.get_acceptance()
    assert missing["status"] == "missing"
    assert missing["summary"] is None and missing["report_md"] is None
    assert missing["artifacts"] == []
    assert missing["message"]

    eval_dir.mkdir()
    summary = {"status": "skipped", "reason": "no_api_key", "message": "未配置模型 Key，跳过"}
    report = "# 经验验收\n\n本次未运行（无模型 Key），不展示任何效果数字。\n"
    (eval_dir / "experience_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False), encoding="utf-8"
    )
    (eval_dir / "experience_report.md").write_text(report, encoding="utf-8")
    skipped = service.get_acceptance()
    assert skipped["status"] == "skipped"
    assert skipped["summary"] == summary  # 原样透传，不改写/不编造
    assert skipped["report_md"] == report
    assert skipped["message"] == "未配置模型 Key，跳过"
    assert set(skipped["artifacts"]) == {"experience_summary.json", "experience_report.md"}

    ok_summary = {
        "status": "ok",
        "metrics": {"with_experience": {"mechanism_top1": 0.5}, "without_experience": {"mechanism_top1": 0.4}},
    }
    (eval_dir / "experience_summary.json").write_text(
        json.dumps(ok_summary, ensure_ascii=False), encoding="utf-8"
    )
    (eval_dir / "experience_metrics.jsonl").write_text("{}\n", encoding="utf-8")
    ok = service.get_acceptance()
    assert ok["status"] == "ok" and ok["summary"] == ok_summary
    assert ok["report_md"] == report
    assert "experience_metrics.jsonl" in ok["artifacts"]

    failed_summary = {"status": "failed", "message": "runner 异常"}
    (eval_dir / "experience_summary.json").write_text(
        json.dumps(failed_summary, ensure_ascii=False), encoding="utf-8"
    )
    failed = service.get_acceptance()
    assert failed["status"] == "failed" and failed["summary"] == failed_summary
    assert failed["message"] == "runner 异常"

    (eval_dir / "experience_summary.json").write_text("{not valid json", encoding="utf-8")
    malformed = service.get_acceptance()
    assert malformed["status"] == "failed"
    assert malformed["summary"] is None
    assert malformed["report_md"] == report  # 报告仍只读返回
    assert "解析失败" in malformed["message"]

    unknown_summary = {"status": "weird"}
    (eval_dir / "experience_summary.json").write_text(
        json.dumps(unknown_summary, ensure_ascii=False), encoding="utf-8"
    )
    unknown = service.get_acceptance()
    assert unknown["status"] == "failed" and unknown["summary"] == unknown_summary

    # 只有 report、没有 summary → missing（不冒充 ok）。
    eval_dir2 = tmp_path / "eval_report_only"
    eval_dir2.mkdir()
    (eval_dir2 / "experience_report.md").write_text("# 只有报告", encoding="utf-8")
    monkeypatch.setenv("SENTINEL_EXPERIENCE_EVAL_DIR", str(eval_dir2))
    report_only = service.get_acceptance()
    assert report_only["status"] == "missing"
    assert report_only["summary"] is None
    assert report_only["report_md"] == "# 只有报告"
    assert report_only["artifacts"] == ["experience_report.md"]


def test_cli_build_script_only_creates_drafts(tmp_path):
    db = tmp_path / "cli_experience.sqlite"
    env = dict(os.environ)
    env.pop("SENTINEL_EXPERIENCE_DB_PATH", None)
    env.pop("SENTINEL_EXPERIENCE_EVAL_DIR", None)
    env["PYTHONIOENCODING"] = "utf-8"
    command = [
        sys.executable,
        "-X",
        "utf8",
        str(REPO_ROOT / "scripts" / "build_experience_cards.py"),
        "--db",
        str(db),
        "--pack",
        str(PACK_DIR),
    ]
    first = subprocess.run(
        command,
        check=False,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert first.returncode == 0, first.stderr
    assert "created=15 skipped=0 unchanged=0" in first.stdout
    assert "draft=15 active=0 disabled=0 archived=0 total=15" in first.stdout
    assert "仅生成/补充草稿，不发布" in first.stdout

    cards = service.list_cards(db_path=db)
    assert cards["counts"] == {
        "draft": 15,
        "active": 0,
        "disabled": 0,
        "archived": 0,
        "total": 15,
    }
    assert len(cards["items"]) == 15
    detail = service.get_card(cards["items"][0]["id"], db_path=db)
    assert detail is not None and detail["history"][0]["action"] == "rebuild"
    assert detail["history"][0]["actor"] == "system:rebuild"

    second = subprocess.run(
        command,
        check=False,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert second.returncode == 0, second.stderr
    assert "created=0 skipped=15 unchanged=0" in second.stdout
    assert service.list_cards(db_path=db)["counts"]["total"] == 15

    # 参数错误/数据错误由 argparse 或 ExperienceError 返回非 0。
    bad = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            str(REPO_ROOT / "scripts" / "build_experience_cards.py"),
            "--db",
            str(db),
            "--pack",
            str(tmp_path / "not_a_pack"),
        ],
        check=False,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert bad.returncode == 2
    assert "EXPERIENCE_PACK" in bad.stderr or "EXPERIENCE_SOURCE_INVALID" in bad.stderr
